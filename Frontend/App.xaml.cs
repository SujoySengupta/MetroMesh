using System;
using System.Diagnostics;
using System.IO;
using System.Net.Http;
using System.Text;
using System.Threading.Tasks;
using Windows.ApplicationModel;
using Windows.ApplicationModel.Activation;
using Windows.Foundation;
using Windows.Foundation.Collections;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Controls.Primitives;
using Microsoft.UI.Xaml.Data;
using Microsoft.UI.Xaml.Input;
using Microsoft.UI.Xaml.Media;
using Microsoft.UI.Xaml.Navigation;

// To learn more about WinUI, the WinUI project structure,
// and more about our project templates, see: http://aka.ms/winui-project-info.

namespace MetroMesh;

/// <summary>
/// Provides application-specific behavior to supplement the default Application class.
/// </summary>
public partial class App : Application
{
    private static readonly HttpClient BackendHealthClient = new()
    {
        Timeout = TimeSpan.FromSeconds(1)
    };

    private Window? _window;
    private Process? _backendProcess;
    private readonly object _backendLogLock = new();
    private StreamWriter? _backendLogWriter;

    public static Microsoft.UI.Dispatching.DispatcherQueue? MainWindowDispatcher { get; set; }
    
    /// <summary>
    /// Initializes the singleton application object.  This is the first line of authored code
    /// executed, and as such is the logical equivalent of main() or WinMain().
    /// </summary>
    public App()
    {
        InitializeComponent();
    }

    /// <summary>
    /// Invoked when the application is launched.
    /// </summary>
    /// <param name="args">Details about the launch request and process.</param>
    protected override async void OnLaunched(Microsoft.UI.Xaml.LaunchActivatedEventArgs args)
    {
        var mainWindow = new MainWindow();
        _window = mainWindow;
        mainWindow.Closed += (_, _) =>
        {
            _window = null;
            StopBackend();
        };
        mainWindow.Activate();

        try
        {
            if (!await IsBackendReadyAsync())
            {
                if (StartBackendIfNeeded() && !await WaitForBackendAsync())
                {
                    WriteBackendLog("Backend did not become ready within 45 seconds.");
                }
            }
        }
        catch (Exception ex)
        {
            WriteBackendLog($"Backend startup failed: {ex}");
        }

        if (ReferenceEquals(_window, mainWindow))
        {
            await mainWindow.ViewModel.InitializeAsync();
        }
    }

    private bool StartBackendIfNeeded()
    {
        string baseDir = AppContext.BaseDirectory;
        string? backendDir = FindBackendDirectory(baseDir);
        if (backendDir is null)
        {
            WriteBackendLog($"Could not locate main.py starting from {baseDir}");
            return false;
        }

        string mainScript = Path.Combine(backendDir, "main.py");
        string? pythonExe = FindPythonExecutable(backendDir, baseDir);
        string pythonCommand = pythonExe ?? "python";

        var startInfo = new ProcessStartInfo
        {
            FileName = pythonCommand,
            WorkingDirectory = backendDir,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true
        };
        startInfo.ArgumentList.Add("-u");
        startInfo.ArgumentList.Add(mainScript);

        var process = new Process
        {
            StartInfo = startInfo,
            EnableRaisingEvents = true
        };
        process.OutputDataReceived += (_, e) =>
        {
            if (e.Data is not null) WriteBackendLog(e.Data);
        };
        process.ErrorDataReceived += (_, e) =>
        {
            if (e.Data is not null) WriteBackendLog(e.Data);
        };
        process.Exited += (_, _) => WriteBackendLog($"Backend process exited with code {process.ExitCode}.");

        try
        {
            WriteBackendLog($"Starting backend with '{pythonCommand}' from {backendDir}");
            if (!process.Start())
            {
                throw new InvalidOperationException("The backend process did not start.");
            }

            _backendProcess = process;
            process.BeginOutputReadLine();
            process.BeginErrorReadLine();
            return true;
        }
        catch (Exception ex)
        {
            WriteBackendLog($"Failed to start backend: {ex}");
            if (ReferenceEquals(_backendProcess, process))
            {
                StopBackend();
            }
            else
            {
                process.Dispose();
            }
            return false;
        }
    }

    private static string? FindBackendDirectory(string baseDir)
    {
        for (DirectoryInfo? directory = new(baseDir); directory is not null; directory = directory.Parent)
        {
            string backendDir = Path.Combine(directory.FullName, "backend");
            if (File.Exists(Path.Combine(backendDir, "main.py")))
            {
                return backendDir;
            }

            if (File.Exists(Path.Combine(directory.FullName, "main.py")))
            {
                return directory.FullName;
            }
        }

        return null;
    }

    private static string? FindPythonExecutable(string backendDir, string baseDir)
    {
        foreach (string startDir in new[] { backendDir, baseDir })
        {
            for (DirectoryInfo? directory = new(startDir); directory is not null; directory = directory.Parent)
            {
                foreach (string environmentName in new[] { ".venv", "venv" })
                {
                    string pythonExe = Path.Combine(directory.FullName, environmentName, "Scripts", "python.exe");
                    if (File.Exists(pythonExe))
                    {
                        return pythonExe;
                    }
                }
            }
        }

        return null;
    }

    private static async Task<bool> IsBackendReadyAsync()
    {
        try
        {
            using var response = await BackendHealthClient.GetAsync("http://127.0.0.1:8000/openapi.json");
            return response.IsSuccessStatusCode;
        }
        catch (HttpRequestException)
        {
            return false;
        }
        catch (TaskCanceledException)
        {
            return false;
        }
    }

    private async Task<bool> WaitForBackendAsync()
    {
        var stopwatch = Stopwatch.StartNew();
        while (stopwatch.Elapsed < TimeSpan.FromSeconds(45))
        {
            if (await IsBackendReadyAsync())
            {
                return true;
            }

            if (_backendProcess is { HasExited: true })
            {
                return false;
            }

            await Task.Delay(300);
        }

        return false;
    }

    private void WriteBackendLog(string message)
    {
        try
        {
            lock (_backendLogLock)
            {
                _backendLogWriter ??= new StreamWriter(
                    new FileStream(
                        Path.Combine(AppContext.BaseDirectory, "backend_startup.log"),
                        FileMode.Append,
                        FileAccess.Write,
                        FileShare.ReadWrite),
                    Encoding.UTF8)
                {
                    AutoFlush = true
                };
                _backendLogWriter.WriteLine($"[{DateTimeOffset.Now:O}] {message}");
            }
        }
        catch (IOException ex)
        {
            Debug.WriteLine($"Could not write backend_startup.log: {ex}");
        }
        catch (UnauthorizedAccessException ex)
        {
            Debug.WriteLine($"Could not write backend_startup.log: {ex}");
        }
    }

    private void StopBackend()
    {
        Process? process = _backendProcess;
        _backendProcess = null;

        if (process is not null)
        {
            try
            {
                IReadOnlyList<int> descendantProcessIds;
                try
                {
                    descendantProcessIds = BackendProcessTree.GetDescendantProcessIds(process.Id);
                }
                catch (System.ComponentModel.Win32Exception ex)
                {
                    WriteBackendLog($"Could not enumerate backend child processes: {ex}");
                    descendantProcessIds = Array.Empty<int>();
                }

                foreach (int processId in descendantProcessIds)
                {
                    try
                    {
                        using var child = Process.GetProcessById(processId);
                        if (!child.HasExited)
                        {
                            WriteBackendLog($"Stopping backend child process {child.ProcessName} (PID {processId}).");
                            child.Kill();
                            child.WaitForExit();
                        }
                    }
                    catch (ArgumentException)
                    {
                    }
                    catch (Exception ex) when (ex is InvalidOperationException or System.ComponentModel.Win32Exception)
                    {
                        WriteBackendLog($"Could not stop backend child process {processId}: {ex}");
                    }
                }

                if (!process.HasExited)
                {
                    WriteBackendLog("Stopping backend process.");
                }

                if (!process.HasExited)
                    process.Kill();
                process.WaitForExit();
            }
            catch (Exception ex) when (ex is InvalidOperationException or System.ComponentModel.Win32Exception)
            {
                WriteBackendLog($"Could not stop backend process: {ex}");
            }
            finally
            {
                process.Dispose();
            }
        }

        lock (_backendLogLock)
        {
            try
            {
                _backendLogWriter?.Dispose();
            }
            catch (IOException ex)
            {
                Debug.WriteLine($"Could not close backend_startup.log: {ex}");
            }
            finally
            {
                _backendLogWriter = null;
            }
        }
    }
}
