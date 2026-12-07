using System;
using System.Collections.Generic;
using System.IO;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Net.Http.Json;
using System.Runtime.CompilerServices;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using MetroMesh.Models;
using Windows.Storage;

namespace MetroMesh.Services;

public sealed record SseEvent(string EventName, string DataJson);

public sealed class BackendClient
{
    private readonly HttpClient _http;
    private static readonly JsonSerializerOptions JsonOpts = new() { PropertyNameCaseInsensitive = true };

    public BackendClient(string baseUrl = "http://127.0.0.1:8000")
    {
        _http = new HttpClient
        {
            BaseAddress = new Uri(baseUrl),
            Timeout = Timeout.InfiniteTimeSpan
        };
    }

    public async Task<List<NotebookDto>> ListNotebooksAsync()
        => await _http.GetFromJsonAsync<List<NotebookDto>>("/notebooks", JsonOpts) ?? new();

    public async Task<NotebookDto> CreateNotebookAsync(string title)
    {
        var resp = await _http.PostAsJsonAsync("/notebooks", new { title });
        resp.EnsureSuccessStatusCode();
        return (await resp.Content.ReadFromJsonAsync<NotebookDto>(JsonOpts))!;
    }

    public async Task<NotebookDto> UpdateNotebookAsync(string notebookId, string? title = null, bool? isPinned = null)
    {
        var req = new HttpRequestMessage(HttpMethod.Patch, $"/notebooks/{notebookId}")
        {
            Content = JsonContent.Create(new { title, is_pinned = isPinned })
        };
        var resp = await _http.SendAsync(req);
        resp.EnsureSuccessStatusCode();
        return (await resp.Content.ReadFromJsonAsync<NotebookDto>(JsonOpts))!;
    }

    public async Task DeleteNotebookAsync(string notebookId)
    {
        var resp = await _http.DeleteAsync($"/notebooks/{notebookId}");
        resp.EnsureSuccessStatusCode();
    }

    public async Task<NotebookDto> AutoTitleNotebookAsync(string notebookId, string firstPrompt)
    {
        var resp = await _http.PostAsJsonAsync(
            $"/notebooks/{notebookId}/auto-title",
            new { first_prompt = firstPrompt });
        resp.EnsureSuccessStatusCode();
        return (await resp.Content.ReadFromJsonAsync<NotebookDto>(JsonOpts))!;
    }

    public async Task<List<SourceItemViewModel>> ListSourcesAsync(string notebookId)
        => await _http.GetFromJsonAsync<List<SourceItemViewModel>>($"/notebooks/{notebookId}/sources", JsonOpts) ?? new();

    public async Task UploadFileAsync(
        string notebookId,
        StorageFile file,
        string? docDate = null,
        CancellationToken ct = default)
    {
        using var form = new MultipartFormDataContent();
        using var stream = await file.OpenStreamForReadAsync();
        var fileContent = new StreamContent(stream);
        fileContent.Headers.ContentType = new MediaTypeHeaderValue("application/octet-stream");
        form.Add(fileContent, "file", file.Name);

        if (!string.IsNullOrWhiteSpace(docDate))
            form.Add(new StringContent(docDate), "doc_date");

        var resp = await _http.PostAsync($"/notebooks/{notebookId}/sources/upload", form, ct);
        resp.EnsureSuccessStatusCode();
    }

    public async Task IngestLinkAsync(string notebookId, string url, string? docDate = null)
    {
        var resp = await _http.PostAsJsonAsync($"/notebooks/{notebookId}/sources/link", new
        {
            url,
            doc_date = string.IsNullOrWhiteSpace(docDate) ? null : docDate
        });
        resp.EnsureSuccessStatusCode();
    }

    public async Task ToggleSourceAsync(string sourceId, bool isActive)
    {
        var req = new HttpRequestMessage(HttpMethod.Patch, $"/sources/{sourceId}/toggle")
        {
            Content = JsonContent.Create(new { is_active = isActive })
        };
        var resp = await _http.SendAsync(req);
        resp.EnsureSuccessStatusCode();
    }
    public async Task<List<ChatMessageDto>> ListMessagesAsync(string notebookId)
        => await _http.GetFromJsonAsync<List<ChatMessageDto>>($"/notebooks/{notebookId}/messages", JsonOpts) ?? new();

    public async Task DeleteSourceAsync(string sourceId)
    {
        var resp = await _http.DeleteAsync($"/sources/{sourceId}");
        resp.EnsureSuccessStatusCode();
    }

    public async Task<GraphResponseDto> GetGraphAsync(string notebookId)
        => await _http.GetFromJsonAsync<GraphResponseDto>($"/notebooks/{notebookId}/graph", JsonOpts) ?? new();

    public async Task<SystemModelsResponseDto> GetSystemModelsAsync()
        => await _http.GetFromJsonAsync<SystemModelsResponseDto>("/system/models", JsonOpts)
           ?? throw new InvalidOperationException("The backend returned an empty system-model response.");

    public async Task<StorageStatsDto> GetStorageStatsAsync()
        => await _http.GetFromJsonAsync<StorageStatsDto>("/system/storage", JsonOpts)
           ?? throw new InvalidOperationException("The backend returned an empty storage-stats response.");

    public async Task ClearAllStorageAsync()
    {
        using var response = await _http.PostAsync("/system/storage/clear", null);
        response.EnsureSuccessStatusCode();
    }

    public async Task UninstallModelAsync(string modelName)
    {
        using var response = await _http.PostAsJsonAsync(
            "/system/models/uninstall",
            new { model = modelName });
        response.EnsureSuccessStatusCode();
    }

    public async Task SelectModelAsync(string modelName)
    {
        using var response = await _http.PostAsJsonAsync("/system/models/select", new { model = modelName });
        response.EnsureSuccessStatusCode();
    }

    public async IAsyncEnumerable<(string Status, int Percent, double SpeedMbps, int EtaSeconds, bool Done)> PullModelStreamAsync(
        string modelName,
        [EnumeratorCancellation] CancellationToken ct = default)
    {
        using var streamClient = new HttpClient
        {
            BaseAddress = _http.BaseAddress,
            Timeout = Timeout.InfiniteTimeSpan
        };
        using var request = new HttpRequestMessage(HttpMethod.Post, "/system/models/pull")
        {
            Content = JsonContent.Create(new { model = modelName })
        };
        request.Headers.Accept.Add(new MediaTypeWithQualityHeaderValue("text/event-stream"));

        using var response = await streamClient.SendAsync(
            request,
            HttpCompletionOption.ResponseHeadersRead,
            ct);
        response.EnsureSuccessStatusCode();

        await using var stream = await response.Content.ReadAsStreamAsync(ct);
        using var reader = new StreamReader(stream);
        while (!reader.EndOfStream && !ct.IsCancellationRequested)
        {
            var line = await reader.ReadLineAsync(ct);
            if (string.IsNullOrWhiteSpace(line) || !line.StartsWith("data: ", StringComparison.Ordinal))
                continue;

            using var document = JsonDocument.Parse(line[6..]);
            var root = document.RootElement;
            yield return (
                root.GetProperty("status").GetString() ?? string.Empty,
                root.GetProperty("percent").GetInt32(),
                root.GetProperty("speed_mbps").GetDouble(),
                root.GetProperty("eta_seconds").GetInt32(),
                root.GetProperty("done").GetBoolean());
        }
    }

    public async IAsyncEnumerable<SseEvent> StreamChatAsync(
        string notebookId,
        string prompt,
        [EnumeratorCancellation] CancellationToken ct)
    {
        var payload = JsonSerializer.Serialize(new { prompt, top_k = 10 });
        using var req = new HttpRequestMessage(HttpMethod.Post, $"/notebooks/{notebookId}/chat/stream")
        {
            Content = new StringContent(payload, Encoding.UTF8, "application/json")
        };
        req.Headers.Accept.Add(new MediaTypeWithQualityHeaderValue("text/event-stream"));

        using var resp = await _http.SendAsync(req, HttpCompletionOption.ResponseHeadersRead, ct);
        resp.EnsureSuccessStatusCode();

        await using var stream = await resp.Content.ReadAsStreamAsync(ct);
        using var reader = new StreamReader(stream, Encoding.UTF8);

        string currentEvent = "message";
        while (!reader.EndOfStream && !ct.IsCancellationRequested)
        {
            var line = await reader.ReadLineAsync(ct);
            if (line is null) break;
            if (line.Length == 0) continue;

            if (line.StartsWith("event:", StringComparison.Ordinal))
                currentEvent = line["event:".Length..].Trim();
            else if (line.StartsWith("data:", StringComparison.Ordinal))
                yield return new SseEvent(currentEvent, line["data:".Length..].Trim());
        }
    }
}