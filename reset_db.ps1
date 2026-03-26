# ============================================================

#  AI Lead Intelligence Platform - Factory Reset Database

#  Usage: .\reset_db.ps1 (Run when you want a completely blank slate)

# ============================================================



Write-Host "  Wiping Database + Factory Reset..." -ForegroundColor Cyan

Write-Host "============================================" -ForegroundColor DarkGray



# 1. Stop any running servers (to release the file lock on SQLite)

$connections = Get-NetTCPConnection -LocalPort 8000 -ErrorAction SilentlyContinue

if ($null -ne $connections) {

    Write-Host "[1/3] Stopping running server..." -ForegroundColor Yellow

    foreach ($conn in $connections) {

        Stop-Process -Id $conn.OwningProcess -Force -ErrorAction SilentlyContinue

    }

    Start-Sleep -Seconds 2

}

else {

    Write-Host "[1/3] Server is already stopped." -ForegroundColor Green

}



# Ensure all python processes are dead locking the sqlite file

taskkill /F /IM python* /T 2>$null | Out-Null

Start-Sleep -Seconds 1



# 2. Delete the actual DB files

# ============================================================
#  AI Lead Intelligence Platform - Factory Reset Database
#  Usage: .\reset_db.ps1 (Run when you want a completely blank slate)
# ============================================================

Write-Host "  Wiping Database + Factory Reset..." -ForegroundColor Cyan
Write-Host "============================================" -ForegroundColor DarkGray

# 1. Stop any running servers (to release the file lock on SQLite)
$connections = Get-NetTCPConnection -LocalPort 8000 -ErrorAction SilentlyContinue
if ($null -ne $connections) {
    Write-Host "[1/3] Stopping running server..." -ForegroundColor Yellow
    foreach ($conn in $connections) {
        Stop-Process -Id $conn.OwningProcess -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Seconds 2
}
else {
    Write-Host "[1/3] Server is already stopped." -ForegroundColor Green
}

# Ensure all python processes are dead locking the sqlite file
taskkill /F /IM python* /T 2>$null | Out-Null
Start-Sleep -Seconds 1

# 2. Delete the actual DB files
Write-Host "[2/3] Deleting SQLite database files..." -ForegroundColor Yellow
Remove-Item -Path "ai_lead.db*" -ErrorAction SilentlyContinue -Force
Write-Host "      Done." -ForegroundColor Green

# 3. Create a clean schema via Python
Write-Host "[3/3] Rebuilding clean database schema..." -ForegroundColor Yellow
$python = "D:\pp\ai-lead-intelligence\.venv\Scripts\python.exe"
& $python -c "import app.models.base, app.core.database as db; app.models.base.Base.metadata.create_all(bind=db.engine)"
& $python alter_db.py
& $python create_scrape_results_table.py

Write-Host ""
Write-Host "✅ Factory Reset Complete!" -ForegroundColor Green
Write-Host "  Your platform is completely wiped and ready to be sold fresh." -ForegroundColor Cyan
Write-Host "  Run '.\start.ps1' to boot it back up." -ForegroundColor Gray
Write-Host "============================================" -ForegroundColor DarkGray
