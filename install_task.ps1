# install_task.ps1 — 注册展厅大屏巡检相关的计划任务
#
# 会注册四个任务：
#   1) 展厅大屏VNC巡检       周一~周六 09:00 开始，每 5 分钟一轮，到 20:00 结束
#                            动作：pythonw vnc_monitor.py --once
#   2) 展厅大屏VNC巡检日报    周一~周六 09:30 一次，无论正常与否都发一条日报
#                            动作：pythonw vnc_monitor.py --daily-report
#   3) 展厅大屏巡检报表服务   登录即启动并常驻（不限运行时长），提供网页报表
#                            动作：pythonw report_server.py
#   4) 展厅大屏巡检问答机器人 登录即启动并常驻，钉钉群@提问接腾讯云大模型回答
#                            动作：pythonw dingtalk_bot.py
#
# 用法（不用管理员权限；放行防火墙端口那一步需要管理员）：
#   install_task.bat
#
# 卸载：
#   uninstall_task.bat

$ErrorActionPreference = 'Stop'

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Script    = Join-Path $ScriptDir 'vnc_monitor.py'

$PythonW = 'C:\Users\YOUR_USER\.workbuddy\binaries\python\envs\default\Scripts\pythonw.exe'
if (-not (Test-Path $PythonW)) {
    $PythonW = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
}
if (-not $PythonW -or -not (Test-Path $PythonW)) {
    Write-Error "未找到 pythonw.exe，请修改本脚本中的 `$PythonW 变量。"
}
if (-not (Test-Path $Script)) {
    Write-Error "未找到主程序：$Script"
}

$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive -RunLevel Limited

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
    -MultipleInstances IgnoreNew `
    -RestartCount 2 `
    -RestartInterval (New-TimeSpan -Minutes 1)

Write-Host "主程序 : $Script"
Write-Host "解释器 : $PythonW"
Write-Host ""

# ---------------------------------------------------------------------------
# 任务 1：每 5 分钟一轮巡检
# ---------------------------------------------------------------------------
$TaskName1 = '展厅大屏VNC巡检'
# 2026-09-21 起：监控/自动恢复窗口 08:30-20:00（告警 09:30 起，由程序内 window/alert 判定）；
# 触发器全周（127），实际哪天巡由 config.schedule 按日历决定（法定节假日不巡）
$startAt = (Get-Date).Date.AddHours(8).AddMinutes(30)
$trigger1 = New-ScheduledTaskTrigger -Weekly `
    -DaysOfWeek Sunday,Monday,Tuesday,Wednesday,Thursday,Friday,Saturday -At $startAt
$trigger1.Repetition = (New-ScheduledTaskTrigger -Once -At $startAt `
    -RepetitionInterval (New-TimeSpan -Minutes 5) `
    -RepetitionDuration (New-TimeSpan -Hours 11.5)).Repetition

$action1 = New-ScheduledTaskAction -Execute $PythonW `
    -Argument "`"$Script`" --once" -WorkingDirectory $ScriptDir

$settings1 = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 45) `
    -MultipleInstances IgnoreNew `
    -RestartCount 2 `
    -RestartInterval (New-TimeSpan -Minutes 1)

Register-ScheduledTask -TaskName $TaskName1 `
    -Action $action1 -Trigger $trigger1 -Settings $settings1 -Principal $principal `
    -Description '展厅大屏 VNC 截图巡检：全周 08:30-20:00 触发，每 5 分钟一轮；实际巡检日按 config 日历（工作日+周六，法定节假日不巡）。09:30 前只监控+自动恢复，不发告警。' `
    -Force | Out-Null
Write-Host "✅ 已注册：$TaskName1（全周 08:30-20:00 触发，每 5 分钟；巡检日按 config 日历）" -ForegroundColor Green

# ---------------------------------------------------------------------------
# 任务 2：每天 09:30 巡检日报
# ---------------------------------------------------------------------------
$TaskName2 = '展厅大屏VNC巡检日报'
$reportAt = (Get-Date).Date.AddHours(9).AddMinutes(30)
$trigger2 = New-ScheduledTaskTrigger -Weekly `
    -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday,Saturday -At $reportAt

$action2 = New-ScheduledTaskAction -Execute $PythonW `
    -Argument "`"$Script`" --daily-report" -WorkingDirectory $ScriptDir

Register-ScheduledTask -TaskName $TaskName2 `
    -Action $action2 -Trigger $trigger2 -Settings $settings -Principal $principal `
    -Description '展厅大屏巡检日报：周一~周六 09:30，无论画面是否正常都发一条巡检记录到钉钉（结论+网页链接）。' `
    -Force | Out-Null
Write-Host "✅ 已注册：$TaskName2（周一~周六 09:30）" -ForegroundColor Green

# ---------------------------------------------------------------------------
# 任务 3：报表网页服务（常驻）
# ---------------------------------------------------------------------------
$TaskName3 = '展厅大屏巡检报表服务'
$reportScript = Join-Path $ScriptDir 'report_server.py'

$settingsSvc = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew
$settingsSvc.RestartCount = 3
$settingsSvc.RestartInterval = (New-TimeSpan -Minutes 1)

$trigger3 = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$trigger3b = New-ScheduledTaskTrigger -Once -At (Get-Date).Date

$action3 = New-ScheduledTaskAction -Execute $PythonW `
    -Argument "`"$reportScript`"" -WorkingDirectory $ScriptDir

Register-ScheduledTask -TaskName $TaskName3 `
    -Action $action3 -Trigger @($trigger3, $trigger3b) -Settings $settingsSvc -Principal $principal `
    -Description '展厅大屏巡检网页报表服务（常驻，钉钉消息里的详情链接指向它）。' `
    -Force | Out-Null
Write-Host "✅ 已注册：$TaskName3（登录即启动，常驻）" -ForegroundColor Green
Start-ScheduledTask -TaskName $TaskName3
Write-Host "   已尝试启动报表服务"

# ---------------------------------------------------------------------------
# 任务 4：钉钉问答机器人（常驻）
# ---------------------------------------------------------------------------
$TaskName4 = '展厅大屏巡检问答机器人'
$botScript = Join-Path $ScriptDir 'dingtalk_bot.py'

$settingsBot = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew
$settingsBot.RestartCount = 3
$settingsBot.RestartInterval = (New-TimeSpan -Minutes 1)

$trigger4 = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$trigger4b = New-ScheduledTaskTrigger -Once -At (Get-Date).Date

$action4 = New-ScheduledTaskAction -Execute $PythonW `
    -Argument "`"$botScript`"" -WorkingDirectory $ScriptDir

Register-ScheduledTask -TaskName $TaskName4 `
    -Action $action4 -Trigger @($trigger4, $trigger4b) -Settings $settingsBot -Principal $principal `
    -Description '展厅大屏巡检问答机器人（常驻）：钉钉群@提问，结合巡检数据调用腾讯云大模型回答。' `
    -Force | Out-Null
Write-Host "✅ 已注册：$TaskName4（登录即启动，常驻）" -ForegroundColor Green
Start-ScheduledTask -TaskName $TaskName4
Write-Host "   已尝试启动问答机器人"

Write-Host ""
Write-Host "查看状态： schtasks /Query /TN `"$TaskName1`" /V /FO LIST"
Write-Host "立即试跑： schtasks /Run    /TN `"$TaskName1`""
Write-Host "          schtasks /Run    /TN `"$TaskName2`""
Write-Host "报表服务： start_report_server.bat / stop_report_server.bat"
Write-Host "停用任务： schtasks /Change /TN `"$TaskName1`" /DISABLE"

# ---------------------------------------------------------------------------
# 放行报表网页端口（钉钉里的「查看详情」链接要靠它访问，需要管理员权限）
# ---------------------------------------------------------------------------
$port = 8080
try {
    $cfgPath = Join-Path $ScriptDir 'config.json'
    if (Test-Path $cfgPath) {
        $port = (Get-Content $cfgPath -Raw | ConvertFrom-Json).report.port
    }
} catch { }

$ruleName = "展厅大屏巡检报表($port)"
if (-not (Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue)) {
    try {
        New-NetFirewallRule -DisplayName $ruleName -Direction Inbound -Protocol TCP `
            -LocalPort $port -Action Allow -Profile Any -ErrorAction Stop | Out-Null
        Write-Host "✅ 已放行防火墙入站端口 TCP $port" -ForegroundColor Green
    } catch {
        Write-Host "⚠️ 放行防火墙端口失败（需要管理员权限）：$($_.Exception.Message)" -ForegroundColor Yellow
        Write-Host "   请用管理员身份重跑本脚本，或在防火墙里手动放行 TCP $port" -ForegroundColor Yellow
    }
} else {
    Write-Host "ℹ️ 防火墙规则已存在：$ruleName"
}

