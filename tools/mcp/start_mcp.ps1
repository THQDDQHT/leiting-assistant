$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$Py = Join-Path $Root '.venv\Scripts\python.exe'
$Script = Join-Path $Root 'tools\run_mcp_server.py'
$LogOut = Join-Path $Root 'runtime\mcp_server.log'
$LogErr = Join-Path $Root 'runtime\mcp_server.err.log'
$PidFile = Join-Path $Root 'runtime\mcp_server.pid'

$Port = if ($env:LEITING_MCP_PORT) { $env:LEITING_MCP_PORT } else { '8771' }
if ($Port -notmatch '^\d+$' -or [int]$Port -lt 1 -or [int]$Port -gt 65535) {
    throw "非法的 LEITING_MCP_PORT: $Port"
}

New-Item -ItemType Directory -Force -Path (Join-Path $Root 'runtime') | Out-Null

# 若已在运行则核对命令行后再决定复用，防止 PID 复用误判
if (Test-Path $PidFile) {
    $oldPidText = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($oldPidText -match '^\d+$') {
        $oldPid = [int]$oldPidText
        $procInfo = Get-CimInstance Win32_Process -Filter "ProcessId = $oldPid" -ErrorAction SilentlyContinue
        if ($procInfo -and $procInfo.CommandLine -match 'run_mcp_server\.py') {
            Write-Host "leiting-assistant MCP Server 已在运行 (PID=$oldPid, http://127.0.0.1:$Port/mcp)"
            exit 0
        }
    }
    Remove-Item -Force $PidFile -ErrorAction SilentlyContinue
}

$proc = Start-Process -FilePath $Py `
    -ArgumentList @($Script, '--transport', 'streamable-http', '--host', '127.0.0.1', '--port', $Port, '--log-file', $LogOut) `
    -WorkingDirectory $Root `
    -WindowStyle Hidden `
    -RedirectStandardError $LogErr `
    -PassThru

Set-Content -Path $PidFile -Value $proc.Id -Encoding ASCII
Start-Sleep -Seconds 2
try {
    $resp = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 3
    Write-Host "leiting-assistant MCP Server 启动成功 (PID=$($proc.Id), url=http://127.0.0.1:$Port/mcp, health=$($resp.status))"
} catch {
    Write-Warning "进程已拉起 (PID=$($proc.Id))，但健康检查暂未响应，请查看 $LogOut / $LogErr"
}
