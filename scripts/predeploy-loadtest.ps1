$ErrorActionPreference = "Stop"

function Write-Die($msg) {
  Write-Host $msg
  exit 1
}

$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $repoRoot

$python = (Get-Command python -ErrorAction SilentlyContinue)
if (-not $python) { Write-Die "python not found on PATH." }

# --- 1) Verify dataset exists (dev-like snapshot) ---
$processedDir = Join-Path $repoRoot "data\processed"
$required = @(
  "dealer_day_baseproduct.parquet",
  "dealer_day_category.parquet",
  "dealer_day_channel.parquet",
  "dealer_day_subbrand.parquet"
)
foreach ($f in $required) {
  $p = Join-Path $processedDir $f
  if (-not (Test-Path $p)) {
    Write-Die "Missing $p. Predeploy gate requires a dev-like snapshot in data\processed."
  }
}

# --- 2) Create/activate venv and install deps ---
$venvDir = Join-Path $repoRoot ".venv"
$createdVenv = $false
if (-not (Test-Path $venvDir)) {
  python -m venv $venvDir
  $createdVenv = $true
}

$venvPython = Join-Path $venvDir "Scripts\python.exe"
if (-not (Test-Path $venvPython)) { Write-Die "Virtualenv python not found at $venvPython" }

# Avoid reinstalling on every run (Windows can lock files if another python process is active).
# To force reinstall: set PREDEPLOY_PIP=1
if ($createdVenv -or $env:PREDEPLOY_PIP -eq "1") {
  Write-Host "Installing Python dependencies (requirements.txt)..."
  & $venvPython -m pip install --disable-pip-version-check --upgrade pip
  & $venvPython -m pip install --disable-pip-version-check -r (Join-Path $repoRoot "requirements.txt")
} else {
  Write-Host "Skipping pip install (set PREDEPLOY_PIP=1 to force)."
}

# --- 3) Start API locally in "dev-like" mode ---
# These env vars intentionally mirror what matters in deployed env:
# - DEALER_API_KEY: auth behavior
# - API_THREADPOOL_SIZE: FastAPI sync routes threadpool concurrency
# - DUCKDB_THREADS: per-query parallelism inside DuckDB
# - API_CACHE_TTL_SECONDS: response caching behavior (set to 0 to test worst-case)
if ($env:DEALER_API_KEY) { $env:DEALER_API_KEY = $env:DEALER_API_KEY.Trim() }
if (-not $env:DEALER_API_KEY) { $env:DEALER_API_KEY = "acmeacmedealerapis" }

if (-not $env:API_THREADPOOL_SIZE) { $env:API_THREADPOOL_SIZE = "256" }
if (-not $env:DUCKDB_THREADS) { $env:DUCKDB_THREADS = "4" }
if (-not $env:API_CACHE_TTL_SECONDS) { $env:API_CACHE_TTL_SECONDS = "180" }

$hostAddr = $env:PREDEPLOY_HOST
if (-not $hostAddr) { $hostAddr = "127.0.0.1" }

$port = $env:PREDEPLOY_PORT
if (-not $port) { $port = "8000" }
$baseUrl = "http://$hostAddr`:$port"

Write-Host "Starting API at $baseUrl (cache ttl=$env:API_CACHE_TTL_SECONDS, threadpool=$env:API_THREADPOOL_SIZE, duckdb_threads=$env:DUCKDB_THREADS)"

$apiArgs = @(
  "-m","uvicorn","src.api:app",
  "--host",$hostAddr,
  "--port",$port,
  "--log-level","warning"
)

$apiProc = Start-Process -FilePath $venvPython -ArgumentList $apiArgs -PassThru -WindowStyle Hidden

try {
  # Wait for /health up to 30s
  $deadline = (Get-Date).AddSeconds(30)
  do {
    Start-Sleep -Milliseconds 500
    try {
      $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 -Uri "$baseUrl/health"
      if ($r.StatusCode -eq 200) { break }
    } catch { }
  } while ((Get-Date) -lt $deadline)

  try {
    $r2 = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 -Uri "$baseUrl/health"
    if ($r2.StatusCode -ne 200) { throw "health not 200" }
  } catch {
    Write-Die "API did not become healthy within 30s. Check dataset + logs."
  }

  # --- 4) Run k6 gate ---
  $k6Script = Join-Path $repoRoot "tests\k6_predeploy_gate.js"
  if (-not (Test-Path $k6Script)) { Write-Die "Missing $k6Script" }

  $env:BASE_URL = $baseUrl
  if (-not $env:API_KEY) { $env:API_KEY = $env:DEALER_API_KEY }
  if (-not $env:VUS) { $env:VUS = "150" }
  # QA report: 150 VUs per scenario, 30s per endpoint, scenarios run one after another (no overlap).
  if (-not $env:SCENARIO_DURATION) { $env:SCENARIO_DURATION = "30s" }
  if (-not $env:DEALER_IDS) { $env:DEALER_IDS = "+91 90000 00000" }

  Write-Host "k6 (QA-equivalent): VUS=$env:VUS, SCENARIO_DURATION=$env:SCENARIO_DURATION, sequential scenarios (max 150 VUs at a time, not 8x150 overlapping)."

  $k6 = (Get-Command k6 -ErrorAction SilentlyContinue)
  if ($k6) {
    Write-Host "Running: k6 run $k6Script"
    k6 run $k6Script
    if ($LASTEXITCODE -ne 0) { Write-Die "k6 failed (exit code $LASTEXITCODE). Performance gate did not pass." }
  } else {
    $docker = (Get-Command docker -ErrorAction SilentlyContinue)
    if (-not $docker) { Write-Die "k6 not found, and docker not found. Install k6 or Docker Desktop." }
    Write-Host "k6 not found; running via Docker (grafana/k6)."
    docker run --rm `
      -e BASE_URL=$env:BASE_URL `
      -e API_KEY=$env:API_KEY `
      -e DEALER_IDS=$env:DEALER_IDS `
      -e VUS=$env:VUS `
      -e SCENARIO_DURATION=$env:SCENARIO_DURATION `
      -e START_GAP_SEC=$env:START_GAP_SEC `
      -e GRACEFUL_STOP=$env:GRACEFUL_STOP `
      -e HTTP_TIMEOUT=120s `
      -v "${repoRoot}:/work" `
      -w /work `
      grafana/k6 run /work/tests/k6_predeploy_gate.js
    if ($LASTEXITCODE -ne 0) { Write-Die "k6 (docker) failed (exit code $LASTEXITCODE). Performance gate did not pass." }
  }
}
finally {
  if ($apiProc -and -not $apiProc.HasExited) {
    Stop-Process -Id $apiProc.Id -Force | Out-Null
  }
}

