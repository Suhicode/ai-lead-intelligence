# ============================================================
#  AI Lead Intelligence Platform - One-Click Startup
#  Usage: .\start.ps1   (in PowerShell from project root)
# ============================================================

Write-Host ""
Write-Host "  LeadIntel AI - Starting up..." -ForegroundColor Cyan
Write-Host "============================================" -ForegroundColor DarkGray

# Step 1: Fix execution policy if needed
$policy = Get-ExecutionPolicy -Scope CurrentUser
if ($policy -eq "Restricted") {
    Write-Host "[1/5] Setting PowerShell execution policy..." -ForegroundColor Yellow
    Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser -Force
    Write-Host "      Done." -ForegroundColor Green
}
else {
    Write-Host "[1/5] Execution policy OK ($policy)" -ForegroundColor Green
}

# Step 2: Free port 8000 if occupied
Write-Host "[2/5] Checking port 8000..." -ForegroundColor Yellow
$connections = Get-NetTCPConnection -LocalPort 8000 -ErrorAction SilentlyContinue
if ($null -ne $connections) {
    Write-Host "      Port 8000 in use - killing old process..." -ForegroundColor Red
    foreach ($conn in $connections) {
        Stop-Process -Id $conn.OwningProcess -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Milliseconds 1000
    Write-Host "      Port 8000 cleared." -ForegroundColor Green
}
else {
    Write-Host "      Port 8000 is free." -ForegroundColor Green
}

# Step 3: Check venv exists
Write-Host "[3/5] Checking virtual environment..." -ForegroundColor Yellow
$python = "D:\pp\ai-lead-intelligence\.venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    Write-Host "      ERROR: .venv\Scripts\python.exe not found!" -ForegroundColor Red
    Write-Host "      Run this once to set up:" -ForegroundColor Yellow
    Write-Host "        python -m venv .venv" -ForegroundColor White
    Write-Host "        .venv\Scripts\python -m pip install -e ." -ForegroundColor White
    Read-Host "Press Enter to exit"
    exit 1
}
Write-Host "      .venv found at $python" -ForegroundColor Green

# Step 4: Start Redis via Docker (required for Celery broker & result backend)
Write-Host "[4/5] Checking Redis (Docker)..." -ForegroundColor Yellow
$dockerAvailable = $null -ne (Get-Command "docker" -ErrorAction SilentlyContinue)
if ($dockerAvailable) {
    # Check if Docker daemon is actually running
    $dockerReady = $false
    try {
        docker info 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) { $dockerReady = $true }
    }
    catch {}

    if (-not $dockerReady) {
        $dockerDesktop = "C:\Program Files\Docker\Docker\Docker Desktop.exe"
        if (Test-Path $dockerDesktop) {
            Write-Host "      Docker Desktop not running - launching it now..." -ForegroundColor Yellow
            Start-Process -FilePath $dockerDesktop
            Write-Host "      Waiting for Docker daemon (up to 120s)..." -ForegroundColor Yellow
            $waited = 0
            while ($waited -lt 120) {
                Start-Sleep -Seconds 3
                $waited += 3
                try {
                    docker info 2>$null | Out-Null
                    if ($LASTEXITCODE -eq 0) { $dockerReady = $true; break }
                }
                catch {}
            }
            if ($dockerReady) {
                Write-Host "      Docker daemon is ready." -ForegroundColor Green
            }
            else {
                Write-Host "      WARNING: Docker did not start in time." -ForegroundColor Red
                Write-Host "      FIX: Open Docker Desktop manually and wait for the green status." -ForegroundColor Yellow
                Write-Host "      Once it is green, restart this script." -ForegroundColor Cyan
            }
        }
        else {
            Write-Host "      WARNING: Docker daemon not running. Install Docker Desktop." -ForegroundColor Red
        }
    }

    if ($dockerReady) {
        $redisRunning = docker ps --filter "name=ailead_redis" --filter "status=running" --format "{{.Names}}" 2>$null
        if ($redisRunning -eq "ailead_redis") {
            Write-Host "      Redis already running (ailead_redis)." -ForegroundColor Green
        }
        else {
            $redisExists = docker ps -a --filter "name=ailead_redis" --format "{{.Names}}" 2>$null
            if ($redisExists -eq "ailead_redis") {
                Write-Host "      Starting existing Redis container..." -ForegroundColor Yellow
                docker start ailead_redis | Out-Null
            }
            else {
                Write-Host "      Launching new Redis container on port 6379..." -ForegroundColor Yellow
                docker run -d --name ailead_redis -p 6379:6379 --restart always redis:7-alpine | Out-Null
            }
            Start-Sleep -Seconds 2
            $redisCheck = docker ps --filter "name=ailead_redis" --filter "status=running" --format "{{.Names}}" 2>$null
            if ($redisCheck -eq "ailead_redis") {
                Write-Host "      Redis is up on localhost:6379." -ForegroundColor Green
            }
            else {
                Write-Host "      WARNING: Redis container failed to start. Celery tasks will not run." -ForegroundColor Red
                Write-Host "      Run manually: docker run -d --name ailead_redis -p 6379:6379 redis:7-alpine" -ForegroundColor Yellow
            }
        }
    }
}
else {
    Write-Host "      WARNING: Docker not found. Redis will not be started." -ForegroundColor Red
    Write-Host "      Install Docker Desktop: https://www.docker.com/products/docker-desktop/" -ForegroundColor Yellow
    Write-Host "      Celery tasks will be skipped until Redis is running." -ForegroundColor DarkGray
}

# Step 5: Start Celery worker + FastAPI server
Write-Host "[5/5] Starting server..." -ForegroundColor Yellow
Write-Host ""
Write-Host "  API Docs  ->  http://localhost:8000/docs" -ForegroundColor Cyan
Write-Host "  Health    ->  http://localhost:8000/health" -ForegroundColor Cyan
Write-Host "  Metrics   ->  http://localhost:8000/metrics" -ForegroundColor Cyan
Write-Host ""
Write-Host "  Open frontend\index.html in your browser for the dashboard." -ForegroundColor Cyan
Write-Host "  Press Ctrl+C to stop." -ForegroundColor DarkGray
Write-Host "============================================" -ForegroundColor DarkGray
Write-Host ""

# Start the Celery worker (in a new minimized window)
Start-Process -FilePath $python -ArgumentList '-m celery -A app.workers.celery_app worker -Q orchestrator_queue,celery --loglevel=info --pool=solo' -WindowStyle Minimized

# Start the server (blocking - shows logs in this window)
& $python -m uvicorn app.main:app --port 8000 --host 0.0.0.0 --reload --reload-exclude '*.db' --reload-exclude 'alter_db.py' --reload-exclude 'create_*.py'
