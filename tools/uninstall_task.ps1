# 移除「Fathom 每日抓取」计划任务。
# 只删这一个任务，不动其它计划任务；删完就没有任何后台驻留。
param([string]$TaskName = "Fathom 每日抓取")

$ErrorActionPreference = "Stop"
$task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if (-not $task) {
  Write-Host "没有找到计划任务「$TaskName」，可能已经删过了。"
  exit 0
}
Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
Write-Host "已移除计划任务「$TaskName」。Fathom 现在只在你自己打开时工作。"
