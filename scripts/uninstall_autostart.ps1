# 取消 WeChatInsight 开机自启，并结束正在运行的服务
$ErrorActionPreference = 'SilentlyContinue'

$taskName = 'WeChatInsight'
if (Get-ScheduledTask -TaskName $taskName) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    Write-Host "已删除计划任务：$taskName"
} else {
    Write-Host '计划任务不存在，无需删除。'
}

$procs = Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -and $_.CommandLine -match 'WeChatInsight' -and $_.CommandLine -match 'app\.py'
}
foreach ($p in $procs) {
    Stop-Process -Id $p.ProcessId -Force
    Write-Host "已结束进程：$($p.ProcessId)"
}
if (-not $procs) { Write-Host '没有正在运行的服务进程。' }
