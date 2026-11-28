$ErrorActionPreference = 'Stop'
# 注册并立即在当前交互桌面会话（Session 1）启动雷霆战机 MCP 服务
# 跑在 Session 1 可让 MuMu 12 nemu_ipc 显存直读跑满 60~70 FPS 彩色画面！
$TaskName = 'LeitingAssistantMcp'
$Root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$Py = Join-Path $Root '.venv\Scripts\python.exe'
$Script = Join-Path $Root 'tools\run_mcp_server.py'
$Port = if ($env:LEITING_MCP_PORT) { $env:LEITING_MCP_PORT } else { '8771' }

$Action = New-ScheduledTaskAction -Execute $Py `
    -Argument "`"$Script`" --transport streamable-http --host 127.0.0.1 --port $Port" `
    -WorkingDirectory $Root
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$Principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Principal $Principal -Settings $Settings -Force | Out-Null
Write-Host "已注册交互桌面计划任务 $TaskName（用户 $env:USERDOMAIN\$env:USERNAME，端口 $Port）"
Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 3
try {
    $resp = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 4
    Write-Host "Session 1 MCP 服务已就绪：http://127.0.0.1:$Port/mcp (health=$($resp.status))"
} catch {
    Write-Warning "计划任务已触发，暂未收到健康检查响应，请查看 runtime\mcp_server.err.log"
}
