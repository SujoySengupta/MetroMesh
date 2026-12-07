using System;
using MetroMesh.Models;
using MetroMesh.ViewModels;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Windows.ApplicationModel.DataTransfer;
using Windows.System;

namespace MetroMesh;

public sealed partial class MainWindow : Window
{
    private int _wheelDeltaAccumulator;
    private long _lastWheelEventMs;
    private long _lastStationSwitchMs;

    public MainViewModel ViewModel { get; } = new();

    public MainWindow()
    {
        this.InitializeComponent();

        if (this.Content is UIElement rootElement)
        {
            rootElement.AddHandler(
                UIElement.PointerPressedEvent,
                new PointerEventHandler(Root_PointerPressed),
                handledEventsToo: true);
        }

        SetMinimumWindowSize(960, 580);

        ViewModel.PropertyChanged += (_, e) =>
        {
            if (e.PropertyName == nameof(ViewModel.ActiveTurnIndex))
            {
                DispatcherQueue.TryEnqueue(
                    Microsoft.UI.Dispatching.DispatcherQueuePriority.Low,
                    () => ScrollPillIntoView(ViewModel.ActiveTurnIndex));
            }
        };

        ExtendsContentIntoTitleBar = true;
        SetTitleBar(AppTitleBar);
        UpdateTitleBarCaptionColors();

        if (Content is FrameworkElement root)
        {
            root.ActualThemeChanged += (_, _) => UpdateTitleBarCaptionColors();
        }

        App.MainWindowDispatcher = this.DispatcherQueue;
    }

    private void Root_PointerPressed(object sender, PointerRoutedEventArgs e)
    {
        if (!ViewModel.IsChatSidebarOpen && !ViewModel.IsGraphViewOpen) return;

        var pos = e.GetCurrentPoint(null).Position;

        if (ViewModel.IsChatSidebarOpen &&
            !IsPointInsideElement(pos, ChatSidebarDrawer) &&
            !IsPointInsideElement(pos, ChatsToggleButton))
        {
            ViewModel.IsChatSidebarOpen = false;
        }

        if (ViewModel.IsGraphViewOpen &&
            !IsPointInsideElement(pos, MemoryGraphDrawer) &&
            !IsPointInsideElement(pos, GraphToggleButton))
        {
            ViewModel.IsGraphViewOpen = false;
        }
    }

    private static bool IsPointInsideElement(Windows.Foundation.Point rootPoint, FrameworkElement element)
    {
        if (element.Visibility != Visibility.Visible || element.ActualWidth <= 0 || element.ActualHeight <= 0)
            return false;

        var transform = element.TransformToVisual(null);
        var topLeft = transform.TransformPoint(new Windows.Foundation.Point(0, 0));

        return rootPoint.X >= topLeft.X &&
               rootPoint.X <= topLeft.X + element.ActualWidth &&
               rootPoint.Y >= topLeft.Y &&
               rootPoint.Y <= topLeft.Y + element.ActualHeight;
    }

    private void SetMinimumWindowSize(int minLogicalWidth, int minLogicalHeight)
    {
        if (this.AppWindow.Presenter is Microsoft.UI.Windowing.OverlappedPresenter presenter)
        {
            double scale = (this.Content as FrameworkElement)?.XamlRoot?.RasterizationScale ?? 1.0;
            presenter.PreferredMinimumWidth = (int)(minLogicalWidth * scale);
            presenter.PreferredMinimumHeight = (int)(minLogicalHeight * scale);
        }
    }

    private void ScrollPillIntoView(int index)
    {
        if (index < 0 || index >= ViewModel.Turns.Count) return;

        var container = PillItemsControl.ContainerFromIndex(index) as FrameworkElement;
        if (container is null) return;

        var transform = container.TransformToVisual((UIElement)PillScroller.Content);
        var point = transform.TransformPoint(new Windows.Foundation.Point(0, 0));

        double targetOffset = point.X - (PillScroller.ViewportWidth / 2.0) + (container.ActualWidth / 2.0);
        double maxOffset = Math.Max(0, PillScroller.ScrollableWidth);
        targetOffset = Math.Clamp(targetOffset, 0, maxOffset);

        PillScroller.ChangeView(targetOffset, null, null, disableAnimation: false);
    }

    private void UpdateTitleBarCaptionColors()
    {
        if (!Microsoft.UI.Windowing.AppWindowTitleBar.IsCustomizationSupported()) return;

        var titleBar = this.AppWindow.TitleBar;
        bool isLight = (Content as FrameworkElement)?.ActualTheme == ElementTheme.Light;

        titleBar.ButtonBackgroundColor = Microsoft.UI.Colors.Transparent;
        titleBar.ButtonInactiveBackgroundColor = Microsoft.UI.Colors.Transparent;
        titleBar.ButtonForegroundColor = isLight ? Microsoft.UI.Colors.Black : Microsoft.UI.Colors.White;
    }

    private void SourcesPanel_DragOver(object sender, DragEventArgs e)
    {
        e.AcceptedOperation = e.DataView.Contains(StandardDataFormats.StorageItems)
            ? DataPackageOperation.Copy
            : DataPackageOperation.None;
    }

    private async void SourcesPanel_Drop(object sender, DragEventArgs e)
    {
        if (e.DataView.Contains(StandardDataFormats.StorageItems))
        {
            var items = await e.DataView.GetStorageItemsAsync();
            await ViewModel.HandleDroppedFilesAsync(items);
        }
    }

    private async void SourceActiveCheckBox_Click(object sender, RoutedEventArgs e)
    {
        if (sender is FrameworkElement { DataContext: SourceItemViewModel src })
        {
            await ViewModel.ToggleSourceActiveAsync(src);
        }
    }

    private void DeleteSourceButton_Click(object sender, RoutedEventArgs e)
    {
        if (sender is FrameworkElement { DataContext: SourceItemViewModel src })
        {
            ViewModel.DeleteSourceCommand.Execute(src);
        }
    }

    private async void StopSourceUploadButton_Click(object sender, RoutedEventArgs e)
    {
        if (sender is FrameworkElement { DataContext: SourceItemViewModel src })
        {
            await ViewModel.StopSourceUploadAsync(src);
        }
    }

    private void PromptBox_KeyDown(object sender, KeyRoutedEventArgs e)
    {
        if (e.Key == VirtualKey.Enter && !ViewModel.IsStreaming)
        {
            ViewModel.SendOrStopCommand.Execute(null);
        }
    }

    private void JumpToTurn_Click(object sender, RoutedEventArgs e)
    {
        if (sender is FrameworkElement { DataContext: QATurnViewModel turn })
        {
            ViewModel.SelectTurnByIndex(turn.Index - 1);
        }
    }

    private void QuestionHeader_PointerWheelChanged(object sender, PointerRoutedEventArgs e)
    {
        if (ViewModel.Turns.Count <= 1) return;

        long now = Environment.TickCount64;
        if (now - _lastWheelEventMs > 250)
        {
            _wheelDeltaAccumulator = 0;
        }
        _lastWheelEventMs = now;

        if (now - _lastStationSwitchMs < 350)
        {
            e.Handled = true;
            return;
        }

        var props = e.GetCurrentPoint(StationFlipView).Properties;
        int delta = props.MouseWheelDelta;
        if (delta == 0) return;

        int normalized = props.IsHorizontalMouseWheel ? -delta : delta;
        _wheelDeltaAccumulator += normalized;

        if (Math.Abs(_wheelDeltaAccumulator) >= 60)
        {
            int step = _wheelDeltaAccumulator < 0 ? 1 : -1;
            _wheelDeltaAccumulator = 0;
            _lastStationSwitchMs = now;
            e.Handled = true;
            ViewModel.SelectTurnByIndex(ViewModel.ActiveTurnIndex + step);
        }
    }

    private async void BrowseSources_Click(object sender, RoutedEventArgs e)
    {
        var picker = new Windows.Storage.Pickers.FileOpenPicker
        {
            SuggestedStartLocation = Windows.Storage.Pickers.PickerLocationId.DocumentsLibrary,
            ViewMode = Windows.Storage.Pickers.PickerViewMode.List
        };
        picker.FileTypeFilter.Add(".pdf");
        picker.FileTypeFilter.Add(".pptx");
        picker.FileTypeFilter.Add(".csv");
        picker.FileTypeFilter.Add(".txt");
        picker.FileTypeFilter.Add(".md");

        var hWnd = WinRT.Interop.WindowNative.GetWindowHandle(this);
        WinRT.Interop.InitializeWithWindow.Initialize(picker, hWnd);

        var files = await picker.PickMultipleFilesAsync();
        if (files is { Count: > 0 })
        {
            await ViewModel.HandleDroppedFilesAsync(files);
        }
    }

    private async void ChatHistoryList_ItemClick(object sender, ItemClickEventArgs e)
    {
        if (e.ClickedItem is NotebookDto nb)
        {
            ViewModel.IsChatSidebarOpen = false;
            await ViewModel.SwitchToNotebookAsync(nb);
        }
    }

    private async void PinChatMenuItem_Click(object sender, RoutedEventArgs e)
    {
        if (sender is FrameworkElement { Tag: NotebookDto notebook })
        {
            await ViewModel.TogglePinNotebookAsync(notebook);
        }
    }

    private async void RenameChatMenuItem_Click(object sender, RoutedEventArgs e)
    {
        if (sender is not FrameworkElement { Tag: NotebookDto notebook })
        {
            return;
        }

        var titleInput = new TextBox { Text = notebook.Title, SelectionStart = notebook.Title.Length };
        var dialog = new ContentDialog
        {
            Title = "Rename Chat",
            Content = titleInput,
            PrimaryButtonText = "Save",
            CloseButtonText = "Cancel",
            DefaultButton = ContentDialogButton.Primary,
            XamlRoot = this.Content.XamlRoot
        };

        if (await dialog.ShowAsync() == ContentDialogResult.Primary &&
            !string.IsNullOrWhiteSpace(titleInput.Text))
        {
            await ViewModel.RenameNotebookAsync(notebook, titleInput.Text);
        }
    }

    private async void DeleteChatMenuItem_Click(object sender, RoutedEventArgs e)
    {
        if (sender is not FrameworkElement { Tag: NotebookDto notebook })
        {
            return;
        }

        var confirmDialog = new ContentDialog
        {
            Title = "Delete Chat",
            Content = $"Do you really want to delete \"{notebook.Title}\"? All uploaded files, vector embeddings, and chat history will be permanently removed.",
            PrimaryButtonText = "Yes",
            CloseButtonText = "No",
            DefaultButton = ContentDialogButton.Close,
            XamlRoot = this.Content.XamlRoot
        };

        if (await confirmDialog.ShowAsync() == ContentDialogResult.Primary)
        {
            await ViewModel.DeleteNotebookCompletelyAsync(notebook);
        }
    }

    private void ProvenanceTab_Click(object sender, RoutedEventArgs e)
    {
        if (sender is Button { Tag: string tabName, DataContext: QATurnViewModel turn })
        {
            turn.ToggleTab(tabName);
        }
    }

    private void ProvenanceCardItem_Click(object sender, RoutedEventArgs e)
    {
        if (sender is FrameworkElement { DataContext: ProvenanceCardDto card })
        {
            card.IsExpanded = !card.IsExpanded;
        }
    }
}