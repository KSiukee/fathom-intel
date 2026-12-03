# 注册/更新「Fathom 每日抓取」计划任务。
#
# 设计：**零常驻**。到点由系统拉起一次 `Fathom.exe --fetch`，抓完进程自己退出，
# 平时不占内存、不注册服务、不开机自启、不弹通知。
# 机器 8:00 没开也没关系：-StartWhenAvailable 会在下次开机后补跑一次。
#
# 用法（在 Fathom 目录下）：
#   pwsh -File tools\install_task.ps1              # 默认 08:00
#   pwsh -File tools\install_task.ps1 -At 07:30
#   pwsh -File tools\uninstall_task.ps1            # 移除
param(
  [string]$At = "08:00",
  [string]$TaskName = "Fathom 每日抓取"
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)

# 优先用打包版 exe；没有就用源码（pythonw 无黑框）
$exe = Join-Path $root "dist\Fathom.exe"
if (Test-Path $exe) {
  $action = New-ScheduledTaskAction -Execute $exe -Argument "--fetch" -WorkingDirectory (Split-Path $exe)
  Write-Host "目标：$exe --fetch"
} else {
  $pyw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
  if (-not $pyw) { $pyw = (Get-Command python.exe).Source }
  $action = New-ScheduledTaskAction -Execute $pyw `
    -Argument ('"{0}" --fetch' -f (Join-Path $root "gui.py")) -WorkingDirectory $root
  Write-Host "目标：$pyw gui.py --fetch（源码模式）"
}

$trigger = New-ScheduledTaskTrigger -Daily -At $At
$settings = New-ScheduledTaskSettingsSet `
  -StartWhenAvailable `
  -RunOnlyIfNetworkAvailable `
  -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit (New-TimeSpan -Minutes 30) `
  -MultipleInstances IgnoreNew
# 没有网络就先不跑；错过窗口会在网络可用/下次开机后补
$settings.DisallowStartIfOnBatteries = $false

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
  -Settings $settings -Description "Fathom 每日抓取：跑一轮就退出，不常驻。" -Force | Out-Null

Write-Host ""
Write-Host "已注册计划任务「$TaskName」，每天 $At 跑一轮（错过会在下次开机后补）。"
Write-Host "查：Get-ScheduledTask -TaskName '$TaskName'"
Write-Host "立刻试跑一次：Start-ScheduledTask -TaskName '$TaskName'"
Write-Host "移除：pwsh -File tools\uninstall_task.ps1"
