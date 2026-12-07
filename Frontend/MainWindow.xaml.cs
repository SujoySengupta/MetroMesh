using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Linq;
using MetroMesh.Models;
using MetroMesh.ViewModels;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using Windows.ApplicationModel.DataTransfer;
using Windows.Storage;
using Windows.System;

namespace MetroMesh;

public sealed partial class MainWindow : Window, INotifyPropertyChanged
{
    private int _wheelDeltaAccumulator;
    private long _lastWheelEventMs;
    private long _lastStationSwitchMs;
    private bool _armedClearData;

    public MainViewModel ViewModel { get; } = new();
    public event PropertyChangedEventHandler? PropertyChanged;

    private double _maxPromptBoxHeight = 240;
    public double MaxPromptBoxHeight
    {
        get => _maxPromptBoxHeight;
        private set
        {
            if (Math.Abs(_maxPromptBoxHeight - value) > 1)
            {
                _maxPromptBoxHeight = value;
                PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(nameof(MaxPromptBoxHeight)));
            }
        }
    }

    private double _promptBoxHeight = 40;
    public double PromptBoxHeight
    {
        get => _promptBoxHeight;
        private set
        {
            if (double.IsNaN(_promptBoxHeight) != double.IsNaN(value) ||
                Math.Abs(_promptBoxHeight - value) > 0.5)
            {
                _promptBoxHeight = value;
                PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(nameof(PromptBoxHeight)));
            }
        }
    }

    public MainWindow()
    {
        this.InitializeComponent();
        this.AppWindow.SetIcon(
            Path.Combine(AppContext.BaseDirectory, "Assets", "AppIcon.ico"));

        MaxPromptBoxHeight = Math.Max(
            110,
            ((Content as FrameworkElement)?.ActualHeight ?? 720) / 3.0);
        this.SizeChanged += (_, args) =>
            MaxPromptBoxHeight = Math.Max(110, args.Size.Height / 3.0);

        if (this.Content is UIElement rootElement)
        {
            rootElement.AddHandler(
                UIElement.PointerPressedEvent,
                new PointerEventHandler(Root_PointerPressed),
                handledEventsToo: true);
        }

        SetMinimumWindowSize(960, 580);

        ViewModel.ConfirmModelDownloadAsync = async model =>
        {
            double totalMb = model.SizeGb * 1024.0;
            int minSec = Math.Max(15, (int)Math.Round(totalMb / 25.0));
            int maxSec = Math.Max(30, (int)Math.Round(totalMb / 10.0));

            string etaText = maxSec >= 120
                ? $"~{Math.Max(1, minSec / 60)}–{Math.Max(2, (int)Math.Ceiling(maxSec / 60.0))} minutes"
                : $"~{minSec}–{maxSec} seconds";

            var panel = new StackPanel { Spacing = 10 };
            panel.Children.Add(new TextBlock
            {
                Text = $"\"{model.Name}\" is not installed locally yet.",
                FontSize = 15,
                FontWeight = Microsoft.UI.Text.FontWeights.SemiBold,
                TextWrapping = TextWrapping.Wrap
            });
            panel.Children.Add(new TextBlock
            {
                Text = $"• Download Size: {model.SizeLabel}\n" +
                       $"• Estimated Time: {etaText} (at 10–25 MB/s)\n" +
                       "• Embeddings: Locked to nomic-embed-text",
                FontSize = 13,
                LineHeight = 22,
                TextWrapping = TextWrapping.Wrap
            });
            panel.Children.Add(new TextBlock
            {
                Text = "Do you want to download and activate this model now?",
                FontSize = 13,
                Foreground = (Brush)Application.Current.Resources["TextFillColorSecondaryBrush"],
                TextWrapping = TextWrapping.Wrap
            });

            var dialog = new ContentDialog
            {
                Title = "Download Local AI Model?",
                Content = panel,
                PrimaryButtonText = "Download",
                CloseButtonText = "Cancel",
                DefaultButton = ContentDialogButton.Primary,
                XamlRoot = this.Content.XamlRoot
            };

            return await dialog.ShowAsync() == ContentDialogResult.Primary;
        };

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
            var allowedExtensions = new HashSet<string>(StringComparer.OrdinalIgnoreCase)
            {
                ".pdf", ".docx", ".csv", ".txt", ".md"
            };
            var allowedItems = new List<IStorageItem>();
            var unsupportedNames = new List<string>();

            foreach (var item in items)
            {
                if (item is StorageFile file && allowedExtensions.Contains(file.FileType))
                {
                    allowedItems.Add(file);
                }
                else
                {
                    unsupportedNames.Add(item.Name);
                }
            }

            if (unsupportedNames.Count > 0)
            {
                var dialog = new ContentDialog
                {
                    Title = "Unsupported files",
                    Content =
                        "These files were not uploaded. Supported types: " +
                        ".pdf, .docx, .csv, .txt, .md.\n\n" +
                        string.Join("\n", unsupportedNames),
                    CloseButtonText = "OK",
                    XamlRoot = this.Content.XamlRoot
                };
                await dialog.ShowAsync();
            }

            if (allowedItems.Count > 0)
            {
                await ViewModel.HandleDroppedFilesAsync(allowedItems);
            }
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

    private void PromptBox_PreviewKeyDown(object sender, KeyRoutedEventArgs e)
    {
        if (e.Key == VirtualKey.Enter)
        {
            var shiftState = Microsoft.UI.Input.InputKeyboardSource.GetKeyStateForCurrentThread(VirtualKey.Shift);
            bool isShiftDown =
                (shiftState & Windows.UI.Core.CoreVirtualKeyStates.Down) == Windows.UI.Core.CoreVirtualKeyStates.Down;

            if (!isShiftDown)
            {
                e.Handled = true;
                if (ViewModel.SendOrStopCommand.CanExecute(null))
                {
                    ViewModel.SendOrStopCommand.Execute(null);
                    PromptBoxHeight = 40;
                    PromptTextBox.InvalidateMeasure();
                }
            }
        }
    }

    private void PromptTextBox_TextChanged(object sender, TextChangedEventArgs e)
    {
        var text = PromptTextBox.Text ?? string.Empty;
        bool isMultiLine = text.Contains('\n') || text.Contains('\r') || text.Length > 75;
        PromptBoxHeight = isMultiLine ? double.NaN : 40;
    }

    private void JumpToTurn_Click(object sender, RoutedEventArgs e)
    {
        if (sender is FrameworkElement { DataContext: QATurnViewModel turn })
        {
            ViewModel.SelectTurnByIndex(turn.Index - 1);
        }
    }

    private async void QuestionText_Tapped(object sender, TappedRoutedEventArgs e)
    {
        if (sender is not FrameworkElement { Tag: string fullQuestion } ||
            string.IsNullOrWhiteSpace(fullQuestion))
        {
            return;
        }

        var bodyScroller = new ScrollViewer
        {
            MaxHeight = 360,
            VerticalScrollBarVisibility = ScrollBarVisibility.Auto,
            Content = new TextBlock
            {
                Text = fullQuestion,
                FontSize = 15,
                TextWrapping = TextWrapping.Wrap,
                IsTextSelectionEnabled = true,
                LineHeight = 24
            }
        };

        var dialog = new ContentDialog
        {
            Title = "Full Question",
            Content = bodyScroller,
            PrimaryButtonText = "Copy",
            CloseButtonText = "Close",
            DefaultButton = ContentDialogButton.Close,
            XamlRoot = this.Content.XamlRoot
        };

        dialog.PrimaryButtonClick += (_, args) =>
        {
            args.Cancel = true;
            var package = new DataPackage();
            package.SetText(fullQuestion);
            Clipboard.SetContent(package);
            dialog.PrimaryButtonText = "Copied ✓";
        };

        await dialog.ShowAsync();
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
        picker.FileTypeFilter.Add(".docx");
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

    private async void OpenSettings_Click(object sender, RoutedEventArgs e)
    {
        if (SettingsOverlay.Visibility == Visibility.Visible) return;

        _armedClearData = false;
        ClearAllDataButton.Content = new TextBlock
        {
            Text = "Clear All Data (Chats, Files & Vectors)",
            FontSize = 12,
            FontWeight = Microsoft.UI.Text.FontWeights.SemiBold
        };
        ViewModel.SettingsStatusMessage = "Loading settings...";
        SettingsOverlay.Visibility = Visibility.Visible;

        try
        {
            await ViewModel.RefreshSettingsAsync();
        }
        catch (Exception ex)
        {
            ViewModel.SettingsStatusMessage = $"Settings error: {ex.Message}";
        }
    }

    private void CloseSettings_Click(object sender, RoutedEventArgs e)
    {
        SettingsOverlay.Visibility = Visibility.Collapsed;
        _armedClearData = false;
    }

    private void SettingsBackdrop_Tapped(object sender, TappedRoutedEventArgs e)
    {
        SettingsOverlay.Visibility = Visibility.Collapsed;
        _armedClearData = false;
    }

    private void SettingsCard_Tapped(object sender, TappedRoutedEventArgs e)
        => e.Handled = true;

    private async void ClearAllData_Click(object sender, RoutedEventArgs e)
    {
        if (!_armedClearData)
        {
            _armedClearData = true;
            ClearAllDataButton.Content = new TextBlock
            {
                Text = "Click Again to Confirm Permanent Wipe",
                FontSize = 12,
                FontWeight = Microsoft.UI.Text.FontWeights.SemiBold
            };
            return;
        }

        ClearAllDataButton.IsEnabled = false;
        try
        {
            await ViewModel.ClearAllDataCommand.ExecuteAsync(null);
            ClearAllDataButton.Content = new TextBlock
            {
                Text = ViewModel.SettingsOperationSucceeded
                    ? "All Data Cleared"
                    : "Clear Failed - Try Again",
                FontSize = 12,
                FontWeight = Microsoft.UI.Text.FontWeights.SemiBold
            };
            _armedClearData = false;
        }
        catch (Exception ex)
        {
            ViewModel.SettingsStatusMessage = $"Failed to clear data: {ex.Message}";
            ClearAllDataButton.Content = new TextBlock
            {
                Text = "Clear Failed - Try Again",
                FontSize = 12,
                FontWeight = Microsoft.UI.Text.FontWeights.SemiBold
            };
            _armedClearData = false;
        }
        finally
        {
            ClearAllDataButton.IsEnabled = true;
        }
    }

    private async void UninstallModel_Click(object sender, RoutedEventArgs e)
    {
        if (sender is not Button button || button.Tag is not string modelName)
            return;

        button.IsEnabled = false;
        button.Content = "Removing...";
        try
        {
            await ViewModel.UninstallModelCommand.ExecuteAsync(modelName);
            button.Content = ViewModel.SettingsOperationSucceeded
                ? "Uninstalled"
                : "Retry";
            button.IsEnabled = !ViewModel.SettingsOperationSucceeded;
        }
        catch (Exception ex)
        {
            ViewModel.SettingsStatusMessage = $"Uninstall failed: {ex.Message}";
            button.Content = "Retry";
            button.IsEnabled = true;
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