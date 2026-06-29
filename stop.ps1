# 关闭乐谱识别服务（端口 8765）
$ErrorActionPreference = "SilentlyContinue"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$conns = Get-NetTCPConnection -LocalPort 8765 -State Listen
if (-not $conns) {
    Write-Host "端口 8765 没有在监听，服务可能已经关闭。"
    exit 0
}

$pidList = $conns | Select-Object -ExpandProperty OwningProcess -Unique
foreach ($targetPid in $pidList) {
    try {
        $proc = Get-Process -Id $targetPid
        Stop-Process -Id $targetPid -Force
        Write-Host "已关闭服务进程 PID=$targetPid（$($proc.ProcessName)）"
    } catch {
        Write-Host "关闭 PID=$targetPid 失败：$($_.Exception.Message)"
    }
}