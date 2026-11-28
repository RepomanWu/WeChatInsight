# 注册 WeChatInsight 开机自启：登录 Windows 后自动在后台运行，无黑窗口
$ErrorActionPreference = 'Stop'

$taskName = 'WeChatInsight'
$root = Split-Path -Parent $PSScriptRoot
$vbs = Join-Path $PSScriptRoot 'run_hidden.vbs'
$py = Join-Path $root '.venv\Scripts\python.exe'

if (-not (Test-Path $vbs)) { throw "缺少启动脚本：$vbs" }
if (-not (Test-Path $py)) { throw "未找到虚拟环境：$py，请先执行 python -m venv .venv 并安装依赖" }

$action = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument ('"{0}"' -f $vbs) -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$trigger.Delay = 'PT20S'
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal -Description 'WeChatInsight 本地服务（登录后后台启动）' -Force | Out-Null

Write-Host "已注册计划任务：$taskName"

$busy = Get-NetTCPConnection -LocalPort 8760 -State Listen -ErrorAction SilentlyContinue
if ($busy) {
    Write-Host '端口 8760 已有实例在运行，跳过立即启动；下次登录会自动后台启动。'
} else {
    Start-ScheduledTask -TaskName $taskName
    Write-Host '已立即后台启动，访问 http://127.0.0.1:8760（日志：data\app.log）'
}
