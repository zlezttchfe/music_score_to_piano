# 启动脚本：装依赖（如果没装） + 起 FastAPI 服务

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$Backend = Join-Path $ProjectRoot "src\backend"

Write-Host "正在检查依赖..." -ForegroundColor Cyan
& python -m pip install -r (Join-Path $ProjectRoot "requirements.txt") --quiet

Write-Host "启动服务于 http://127.0.0.1:8765" -ForegroundColor Green
Set-Location $Backend
& python -m uvicorn app:app --host 127.0.0.1 --port 8765
