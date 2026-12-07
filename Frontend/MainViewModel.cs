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
    private readonly List<SourceItemViewModel> _allSources = new();



    public ObservableCollection<SourceItemViewModel> Sources { get; } = new();
    public ObservableCollection<QATurnViewModel> Turns { get; } = new();
    public ObservableCollection<GraphNodeDto> GraphNodes { get; } = new();
    public ObservableCollection<GraphEdgeDto> GraphEdges { get; } = new();
    public ObservableCollection<NotebookDto> Notebooks { get; } = new();

    [ObservableProperty] private string _notebookId = string.Empty;
    [ObservableProperty] private string _promptInput = string.Empty;
    [ObservableProperty] private string _linkInput = string.Empty;
    [ObservableProperty] private string _docDateInput = string.Empty;
    [ObservableProperty] private bool _isStreaming;
    [ObservableProperty] private bool _isGraphViewOpen;
    [ObservableProperty] private string _connectionStatus = "CONNECTING TO LOCAL ENGINE...";
    [ObservableProperty] private string _sourceFilter = "ALL";
    [ObservableProperty] private QATurnViewModel? _activeTurn;
    [ObservableProperty] private int _activeTurnIndex;
    [ObservableProperty] private NotebookDto? _selectedNotebook;
    [ObservableProperty] private bool _isChatSidebarOpen;

    public string ActionButtonLabel => IsStreaming ? "STOP ■" : "ASK →";
    public string HeaderSubtitle => SelectedNotebook is { Title: { Length: > 0 } title }
        ? $"{title.ToUpperInvariant()} • LOCAL SQLITE-VEC"
        : ConnectionStatus;
    public bool CanGoPrev => ActiveTurnIndex > 0;
    public bool CanGoNext => ActiveTurnIndex < Turns.Count - 1;
    public bool HasNoSources => Sources.Count == 0;
    public bool HasNoTurns => Turns.Count == 0;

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
        Sources.CollectionChanged += (_, _) => OnPropertyChanged(nameof(HasNoSources));
        Turns.CollectionChanged += (_, _) => OnPropertyChanged(nameof(HasNoTurns));
    }

    partial void OnIsStreamingChanged(bool value) => OnPropertyChanged(nameof(ActionButtonLabel));
    partial void OnConnectionStatusChanged(string value) => OnPropertyChanged(nameof(HeaderSubtitle));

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
        SourceFilter = filter;
        ApplySourceFilter();
    }

    private void ApplySourceFilter()
    {
        Sources.Clear();
        IEnumerable<SourceItemViewModel> filtered = SourceFilter switch
        {
            "CONFLICT" => _allSources.Where(s => s.Badge == "CONFLICT"),
            "SUPERSEDED" => _allSources.Where(s => s.Badge == "SUPERSEDED"),
            _ => _allSources
        };
        foreach (var s in filtered) Sources.Add(s);
    }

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

            // Always start on a fresh New Chat page when opened
            await CreateNewChatAsync();
            ConnectionStatus = "TEMPORAL WORKSPACE • LOCAL SQLITE-VEC";
        }
        catch (Exception ex)
        {
            ConnectionStatus = $"BACKEND OFFLINE ({ex.Message})";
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

        SourceFilter = "ALL";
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