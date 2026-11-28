$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$Py = Join-Path $Root '.venv\Scripts\python.exe'
$Script = Join-Path $Root 'tools\run_mcp_server.py'
$LogOut = Join-Path $Root 'runtime\mcp_server.log'
$LogErr = Join-Path $Root 'runtime\mcp_server.err.log'
$PidFile = Join-Path $Root 'runtime\mcp_server.pid'

New-Item -ItemType Directory -Force -Path (Join-Path $Root 'runtime') | Out-Null

# 若已在运行则先检查存活
if (Test-Path $PidFile) {
    $oldPid = Get-Content $PidFile -ErrorAction SilentlyContinue
    if ($oldPid -and (Get-Process -Id $oldPid -ErrorAction SilentlyContinue)) {
        Write-Host "leiting-assistant MCP Server 已在运行 (PID=$oldPid, http://127.0.0.1:8771/mcp)"
        exit 0
    }
}

$Port = if ($env:LEITING_MCP_PORT) { $env:LEITING_MCP_PORT } else { '8771' }
$proc = Start-Process -FilePath $Py `
    -ArgumentList @($Script, '--transport', 'streamable-http', '--host', '127.0.0.1', '--port', $Port) `
    -WorkingDirectory $Root `
    -WindowStyle Hidden `
    -RedirectStandardOutput $LogOut `
    -RedirectStandardError $LogErr `
    -PassThru

Set-Content -Path $PidFile -Value $proc.Id -Encoding ASCII
Start-Sleep -Seconds 2
try {
    $resp = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 3
    Write-Host "leiting-assistant MCP Server 启动成功 (PID=$($proc.Id), url=http://127.0.0.1:$Port/mcp, health=$($resp.status))"
} catch {
    Write-Warning "进程已拉起 (PID=$($proc.Id))，但健康检查暂未响应，请查看 $LogErr"
}
