$ErrorActionPreference = "Stop"

Write-Host "[1/4] Creating Python virtual environment (.venv)..." -ForegroundColor Cyan
if (-not (Test-Path ".venv")) {
    python -m venv .venv
}

Write-Host "[2/4] Installing Python dependencies..." -ForegroundColor Cyan
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

Write-Host "[3/4] Verifying Ollama installation..." -ForegroundColor Cyan
if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) {
    Write-Error "Ollama CLI not found in PATH. Install Ollama for Windows from https://ollama.com first."
}

Write-Host "[4/4] Pulling required local models (nomic-embed-text + qwen2.5:7b)..." -ForegroundColor Cyan
ollama pull nomic-embed-text
ollama pull qwen2.5:7b

Write-Host "[OK] MetroMesh backend setup complete. Run: .\.venv\Scripts\python.exe backend\main.py" -ForegroundColor Green