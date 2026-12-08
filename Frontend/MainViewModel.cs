using System;
using System.Collections.Generic;
using System.Collections.ObjectModel;
using System.Linq;
using System.Net;
using System.Net.Http;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using CommunityToolkit.Mvvm.ComponentModel;
using CommunityToolkit.Mvvm.Input;
using MetroMesh.Models;
using MetroMesh.Services;
using Microsoft.UI;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Media;
using Windows.Storage;

namespace MetroMesh.ViewModels;

public partial class MainViewModel : ObservableObject
{
    private readonly BackendClient _client = new();
    private CancellationTokenSource? _streamCts;
    private CancellationTokenSource? _pollCts;
    private CancellationTokenSource? _modelPullCts;
    private readonly List<SourceItemViewModel> _allSources = new();



    public ObservableCollection<SourceItemViewModel> Sources { get; } = new();
    public ObservableCollection<QATurnViewModel> Turns { get; } = new();
    public ObservableCollection<GraphNodeDto> GraphNodes { get; } = new();
    public ObservableCollection<GraphEdgeDto> GraphEdges { get; } = new();
    public ObservableCollection<NotebookDto> Notebooks { get; } = new();
    public ObservableCollection<ModelOptionViewModel> AvailableModels { get; } = new();

    [ObservableProperty] private string _notebookId = string.Empty;
    [ObservableProperty] private string _promptInput = string.Empty;
    [ObservableProperty] private string _linkInput = string.Empty;
    [ObservableProperty] private string _docDateInput = string.Empty;
    [ObservableProperty] private bool _isStreaming;
    [ObservableProperty] private bool _isGraphViewOpen;
    [ObservableProperty] private string _connectionStatus = "CONNECTING TO LOCAL ENGINE...";
    [ObservableProperty] private string _selectedSourceFilter = "ALL";
    [ObservableProperty] private QATurnViewModel? _activeTurn;
    [ObservableProperty] private int _activeTurnIndex;
    [ObservableProperty] private NotebookDto? _selectedNotebook;
    [ObservableProperty] private bool _isChatSidebarOpen;
    [ObservableProperty] private ModelOptionViewModel? _selectedModelOption;
    [ObservableProperty] private string _hardwareBannerText = "Detecting hardware...";
    [ObservableProperty] private bool _isDownloadingModel;
    [ObservableProperty] private int _modelDownloadPercent;
    [ObservableProperty] private string _modelDownloadStatusText = string.Empty;
    [ObservableProperty] private string _totalStorageLabel = "0 B";
    [ObservableProperty] private string _dbStorageLabel = "0 B";
    [ObservableProperty] private string _uploadsStorageLabel = "0 B";
    [ObservableProperty] private string _settingsStatusMessage = string.Empty;
    [ObservableProperty] private bool _settingsOperationSucceeded;

    private bool _suppressModelSwitch;
    private ModelOptionViewModel? _lastConfirmedModel;

    public Func<ModelOptionViewModel, Task<bool>>? ConfirmModelDownloadAsync { get; set; }

    public string ActionButtonLabel => IsStreaming ? "STOP ■" : "ASK →";
    public string HeaderSubtitle => SelectedNotebook is { Title: { Length: > 0 } title }
        ? $"{title.ToUpperInvariant()} • LOCAL SQLITE-VEC"
        : ConnectionStatus;
    public bool CanGoPrev => ActiveTurnIndex > 0;
    public bool CanGoNext => ActiveTurnIndex < Turns.Count - 1;
    public bool ShowEmptySourcesState => Sources.Count == 0;
    public bool HasNoTurns => Turns.Count == 0;
    public bool CanSelectModel => !IsDownloadingModel;
    public bool HasModelDownloadStatus => !string.IsNullOrWhiteSpace(ModelDownloadStatusText);
    public bool ShowModelDownloadStatus => !IsDownloadingModel && HasModelDownloadStatus;
    public IEnumerable<ModelOptionViewModel> InstalledModelsList =>
        AvailableModels.Where(model => model.IsInstalled);
    public string EmptySourcesTitle => SelectedSourceFilter switch
    {
        "SUPERSEDED" => "NO SUPERSEDED SOURCES",
        "CONFLICTS" => "NO CONFLICTS DETECTED",
        _ => "DRAG AND DROP FILES HERE"
    };
    public string EmptySourcesSubtitle => SelectedSourceFilter switch
    {
        "SUPERSEDED" => "All indexed documents are currently active. Click below to add newer versions.",
        "CONFLICTS" => "Your indexed sources have no contradictory claims. Click below to add more files.",
        _ => "or click to browse (.pdf, .docx, .csv, .txt)"
    };

    public Brush AllFilterBackground => SelectedSourceFilter == "ALL"
        ? CreateTintedBrush((Windows.UI.Color)Application.Current.Resources["SystemAccentColor"], 45)
        : new SolidColorBrush(Colors.Transparent);

    public Brush AllFilterBorder => SelectedSourceFilter == "ALL"
        ? new SolidColorBrush((Windows.UI.Color)Application.Current.Resources["SystemAccentColor"])
        : new SolidColorBrush(Colors.Transparent);

    public Brush AllFilterForeground => SelectedSourceFilter == "ALL"
        ? new SolidColorBrush(Colors.White)
        : (Brush)Application.Current.Resources["TextFillColorSecondaryBrush"];

    public Brush ConflictsFilterBackground => SelectedSourceFilter == "CONFLICTS"
        ? new SolidColorBrush(Windows.UI.Color.FromArgb(48, 232, 108, 0))
        : new SolidColorBrush(Colors.Transparent);

    public Brush ConflictsFilterBorder => SelectedSourceFilter == "CONFLICTS"
        ? new SolidColorBrush(Windows.UI.Color.FromArgb(220, 232, 108, 0))
        : new SolidColorBrush(Colors.Transparent);

    public Brush ConflictsFilterForeground => SelectedSourceFilter == "CONFLICTS"
        ? new SolidColorBrush(Windows.UI.Color.FromArgb(255, 255, 160, 64))
        : (Brush)Application.Current.Resources["TextFillColorSecondaryBrush"];

    public Brush SupersededFilterBackground => SelectedSourceFilter == "SUPERSEDED"
        ? new SolidColorBrush(Windows.UI.Color.FromArgb(48, 158, 140, 252))
        : new SolidColorBrush(Colors.Transparent);

    public Brush SupersededFilterBorder => SelectedSourceFilter == "SUPERSEDED"
        ? new SolidColorBrush(Windows.UI.Color.FromArgb(220, 158, 140, 252))
        : new SolidColorBrush(Colors.Transparent);

    public Brush SupersededFilterForeground => SelectedSourceFilter == "SUPERSEDED"
        ? new SolidColorBrush(Windows.UI.Color.FromArgb(255, 198, 186, 255))
        : (Brush)Application.Current.Resources["TextFillColorSecondaryBrush"];

    public Brush ChatSidebarButtonBackground => IsChatSidebarOpen
        ? new SolidColorBrush((Windows.UI.Color)Application.Current.Resources["SystemAccentColor"])
        : (Brush)Application.Current.Resources["SubtleFillColorSecondaryBrush"];

    public Brush ChatSidebarButtonForeground => IsChatSidebarOpen
        ? new SolidColorBrush(Colors.White)
        : (Brush)Application.Current.Resources["TextFillColorPrimaryBrush"];

    public Brush GraphButtonBackground => IsGraphViewOpen
        ? new SolidColorBrush((Windows.UI.Color)Application.Current.Resources["SystemAccentColor"])
        : (Brush)Application.Current.Resources["SubtleFillColorSecondaryBrush"];

    public Brush GraphButtonForeground => IsGraphViewOpen
        ? new SolidColorBrush(Colors.White)
        : (Brush)Application.Current.Resources["TextFillColorPrimaryBrush"];

    public MainViewModel()
    {
        Sources.CollectionChanged += (_, _) => OnPropertyChanged(nameof(ShowEmptySourcesState));
        Turns.CollectionChanged += (_, _) => OnPropertyChanged(nameof(HasNoTurns));
    }

    partial void OnIsStreamingChanged(bool value) => OnPropertyChanged(nameof(ActionButtonLabel));
    partial void OnConnectionStatusChanged(string value) => OnPropertyChanged(nameof(HeaderSubtitle));

    partial void OnIsDownloadingModelChanged(bool value)
    {
        OnPropertyChanged(nameof(CanSelectModel));
        OnPropertyChanged(nameof(ShowModelDownloadStatus));
    }

    partial void OnModelDownloadStatusTextChanged(string value)
    {
        OnPropertyChanged(nameof(HasModelDownloadStatus));
        OnPropertyChanged(nameof(ShowModelDownloadStatus));
    }

    partial void OnSelectedSourceFilterChanged(string value)
    {
        ApplySourceFilter();
    }

    partial void OnIsChatSidebarOpenChanged(bool value)
    {
        if (value && IsGraphViewOpen) IsGraphViewOpen = false;
        OnPropertyChanged(nameof(ChatSidebarButtonBackground));
        OnPropertyChanged(nameof(ChatSidebarButtonForeground));
    }

    partial void OnIsGraphViewOpenChanged(bool value)
    {
        if (value && IsChatSidebarOpen) IsChatSidebarOpen = false;
        OnPropertyChanged(nameof(GraphButtonBackground));
        OnPropertyChanged(nameof(GraphButtonForeground));
    }

    partial void OnSelectedNotebookChanged(NotebookDto? oldValue, NotebookDto? newValue)
    {
        if (oldValue is not null)
            oldValue.PropertyChanged -= OnSelectedNotebookPropertyChanged;
        if (newValue is not null)
            newValue.PropertyChanged += OnSelectedNotebookPropertyChanged;

        OnPropertyChanged(nameof(HeaderSubtitle));
    }

    private void OnSelectedNotebookPropertyChanged(object? sender, System.ComponentModel.PropertyChangedEventArgs e)
    {
        if (e.PropertyName == nameof(NotebookDto.Title))
        {
            OnPropertyChanged(nameof(HeaderSubtitle));
        }
    }

    partial void OnActiveTurnIndexChanged(int value)
    {
        for (int i = 0; i < Turns.Count; i++)
        {
            Turns[i].IsSelected = (i == value);
        }
        ActiveTurn = (value >= 0 && value < Turns.Count) ? Turns[value] : null;
        OnPropertyChanged(nameof(CanGoPrev));
        OnPropertyChanged(nameof(CanGoNext));
    }

    [RelayCommand]
    private void SetSourceFilter(string filter)
    {
        if (SelectedSourceFilter == filter)
            ApplySourceFilter();
        else
            SelectedSourceFilter = filter;
    }

    private void ApplySourceFilter()
    {
        Sources.Clear();
        IEnumerable<SourceItemViewModel> filtered = SelectedSourceFilter switch
        {
            "CONFLICTS" => _allSources.Where(s => s.Badge == "CONFLICT"),
            "SUPERSEDED" => _allSources.Where(s =>
                string.Equals(s.Status, "SUPERSEDED", StringComparison.OrdinalIgnoreCase) ||
                string.Equals(s.Badge, "SUPERSEDED", StringComparison.OrdinalIgnoreCase) ||
                s.SupersededCount > 0),
            _ => _allSources
        };
        foreach (var s in filtered) Sources.Add(s);
        NotifySourceFilterProperties();
    }

    private void NotifySourceFilterProperties()
    {
        OnPropertyChanged(nameof(AllFilterBackground));
        OnPropertyChanged(nameof(AllFilterBorder));
        OnPropertyChanged(nameof(AllFilterForeground));
        OnPropertyChanged(nameof(ConflictsFilterBackground));
        OnPropertyChanged(nameof(ConflictsFilterBorder));
        OnPropertyChanged(nameof(ConflictsFilterForeground));
        OnPropertyChanged(nameof(SupersededFilterBackground));
        OnPropertyChanged(nameof(SupersededFilterBorder));
        OnPropertyChanged(nameof(SupersededFilterForeground));
        OnPropertyChanged(nameof(EmptySourcesTitle));
        OnPropertyChanged(nameof(EmptySourcesSubtitle));
        OnPropertyChanged(nameof(ShowEmptySourcesState));
    }

    private static SolidColorBrush CreateTintedBrush(Windows.UI.Color baseColor, byte alpha)
        => new(Windows.UI.Color.FromArgb(alpha, baseColor.R, baseColor.G, baseColor.B));

    [RelayCommand]
    private void GoFirstTurn() => SelectTurnByIndex(0);

    [RelayCommand]
    private void GoPrevTurn() => SelectTurnByIndex(ActiveTurnIndex - 1);

    [RelayCommand]
    private void GoNextTurn() => SelectTurnByIndex(ActiveTurnIndex + 1);

    [RelayCommand]
    private void GoLastTurn() => SelectTurnByIndex(Turns.Count - 1);

    public void SelectTurnByIndex(int index)
    {
        if (Turns.Count == 0) return;
        ActiveTurnIndex = Math.Clamp(index, 0, Turns.Count - 1);
    }

    public async Task InitializeAsync()
    {
        try
        {
            var existing = await _client.ListNotebooksAsync();
            Notebooks.Clear();
            foreach (var nb in existing) Notebooks.Add(nb);

            NotebookDto? emptyReusable = null;
            if (Notebooks.FirstOrDefault() is { } latest)
            {
                var messages = await _client.ListMessagesAsync(latest.Id);
                var sources = await _client.ListSourcesAsync(latest.Id);
                if (messages.Count == 0 && sources.Count == 0)
                    emptyReusable = latest;
            }

            if (emptyReusable is not null)
                await SwitchToNotebookAsync(emptyReusable);
            else
                await CreateNewChatAsync();

            await LoadHardwareModelsAsync();
            ConnectionStatus = "TEMPORAL WORKSPACE • LOCAL SQLITE-VEC";
        }
        catch (Exception ex)
        {
            ConnectionStatus = $"BACKEND OFFLINE ({ex.Message})";
        }
    }

    public async Task<bool> LoadHardwareModelsAsync()
    {
        try
        {
            var info = await _client.GetSystemModelsAsync();
            HardwareBannerText =
                $"Suggested for {info.HardwareSummary} • Embeddings locked to {info.EmbeddingModel}";

            _suppressModelSwitch = true;
            try
            {
                AvailableModels.Clear();
                foreach (var model in info.Models)
                    AvailableModels.Add(model);

                SelectedModelOption = AvailableModels.FirstOrDefault(model => model.Name == info.ActiveModel)
                    ?? AvailableModels.FirstOrDefault(model => model.IsBest)
                    ?? AvailableModels.FirstOrDefault();
                _lastConfirmedModel = SelectedModelOption;
            }
            finally
            {
                _suppressModelSwitch = false;
            }
            OnPropertyChanged(nameof(InstalledModelsList));
            return true;
        }
        catch (Exception ex)
        {
            HardwareBannerText = $"Unable to load model recommendations: {ex.Message}";
            return false;
        }
    }

    public async Task<bool> RefreshSettingsAsync()
    {
        try
        {
            var stats = await _client.GetStorageStatsAsync();
            TotalStorageLabel = stats.TotalLabel;
            DbStorageLabel = stats.DbLabel;
            UploadsStorageLabel = stats.UploadsLabel;

            var modelsLoaded = await LoadHardwareModelsAsync();
            OnPropertyChanged(nameof(InstalledModelsList));
            if (!modelsLoaded)
            {
                SettingsStatusMessage = HardwareBannerText;
                return false;
            }

            SettingsStatusMessage = string.Empty;
            return true;
        }
        catch (Exception ex)
        {
            SettingsStatusMessage = $"Error loading settings: {ex.Message}";
            return false;
        }
    }

    [RelayCommand]
    private async Task ClearAllDataAsync()
    {
        SettingsOperationSucceeded = false;
        var dataCleared = false;
        try
        {
            _streamCts?.Cancel();
            _pollCts?.Cancel();
            await _client.ClearAllStorageAsync();
            dataCleared = true;

            Notebooks.Clear();
            _allSources.Clear();
            Sources.Clear();
            Turns.Clear();
            GraphNodes.Clear();
            GraphEdges.Clear();
            SelectedNotebook = null;
            NotebookId = string.Empty;
            ActiveTurn = null;
            ActiveTurnIndex = 0;
            SelectedSourceFilter = "ALL";

            await CreateNewChatAsync();
            SettingsOperationSucceeded = true;
            var settingsLoaded = await RefreshSettingsAsync();
            SettingsStatusMessage = settingsLoaded
                ? "All chats, indexed vectors, and uploaded files have been cleared."
                : $"All data was cleared. {SettingsStatusMessage}";
        }
        catch (Exception ex)
        {
            SettingsOperationSucceeded = dataCleared;
            SettingsStatusMessage = dataCleared
                ? $"Data was cleared, but the workspace could not be refreshed: {ex.Message}"
                : $"Failed to clear data: {ex.Message}";
        }
    }

    [RelayCommand]
    private async Task UninstallModelAsync(string? modelName)
    {
        SettingsOperationSucceeded = false;
        if (string.IsNullOrWhiteSpace(modelName))
        {
            SettingsStatusMessage = "Select an installed model to uninstall.";
            return;
        }

        try
        {
            await _client.UninstallModelAsync(modelName);
            SettingsOperationSucceeded = true;
            var settingsLoaded = await RefreshSettingsAsync();
            SettingsStatusMessage = settingsLoaded
                ? $"Uninstalled {modelName}."
                : $"Uninstalled {modelName}. {SettingsStatusMessage}";
        }
        catch (Exception ex)
        {
            SettingsStatusMessage = $"Uninstall failed: {ex.Message}";
        }
    }

    async partial void OnSelectedModelOptionChanged(ModelOptionViewModel? value)
    {
        if (_suppressModelSwitch || value is null)
            return;

        try
        {
            if (value.IsInstalled)
            {
                await _client.SelectModelAsync(value.Name);
                _lastConfirmedModel = value;
                ModelDownloadStatusText = $"Active chat model: {value.Name}";
                return;
            }

            await Task.Delay(120);
            bool approved = ConfirmModelDownloadAsync is not null &&
                await ConfirmModelDownloadAsync(value);
            if (!approved)
            {
                ModelDownloadStatusText = string.Empty;
                RestoreSelectedModel();
                return;
            }

            await StartModelDownloadAsync(value);
        }
        catch (Exception ex)
        {
            ModelDownloadStatusText = $"Model switch error: {ex.Message}";
            RestoreSelectedModel();
        }
    }

    private async Task StartModelDownloadAsync(ModelOptionViewModel model)
    {
        _modelPullCts?.Dispose();
        var pullCts = new CancellationTokenSource();
        _modelPullCts = pullCts;
        var cancellationToken = pullCts.Token;

        IsDownloadingModel = true;
        ModelDownloadPercent = 0;
        ModelDownloadStatusText = $"Connecting to Ollama to pull {model.Name} ({model.SizeLabel})...";

        long lastUiUpdateMs = 0;

        try
        {
            bool pullCompleted = await Task.Run(async () =>
            {
                bool completed = false;
                await foreach (var (status, percent, speedMbps, etaSeconds, done) in
                               _client.PullModelStreamAsync(model.Name, cancellationToken).ConfigureAwait(false))
                {
                    if (status.StartsWith("Error:", StringComparison.Ordinal))
                        throw new InvalidOperationException(status);

                    long now = Environment.TickCount64;
                    if (!done && now - lastUiUpdateMs < 250)
                        continue;
                    lastUiUpdateMs = now;

                    var etaText = etaSeconds > 0
                        ? $" • ETA {etaSeconds / 60}m {etaSeconds % 60}s"
                        : string.Empty;
                    string statusText = speedMbps > 0
                        ? $"Downloading {model.Name}: {percent}% ({speedMbps:0.0} MB/s){etaText}"
                        : $"{status} ({percent}%){etaText}";
                    App.MainWindowDispatcher?.TryEnqueue(() =>
                    {
                        if (!ReferenceEquals(_modelPullCts, pullCts))
                            return;
                        ModelDownloadPercent = percent;
                        ModelDownloadStatusText = statusText;
                    });

                    if (done && !cancellationToken.IsCancellationRequested)
                    {
                        await _client.SelectModelAsync(model.Name).ConfigureAwait(false);
                        completed = true;
                    }
                }
                return completed;
            }, cancellationToken);

            if (pullCompleted)
            {
                model.IsInstalled = true;
                _lastConfirmedModel = model;
                ModelDownloadPercent = 100;
                ModelDownloadStatusText = $"Active chat model: {model.Name}";
            }

            if (!pullCompleted && !cancellationToken.IsCancellationRequested)
                throw new InvalidOperationException("The model download ended before Ollama reported success.");

            if (!pullCompleted)
            {
                ModelDownloadStatusText = "Download cancelled.";
                RestoreSelectedModel();
            }
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
        {
            ModelDownloadStatusText = "Download cancelled.";
            RestoreSelectedModel();
        }
        catch (Exception ex)
        {
            ModelDownloadStatusText = $"Download failed: {ex.Message}";
            RestoreSelectedModel();
        }
        finally
        {
            IsDownloadingModel = false;
            if (ReferenceEquals(_modelPullCts, pullCts))
                _modelPullCts = null;
            pullCts.Dispose();
        }
    }

    private void RestoreSelectedModel()
    {
        _suppressModelSwitch = true;
        try
        {
            SelectedModelOption = _lastConfirmedModel;
        }
        finally
        {
            _suppressModelSwitch = false;
        }
    }

    [RelayCommand]
    private void CancelModelDownload()
    {
        if (_modelPullCts is { IsCancellationRequested: false } pullCts)
        {
            ModelDownloadStatusText = "Cancelling model download...";
            pullCts.Cancel();
        }
    }

    [RelayCommand]
    private void ToggleChatSidebar() => IsChatSidebarOpen = !IsChatSidebarOpen;

    [RelayCommand]
    private async Task CreateNewChatAsync()
    {
        _streamCts?.Cancel();
        var title = $"Chat {Notebooks.Count + 1:D2}";
        var created = await _client.CreateNotebookAsync(title);
        Notebooks.Insert(0, created);
        await SwitchToNotebookAsync(created);
        IsChatSidebarOpen = false;
    }

    public async Task SwitchToNotebookAsync(NotebookDto notebook)
    {
        _streamCts?.Cancel();
        SelectedNotebook = notebook;
        NotebookId = notebook.Id;
        Turns.Clear();
        ActiveTurn = null;
        ActiveTurnIndex = 0;

        await RefreshSourcesAndGraphAsync();

        var history = await _client.ListMessagesAsync(notebook.Id);
        int turnNum = 1;
        QATurnViewModel? pendingTurn = null;

        foreach (var message in history)
        {
            if (message.Role == "user")
            {
                var shortLabel = message.Content.Length > 20
                    ? message.Content[..20].ToUpperInvariant() + "…"
                    : message.Content.ToUpperInvariant();
                pendingTurn = new QATurnViewModel
                {
                    Index = turnNum++,
                    ShortTitle = shortLabel,
                    Question = message.Content,
                    IsStreaming = false
                };
                Turns.Add(pendingTurn);
            }
            else if (message.Role == "assistant" && pendingTurn is not null)
            {
                pendingTurn.AnswerText = message.Content;
                pendingTurn.WasStopped = message.Status == "CANCELLED";
                if (!string.IsNullOrWhiteSpace(message.CitationsJson))
                {
                    var cards = JsonSerializer.Deserialize<List<ProvenanceCardDto>>(message.CitationsJson) ?? new();
                    pendingTurn.SetCards(cards);
                }
                pendingTurn = null;
            }
        }

        if (Turns.Count > 0)
        {
            SelectTurnByIndex(Turns.Count - 1);
        }
    }

    public async Task HandleDroppedFilesAsync(IReadOnlyList<IStorageItem> items)
    {
        if (string.IsNullOrEmpty(NotebookId)) return;

        SelectedSourceFilter = "ALL";
        var notebookId = NotebookId;
        var dateTag = string.IsNullOrWhiteSpace(DocDateInput) ? null : DocDateInput.Trim();

        foreach (var item in items)
        {
            if (item is not StorageFile file) continue;

            var cts = new CancellationTokenSource();
            var optimistic = new SourceItemViewModel
            {
                Id = Guid.NewGuid().ToString(),
                NotebookId = notebookId,
                Title = file.Name,
                SourceType = file.FileType.TrimStart('.'),
                DocDate = dateTag,
                Status = "UPLOADING",
                Badge = "UPLOADING",
                Progress = 5,
                UploadCts = cts
            };
            _allSources.Insert(0, optimistic);
            ApplySourceFilter();

            try
            {
                await _client.UploadFileAsync(notebookId, file, dateTag, cts.Token);
            }
            catch (OperationCanceledException)
            {
                _allSources.Remove(optimistic);
                ApplySourceFilter();
            }
            catch (Exception ex)
            {
                optimistic.Status = "FAILED";
                optimistic.Badge = "FAILED";
                optimistic.ErrorMessage = ex.Message;
            }
            finally
            {
                optimistic.UploadCts = null;
                cts.Dispose();
            }
        }

        await RefreshSourcesAndGraphAsync();
    }

    public async Task StopSourceUploadAsync(SourceItemViewModel source)
    {
        if (source.UploadCts is { IsCancellationRequested: false } cts)
        {
            cts.Cancel();
        }

        _allSources.Remove(source);
        ApplySourceFilter();

        try
        {
            await _client.DeleteSourceAsync(source.Id);
            await RefreshSourcesAndGraphAsync();
        }
        catch (HttpRequestException ex) when (ex.StatusCode == HttpStatusCode.NotFound)
        {
            // The upload may have been canceled before the backend registered the source.
        }
    }

    [RelayCommand]
    private async Task AddLinkAsync()
    {
        if (string.IsNullOrEmpty(NotebookId) || string.IsNullOrWhiteSpace(LinkInput)) return;
        var url = LinkInput.Trim();
        LinkInput = string.Empty;

        await _client.IngestLinkAsync(NotebookId, url, null);
        await RefreshSourcesAndGraphAsync();
    }

    public async Task ToggleSourceActiveAsync(SourceItemViewModel source)
        => await _client.ToggleSourceAsync(source.Id, source.IsActive);

    [RelayCommand]
    private async Task DeleteSourceAsync(SourceItemViewModel? source)
    {
        if (source is null) return;
        Sources.Remove(source);
        await _client.DeleteSourceAsync(source.Id);
        await RefreshSourcesAndGraphAsync();
    }

    public async Task RefreshSourcesAndGraphAsync()
    {
        if (string.IsNullOrEmpty(NotebookId)) return;

        var latest = await _client.ListSourcesAsync(NotebookId);
        _allSources.Clear();
        _allSources.AddRange(latest);
        ApplySourceFilter();

        var graph = await _client.GetGraphAsync(NotebookId);
        GraphNodes.Clear();
        foreach (var n in graph.Nodes) GraphNodes.Add(n);
        GraphEdges.Clear();
        foreach (var e in graph.Edges) GraphEdges.Add(e);

        if (_allSources.Any(s => s.IsInProgress))
            StartPollingLoop();
    }
    public async Task TogglePinNotebookAsync(NotebookDto nb)
    {
        var updated = await _client.UpdateNotebookAsync(nb.Id, isPinned: !nb.IsPinned);
        nb.IsPinned = updated.IsPinned;

        // Re-sort pinned chats to the top
        var sorted = Notebooks.OrderByDescending(n => n.IsPinned).ToList();
        Notebooks.Clear();
        foreach (var item in sorted) Notebooks.Add(item);
    }

    public async Task RenameNotebookAsync(NotebookDto nb, string newTitle)
    {
        if (string.IsNullOrWhiteSpace(newTitle)) return;
        var updated = await _client.UpdateNotebookAsync(nb.Id, title: newTitle.Trim());
        nb.Title = updated.Title;
    }

    public async Task DeleteNotebookCompletelyAsync(NotebookDto nb)
    {
        await _client.DeleteNotebookAsync(nb.Id);
        Notebooks.Remove(nb);

        if (SelectedNotebook?.Id == nb.Id)
        {
            if (Notebooks.Count > 0)
                await SwitchToNotebookAsync(Notebooks[0]);
            else
                await CreateNewChatAsync();
        }
    }

    private void StartPollingLoop()
    {
        _pollCts?.Cancel();
        _pollCts = new CancellationTokenSource();
        var ct = _pollCts.Token;

        _ = Task.Run(async () =>
        {
            while (!ct.IsCancellationRequested)
            {
                await Task.Delay(1200, ct);
                if (string.IsNullOrEmpty(NotebookId)) break;
                var latest = await _client.ListSourcesAsync(NotebookId);
                var graph = await _client.GetGraphAsync(NotebookId);

                App.MainWindowDispatcher?.TryEnqueue(() =>
                {
                    _allSources.Clear();
                    _allSources.AddRange(latest);
                    ApplySourceFilter();
                    GraphNodes.Clear();
                    foreach (var n in graph.Nodes) GraphNodes.Add(n);
                    GraphEdges.Clear();
                    foreach (var e in graph.Edges) GraphEdges.Add(e);
                });

                if (!latest.Any(s => s.IsInProgress)) break;
            }
        }, ct);
    }

    [RelayCommand]
    private void ToggleGraphView() => IsGraphViewOpen = !IsGraphViewOpen;

    [RelayCommand]
    private async Task SendOrStopAsync()
    {
        if (IsStreaming)
        {
            _streamCts?.Cancel();
            return;
        }

        if (string.IsNullOrEmpty(NotebookId) || string.IsNullOrWhiteSpace(PromptInput)) return;

        var question = PromptInput.Trim();
        PromptInput = string.Empty;
        IsGraphViewOpen = false;

        var shortLabel = question.Length > 20 ? question[..20].ToUpperInvariant() + "…" : question.ToUpperInvariant();
        var turn = new QATurnViewModel
        {
            Index = Turns.Count + 1,
            ShortTitle = shortLabel,
            Question = question
        };
        Turns.Add(turn);
        int targetIdx = Turns.Count - 1;
        App.MainWindowDispatcher?.TryEnqueue(
            Microsoft.UI.Dispatching.DispatcherQueuePriority.Low,
            () => SelectTurnByIndex(targetIdx));
        if (Turns.Count == 1 && SelectedNotebook is { } currentNb)
        {
            _ = Task.Run(async () =>
            {
                try
                {
                    var titled = await _client.AutoTitleNotebookAsync(currentNb.Id, question);
                    App.MainWindowDispatcher?.TryEnqueue(() => currentNb.Title = titled.Title);
                }
                catch { }
            });
        }
        SelectTurnByIndex(Turns.Count - 1);

        _streamCts = new CancellationTokenSource();
        var ct = _streamCts.Token;
        IsStreaming = true;

        // Run SSE reading & JSON deserialization completely off the UI thread
        await Task.Run(async () =>
        {
            var buffer = new System.Text.StringBuilder();
            var lastFlush = Environment.TickCount64;

            try
            {
                await foreach (var ev in _client.StreamChatAsync(NotebookId, question, ct).ConfigureAwait(false))
                {
                    if (ev.EventName == "token")
                    {
                        using var doc = JsonDocument.Parse(ev.DataJson);
                        if (doc.RootElement.TryGetProperty("text", out var tok))
                        {
                            buffer.Append(tok.GetString());
                            long now = Environment.TickCount64;
                            if (now - lastFlush >= 40)
                            {
                                var chunk = buffer.ToString();
                                buffer.Clear();
                                lastFlush = now;
                                App.MainWindowDispatcher?.TryEnqueue(() => turn.AnswerText += chunk);
                            }
                        }
                    }
                    else if (ev.EventName == "cards")
                    {
                        using var doc = JsonDocument.Parse(ev.DataJson);
                        if (doc.RootElement.TryGetProperty("cards", out var cardsElem))
                        {
                            var parsedCards = JsonSerializer.Deserialize<List<ProvenanceCardDto>>(cardsElem.GetRawText()) ?? new();
                            App.MainWindowDispatcher?.TryEnqueue(() => turn.SetCards(parsedCards));
                        }
                    }
                    else if (ev.EventName == "done")
                    {
                        var doneEvent = JsonSerializer.Deserialize<StreamDoneDto>(ev.DataJson);
                        if (doneEvent is not null)
                        {
                            App.MainWindowDispatcher?.TryEnqueue(() =>
                            {
                                turn.LatencySec = doneEvent.LatencySec;
                                turn.PromptTokens = doneEvent.PromptEvalCount;
                                turn.EvalTokens = doneEvent.EvalCount;
                            });
                        }
                    }
                }
            }
            catch (OperationCanceledException)
            {
                App.MainWindowDispatcher?.TryEnqueue(() => turn.WasStopped = true);
            }
            finally
            {
                var remaining = buffer.ToString();
                App.MainWindowDispatcher?.TryEnqueue(() =>
                {
                    if (remaining.Length > 0) turn.AnswerText += remaining;
                    turn.IsStreaming = false;
                    IsStreaming = false;
                });
            }
        }, ct);
    }
}