# Starts Ollama (if not already running), server, agent and capture in separate terminals from one venv.
# Usage:  .\scripts\run_all.ps1            (from the repo root, venv at .venv)
$root = Split-Path -Parent $PSScriptRoot
$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { throw "Create the venv first, see README (Setup)." }
if (-not (Test-Path (Join-Path $root ".env"))) { throw "Copy .env.example to .env and fill it in." }

# Ollama settings for the AI features.
$env:OLLAMA_MAX_LOADED_MODELS = "2"
$env:OLLAMA_NUM_PARALLEL = "1"
$env:OLLAMA_FLASH_ATTENTION = "1"
$env:OLLAMA_KV_CACHE_TYPE = "q8_0"

function Start-GsProcess($title, $module) {
    Start-Process powershell -WorkingDirectory $root -ArgumentList @(
        "-NoExit", "-Command", "`$host.UI.RawUI.WindowTitle='$title'; & '$py' -m $module")
}

try { Invoke-RestMethod http://127.0.0.1:11434/api/version -TimeoutSec 2 | Out-Null }
catch {
    if (Get-Command ollama -ErrorAction SilentlyContinue) {
        Start-Process ollama -ArgumentList "serve" -WindowStyle Minimized
        Start-Sleep -Seconds 3
    } else { Write-Warning "Ollama not found: AI features will show as offline (everything else works)." }
}

Start-GsProcess "GuardSense server" "server"
Start-Sleep -Seconds 3
Start-GsProcess "GuardSense agent" "agent"
Start-GsProcess "GuardSense capture" "capture"
Write-Host "Server: http://localhost:8080"
