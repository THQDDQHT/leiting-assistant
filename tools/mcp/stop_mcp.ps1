$ErrorActionPreference = 'Continue'
$Root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$PidFile = Join-Path $Root 'runtime\mcp_server.pid'

if (Test-Path $PidFile) {
    $pidVal = Get-Content $PidFile -ErrorAction SilentlyContinue
    if ($pidVal) {
        Stop-Process -Id ([int]$pidVal) -Force -ErrorAction SilentlyContinue
        Write-Host "已停止 leiting-assistant MCP Server (PID=$pidVal)"
    }
    Remove-Item -Force $PidFile -ErrorAction SilentlyContinue
} else {
    Write-Host "未找到运行中的 PID 记录 ($PidFile)"
}
