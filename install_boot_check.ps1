# install_boot_check.ps1 — 注册「展厅巡检开机自检」计划任务
#
# 作用：每次开机并登录 YOUR_USER 账号后，延迟 45 秒自动跑一遍 tools\post_boot.py
#       （--probe 做真实 VNC 抓屏验证，--notify 把结论发到钉钉群），
#       从而在迁移/重启后不用人工判断「巡检是否恢复正常」。
#
# 注意：VNC 巡检必须有**桌面会话**，所以触发器用「登录时」而不是「开机时」。
#       如果重启后没人登录，这个任务以及巡检本身都不会工作。
#
# 用法（管理员或当前用户均可）：powershell -NoProfile -ExecutionPolicy Bypass -File install_boot_check.ps1

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$TaskName = '展厅巡检开机自检'

$PythonW = Join-Path $env:USERPROFILE '.workbuddy\binaries\python\envs\default\Scripts\pythonw.exe'
if (-not (Test-Path $PythonW)) {
    $cmd = Get-Command pythonw.exe -ErrorAction SilentlyContinue
    if ($cmd) { $PythonW = $cmd.Source } else { throw "找不到 pythonw.exe：$PythonW" }
}
$Script = Join-Path $Root 'tools\post_boot.py'
if (-not (Test-Path $Script)) { throw "找不到 $Script" }

$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive -RunLevel Limited

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 30) `
    -RestartCount 2 `
    -RestartInterval (New-TimeSpan -Minutes 1)

$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$trigger.Delay = 'PT45S'

$action = New-ScheduledTaskAction -Execute $PythonW `
    -Argument ('"{0}" --probe --notify' -f $Script) -WorkingDirectory $Root

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger `
    -Settings $settings -Principal $principal -Force `
    -Description '登录后自动做一遍 VNC 巡检开机自检（检查会话/任务/服务/链路，并发钉钉通知）' | Out-Null

Write-Host "✅ 已注册：$TaskName（登录后 45 秒自动执行）" -ForegroundColor Green
Write-Host "   执行：$PythonW `"$Script`" --probe --notify"
Write-Host "   立即试跑： Start-ScheduledTask -TaskName '$TaskName'"
Write-Host "   查看结果： Get-Content `"$Root\logs\post_boot.log`" -Tail 40"
