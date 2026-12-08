$ErrorActionPreference = 'Continue'
$TaskName = 'LeitingAssistantMcp'
$Root = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$RootRegex = [Regex]::Escape($Root)
$PidFile = Join-Path $Root 'runtime\mcp_server.pid'

Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue

if (Test-Path $PidFile) {
    $pidText = (Get-Content $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($pidText -match '^\d+$') {
        $pidVal = [int]$pidText
        $procInfo = Get-CimInstance Win32_Process -Filter "ProcessId = $pidVal" -ErrorAction SilentlyContinue
        if ($procInfo -and $procInfo.CommandLine -match 'run_mcp_server\.py') {
            Start-Process -FilePath "taskkill.exe" -ArgumentList @("/PID", "$pidVal", "/T", "/F") -WindowStyle Hidden -Wait -ErrorAction SilentlyContinue
            Write-Host "已停止 leiting-assistant MCP Server 进程树 (PID=$pidVal)"
        } else {
            Write-Host "PID=$pidVal 已不再属于 run_mcp_server.py，跳过误杀"
        }
    }
    Remove-Item -Force $PidFile -ErrorAction SilentlyContinue
}

# 同时清理残留的本仓库 MCP / AgentServer 孤儿进程树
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
