$ErrorActionPreference = 'Stop'
# 注册并立即在当前交互桌面会话（Session 1）以无黑框守护模式启动雷霆战机 MCP 服务
# 跑在 Session 1 可让 MuMu 12 nemu_ipc 显存直读跑满 60~70 FPS 彩色画面！
$TaskName = 'LeitingAssistantMcp'
$Root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$RootRegex = [Regex]::Escape($Root)
$WScript = Join-Path $env:SystemRoot 'System32\wscript.exe'
$Launcher = Join-Path $PSScriptRoot 'launch_mcp.vbs'
$LogFile = Join-Path $Root 'runtime\mcp_server.log'
$Port = if ($env:LEITING_MCP_PORT) { $env:LEITING_MCP_PORT } else { '8771' }
if ($Port -notmatch '^\d+$' -or [int]$Port -lt 1 -or [int]$Port -gt 65535) {
    throw "非法的 LEITING_MCP_PORT: $Port"
}

New-Item -ItemType Directory -Force -Path (Join-Path $Root 'runtime') | Out-Null

# 先清理旧任务与残留进程树（含 venv 子进程与孤儿 agent/main.py），避免旧进程占用端口或控制器
Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
    Where-Object {
        $_.CommandLine -and (
            $_.CommandLine -match 'run_mcp_server\.py|launch_mcp\.vbs' -or
            ($_.CommandLine -match $RootRegex -and $_.CommandLine -match 'agent[\\/]main\.py')
        )
    } |
    ForEach-Object {
        if (Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue) { Start-Process -FilePath "taskkill.exe" -ArgumentList @("/PID", "$($_.ProcessId)", "/T", "/F") -WindowStyle Hidden -Wait -ErrorAction SilentlyContinue }
    }
Start-Sleep -Milliseconds 800

$Action = New-ScheduledTaskAction -Execute $WScript `
    -Argument "//B //Nologo `"$Launcher`" --transport streamable-http --host 127.0.0.1 --port $Port --log-file `"$LogFile`"" `
    -WorkingDirectory $Root
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$Principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Principal $Principal -Settings $Settings -Force | Out-Null
Write-Host "已注册交互桌面无窗口计划任务 $TaskName（用户 $env:USERDOMAIN\$env:USERNAME，端口 $Port）"
Start-ScheduledTask -TaskName $TaskName

$ready = $false
for ($i = 0; $i -lt 16; $i++) {
    Start-Sleep -Milliseconds 500
    try {
        $resp = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 2
        if ($resp.status -eq 'ok') {
            $ready = $true
            break
        }
    } catch {
    }
}

$taskState = (Get-ScheduledTask -TaskName $TaskName).State
if ($ready) {
    Write-Host "Session 1 MCP 服务已就绪：http://127.0.0.1:$Port/mcp (health=ok, taskState=$taskState)"
} else {
    Write-Warning "计划任务已触发（taskState=$taskState），暂未收到健康检查响应，请查看 $LogFile"
}
