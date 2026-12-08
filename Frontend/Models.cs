using System;
using System.Collections.Generic;
using System.Collections.ObjectModel;
using System.Text.Json.Serialization;
using CommunityToolkit.Mvvm.ComponentModel;
using Microsoft.UI;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Media;

namespace MetroMesh.Models;

// public sealed class NotebookDto
// {
//     [JsonPropertyName("id")] public string Id { get; set; } = string.Empty;
//     [JsonPropertyName("title")] public string Title { get; set; } = string.Empty;
// }
public partial class NotebookDto : ObservableObject
{
    [JsonPropertyName("id")] public string Id { get; set; } = string.Empty;

    [ObservableProperty]
    [property: JsonPropertyName("title")]
    private string _title = "New Chat";

    [JsonPropertyName("is_pinned")]
    public int IsPinnedInt
    {
        get => IsPinned ? 1 : 0;
        set => IsPinned = value == 1;
    }

    [ObservableProperty]
    [property: JsonIgnore]
    private bool _isPinned;

    public string DisplayTitle => IsPinned ? $"📌 {Title}" : Title;
    public string PinMenuLabel => IsPinned ? "Unpin Chat" : "Pin Chat";

    partial void OnTitleChanged(string value) => OnPropertyChanged(nameof(DisplayTitle));
    partial void OnIsPinnedChanged(bool value)
    {
        OnPropertyChanged(nameof(DisplayTitle));
        OnPropertyChanged(nameof(PinMenuLabel));
    }
}

public partial class SourceItemViewModel : ObservableObject
{
    [JsonPropertyName("id")] public string Id { get; set; } = string.Empty;
    [JsonPropertyName("notebook_id")] public string NotebookId { get; set; } = string.Empty;
    [JsonPropertyName("title")] public string Title { get; set; } = string.Empty;
    [JsonPropertyName("source_type")] public string SourceType { get; set; } = "text";
    [JsonPropertyName("doc_date")] public string? DocDate { get; set; }
    [JsonPropertyName("file_size_label")] public string FileSizeLabel { get; set; } = "Unknown size";
    [JsonPropertyName("formatted_date")] public string FormattedDate { get; set; } = string.Empty;

    public string HoverTooltipText =>
        $"File: {Title}\n" +
        $"Added: {(string.IsNullOrWhiteSpace(FormattedDate) ? "Unknown" : FormattedDate)}\n" +
        $"Size: {FileSizeLabel}";

    [ObservableProperty] [property: JsonPropertyName("status")] private string _status = "QUEUED";
    [ObservableProperty] [property: JsonPropertyName("badge")] private string _badge = "QUEUED";
    [ObservableProperty] [property: JsonPropertyName("error_message")] private string? _errorMessage;
    [ObservableProperty] [property: JsonPropertyName("chunk_count")] private int _chunkCount;
    [ObservableProperty] [property: JsonPropertyName("conflict_count")] private int _conflictCount;
    [ObservableProperty] [property: JsonPropertyName("superseded_count")] private int _supersededCount;
    [ObservableProperty]
    [property: JsonPropertyName("progress")]
    private int _progress;

    [JsonIgnore]
    public System.Threading.CancellationTokenSource? UploadCts { get; set; }

    [JsonPropertyName("is_active")]
    public int IsActiveInt
    {
        get => IsActive ? 1 : 0;
        set => IsActive = value == 1;
    }

    [ObservableProperty] [property: JsonIgnore] private bool _isActive = true;

    public bool IsInProgress => Status is "QUEUED" or "PROCESSING" or "UPLOADING";
    public bool CanStopUpload => Status == "UPLOADING";
    public Microsoft.UI.Xaml.Visibility CheckboxVisibility => IsInProgress
        ? Microsoft.UI.Xaml.Visibility.Collapsed
        : Microsoft.UI.Xaml.Visibility.Visible;

    public string HeaderTag => string.IsNullOrWhiteSpace(DocDate)
        ? Badge
        : $"{Badge} • {DocDate.ToUpperInvariant()}";

    public string SummaryLine => Status switch
    {
        "UPLOADING" => "Uploading file...",
        "QUEUED" => "Queued for ingestion...",
        "PROCESSING" => "Chunking, embedding & checking conflicts...",
        "FAILED" => ErrorMessage ?? "Ingestion failed",
        _ => $"{SourceType.ToUpperInvariant()} • {ChunkCount} chunks indexed" +
             (ConflictCount > 0 ? $" • {ConflictCount} conflict(s)" : "")
    };

    public SolidColorBrush CardBackground => Badge switch
    {
        "LATEST" => new SolidColorBrush(ColorHelper.FromArgb(255, 0, 120, 212)),
        "CONFLICT" => new SolidColorBrush(ColorHelper.FromArgb(40, 216, 59, 1)),
        "REJECTED" => new SolidColorBrush(ColorHelper.FromArgb(40, 147, 51, 234)),
        _ => new SolidColorBrush(ColorHelper.FromArgb(24, 255, 255, 255))
    };

    public SolidColorBrush CardBorderBrush => Badge switch
    {
        "CONFLICT" => new SolidColorBrush(ColorHelper.FromArgb(255, 216, 59, 1)),
        "REJECTED" => new SolidColorBrush(ColorHelper.FromArgb(255, 168, 85, 247)),
        "QUEUED" or "PROCESSING" => new SolidColorBrush(ColorHelper.FromArgb(255, 56, 189, 248)),
        _ => new SolidColorBrush(ColorHelper.FromArgb(38, 255, 255, 255))
    };

    partial void OnStatusChanged(string value)
    {
        OnPropertyChanged(nameof(IsInProgress));
        OnPropertyChanged(nameof(CanStopUpload));
        OnPropertyChanged(nameof(CheckboxVisibility));
        OnPropertyChanged(nameof(SummaryLine));
    }

    partial void OnBadgeChanged(string value)
    {
        OnPropertyChanged(nameof(HeaderTag));
        OnPropertyChanged(nameof(CardBackground));
        OnPropertyChanged(nameof(CardBorderBrush));
    }

    partial void OnChunkCountChanged(int value) => OnPropertyChanged(nameof(SummaryLine));
    partial void OnConflictCountChanged(int value) => OnPropertyChanged(nameof(SummaryLine));
}

public partial class ProvenanceCardDto : ObservableObject
{
    [JsonPropertyName("type")] public string Type { get; set; } = "provenance";
    [JsonPropertyName("status")] public string Status { get; set; } = "ACTIVE";
    [JsonPropertyName("source_title")] public string? SourceTitle { get; set; }
    [JsonPropertyName("location_label")] public string? LocationLabel { get; set; }
    [JsonPropertyName("excerpt")] public string? Excerpt { get; set; }
    [JsonPropertyName("relation_type")] public string? RelationType { get; set; }
    [JsonPropertyName("topic_key")] public string? TopicKey { get; set; }
    [JsonPropertyName("reason")] public string? Reason { get; set; }
    [JsonPropertyName("claim_a")] public ClaimRefDto? ClaimA { get; set; }
    [JsonPropertyName("claim_b")] public ClaimRefDto? ClaimB { get; set; }

    [ObservableProperty]
    [property: JsonIgnore]
    private bool _isExpanded;

    public string HeaderText => Type == "conflict_edge"
        ? $"{RelationType}: {TopicKey}"
        : $"{SourceTitle} ({LocationLabel})";

    public string BodyText => Type == "conflict_edge"
        ? $"\"{ClaimA?.Text}\" ({ClaimA?.SourceTitle}) vs \"{ClaimB?.Text}\" ({ClaimB?.SourceTitle}) — {Reason}"
        : Excerpt ?? string.Empty;

    public SolidColorBrush TileBackground => Status switch
    {
        "CONFLICT" => new SolidColorBrush(ColorHelper.FromArgb(255, 216, 59, 1)),
        "SUPERSEDED" => new SolidColorBrush(ColorHelper.FromArgb(42, 255, 255, 255)),
        _ => new SolidColorBrush(ColorHelper.FromArgb(255, 0, 130, 114))
    };
}

public sealed class ClaimRefDto
{
    [JsonPropertyName("source_title")] public string SourceTitle { get; set; } = string.Empty;
    [JsonPropertyName("text")] public string Text { get; set; } = string.Empty;
}

public sealed class GraphNodeDto
{
    [JsonPropertyName("topic_key")] public string TopicKey { get; set; } = string.Empty;
    [JsonPropertyName("claim_text")] public string ClaimText { get; set; } = string.Empty;
    [JsonPropertyName("effective_date")] public string? EffectiveDate { get; set; }
    [JsonPropertyName("status")] public string Status { get; set; } = "ACTIVE";
    [JsonPropertyName("confidence")] public double Confidence { get; set; }
    [JsonPropertyName("source_title")] public string SourceTitle { get; set; } = string.Empty;

    public string MetaLine => $"[{Status}] {TopicKey} • {SourceTitle} • Conf: {Confidence:0.00}" +
                              (string.IsNullOrWhiteSpace(EffectiveDate) ? "" : $" • Date: {EffectiveDate}");

    public SolidColorBrush StatusBrush => Status switch
    {
        "CONFLICTED" => new SolidColorBrush(ColorHelper.FromArgb(255, 216, 59, 1)),
        "SUPERSEDED" => new SolidColorBrush(ColorHelper.FromArgb(255, 217, 119, 6)),
        "REJECTED" => new SolidColorBrush(ColorHelper.FromArgb(255, 168, 85, 247)),
        _ => new SolidColorBrush(ColorHelper.FromArgb(255, 0, 130, 114))
    };
}

public partial class QATurnViewModel : ObservableObject
{
    public int Index { get; init; }
    public string IndexPill
    {
        get
        {
            var clean = (ShortTitle ?? string.Empty)
                .Replace("\r", " ")
                .Replace("\n", " ")
                .Trim();
            while (clean.Contains("  ")) clean = clean.Replace("  ", " ");
            return $"{Index:D2} • {clean}";
        }
    }

    public string ShortTitle { get; init; } = "QUERY";
    public string Question { get; init; } = string.Empty;

    [ObservableProperty] private string _answerText = string.Empty;
    [ObservableProperty] private bool _isStreaming = true;
    [ObservableProperty] private bool _wasStopped;
    [ObservableProperty] private string _statusHeader = "STREAMING RESPONSE...";

    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(TelemetrySummary))]
    private double _latencySec;

    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(TelemetrySummary))]
    private int _promptTokens;

    [ObservableProperty]
    [NotifyPropertyChangedFor(nameof(TelemetrySummary))]
    private int _evalTokens;

    public string TelemetrySummary =>
        LatencySec > 0 || PromptTokens > 0 || EvalTokens > 0
            ? $"  •  {LatencySec:F2}s  •  {PromptTokens + EvalTokens} TOKENS ({PromptTokens} IN / {EvalTokens} OUT)"
            : string.Empty;

    public ObservableCollection<ProvenanceCardDto> ActiveCards { get; } = new();
    public ObservableCollection<ProvenanceCardDto> ConflictCards { get; } = new();
    public ObservableCollection<ProvenanceCardDto> SupersededCards { get; } = new();
    public ObservableCollection<ProvenanceCardDto> VisibleCards { get; } = new();

    [ObservableProperty] private string _selectedTab = "NONE";
    [ObservableProperty] private bool _isSelected;

    public Brush PillBackground => IsSelected
        ? new SolidColorBrush((Windows.UI.Color)Application.Current.Resources["SystemAccentColor"])
        : (Brush)Application.Current.Resources["SubtleFillColorSecondaryBrush"];

    public Brush PillForeground => IsSelected
        ? new SolidColorBrush(Colors.White)
        : (Brush)Application.Current.Resources["TextFillColorPrimaryBrush"];

    partial void OnIsSelectedChanged(bool value)
    {
        OnPropertyChanged(nameof(PillBackground));
        OnPropertyChanged(nameof(PillForeground));
    }

    public string ActiveTabLabel => $"Active ({ActiveCards.Count})";
    public string ConflictTabLabel => $"Conflicts ({ConflictCards.Count})";
    public string SupersededTabLabel => $"Superseded ({SupersededCards.Count})";

    public bool HasAnyCards => ActiveCards.Count + ConflictCards.Count + SupersededCards.Count > 0;
    public bool HasConflicts => ConflictCards.Count > 0;
    public bool HasSuperseded => SupersededCards.Count > 0;
    public bool IsDrawerOpen => SelectedTab != "NONE" && VisibleCards.Count > 0;

    public void SetCards(List<ProvenanceCardDto> allCards)
    {
        ActiveCards.Clear();
        ConflictCards.Clear();
        SupersededCards.Clear();

        foreach (var card in allCards)
        {
            if (card.Status == "CONFLICT")
                ConflictCards.Add(card);
            else if (card.Status == "SUPERSEDED")
                SupersededCards.Add(card);
            else
                ActiveCards.Add(card);
        }

        OnPropertyChanged(nameof(ActiveTabLabel));
        OnPropertyChanged(nameof(ConflictTabLabel));
        OnPropertyChanged(nameof(SupersededTabLabel));
        OnPropertyChanged(nameof(HasAnyCards));
        OnPropertyChanged(nameof(HasConflicts));
        OnPropertyChanged(nameof(HasSuperseded));
        RefreshVisibleCards();
    }

    public void ToggleTab(string tabName)
    {
        SelectedTab = SelectedTab == tabName ? "NONE" : tabName;
    }

    partial void OnSelectedTabChanged(string value)
    {
        RefreshVisibleCards();
        OnPropertyChanged(nameof(IsDrawerOpen));
    }

    private void RefreshVisibleCards()
    {
        VisibleCards.Clear();
        var source = SelectedTab switch
        {
            "ACTIVE" => ActiveCards,
            "CONFLICT" => ConflictCards,
            "SUPERSEDED" => SupersededCards,
            _ => null
        };
        if (source is not null)
        {
            foreach (var item in source) VisibleCards.Add(item);
        }
        OnPropertyChanged(nameof(IsDrawerOpen));
    }

    partial void OnIsStreamingChanged(bool value) => UpdateHeader();
    partial void OnWasStoppedChanged(bool value) => UpdateHeader();

    private void UpdateHeader()
    {
        if (WasStopped)
            StatusHeader = $"QUESTION {Index:D2} • STOPPED";
        else if (IsStreaming)
            StatusHeader = $"QUESTION {Index:D2} • GENERATING...";
        else
            StatusHeader = $"QUESTION {Index:D2} • GROUNDED ANSWER";
    }
}

public sealed class StreamDoneDto
{
    [JsonPropertyName("latency_sec")] public double LatencySec { get; set; }
    [JsonPropertyName("prompt_eval_count")] public int PromptEvalCount { get; set; }
    [JsonPropertyName("eval_count")] public int EvalCount { get; set; }
}

public sealed class GraphEdgeDto
{
    [JsonPropertyName("relation_type")] public string RelationType { get; set; } = string.Empty;
    [JsonPropertyName("topic_key")] public string TopicKey { get; set; } = string.Empty;
    [JsonPropertyName("reason")] public string Reason { get; set; } = string.Empty;
    [JsonPropertyName("claim_a_text")] public string ClaimAText { get; set; } = string.Empty;
    [JsonPropertyName("source_a_title")] public string SourceATitle { get; set; } = string.Empty;
    [JsonPropertyName("claim_b_text")] public string ClaimBText { get; set; } = string.Empty;
    [JsonPropertyName("source_b_title")] public string SourceBTitle { get; set; } = string.Empty;

    public string Summary =>
        $"[{RelationType}] {TopicKey}: \"{ClaimBText}\" ({SourceBTitle}) → \"{ClaimAText}\" ({SourceATitle}) — {Reason}";
}

public sealed class GraphResponseDto
{
    [JsonPropertyName("nodes")] public List<GraphNodeDto> Nodes { get; set; } = new();
    [JsonPropertyName("edges")] public List<GraphEdgeDto> Edges { get; set; } = new();
}

public partial class ModelOptionViewModel : ObservableObject
{
    [JsonPropertyName("name")] public string Name { get; set; } = string.Empty;
    [JsonPropertyName("size_gb")] public double SizeGb { get; set; }
    [JsonPropertyName("size_label")] public string SizeLabel { get; set; } = string.Empty;
    [JsonPropertyName("note")] public string Note { get; set; } = string.Empty;
    [JsonPropertyName("is_best")] public bool IsBest { get; set; }
    [JsonPropertyName("is_recommended")] public bool IsRecommended { get; set; }

    [ObservableProperty]
    [property: JsonPropertyName("is_installed")]
    private bool _isInstalled;

    public string DisplayLabel
    {
        get
        {
            if (IsInstalled)
                return IsBest ? $"★ {Name} (Installed)" : $"{Name} (Installed)";

            return IsBest
                ? $"★ {Name} ({SizeLabel} • Best)"
                : $"{Name} ({SizeLabel})";
        }
    }

    partial void OnIsInstalledChanged(bool value) => OnPropertyChanged(nameof(DisplayLabel));
}

public sealed class SystemModelsResponseDto
{
    [JsonPropertyName("hardware_summary")] public string HardwareSummary { get; set; } = string.Empty;
    [JsonPropertyName("active_model")] public string ActiveModel { get; set; } = string.Empty;
    [JsonPropertyName("embedding_model")] public string EmbeddingModel { get; set; } = "nomic-embed-text";
    [JsonPropertyName("models")] public List<ModelOptionViewModel> Models { get; set; } = new();
}

public sealed class StorageStatsDto
{
    [JsonPropertyName("db_label")] public string DbLabel { get; set; } = "0 B";
    [JsonPropertyName("uploads_label")] public string UploadsLabel { get; set; } = "0 B";
    [JsonPropertyName("total_label")] public string TotalLabel { get; set; } = "0 B";
}

public sealed class ChatMessageDto
{
    [JsonPropertyName("id")] public string Id { get; set; } = string.Empty;
    [JsonPropertyName("role")] public string Role { get; set; } = string.Empty;
    [JsonPropertyName("content")] public string Content { get; set; } = string.Empty;
    [JsonPropertyName("status")] public string Status { get; set; } = "COMPLETE";
    [JsonPropertyName("citations_json")] public string? CitationsJson { get; set; }
}