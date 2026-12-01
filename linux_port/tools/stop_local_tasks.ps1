# stop_local_tasks.ps1 — 展厅监控迁移切流：停用本机（192.0.2.170）的计划任务
#
# 背景：巡检整体搬到 192.0.2.200 后，本机这一套必须停掉，否则同一异常会告警两次。
# 本脚本只停用（Disable），不删除任务、不动程序文件，随时可以 Enable 回退。
#
# 用法（本机管理员 PowerShell）：
#   powershell -ExecutionPolicy Bypass -File stop_local_tasks.ps1            # 停用
#   powershell -ExecutionPolicy Bypass -File stop_local_tasks.ps1 -Enable    # 回退启用
#
param([switch]$Enable)

$stop = @(
  '展厅大屏VNC巡检',            # 5 分钟巡检（09:00-20:00）
  '展厅大屏VNC巡检-早班',       # 08:30-09:00 补班
  '展厅大屏VNC巡检日报',        # 日报（config 里已停用，顺手停掉任务）
  '展厅大屏巡检报表服务',       # 旧报表服务 :8080
  '展厅监控上报统一平台'        # 上报统一平台（已由服务端巡检末尾代劳）
)
# 保留不动：
#   展厅播控事件日志采集  —— 走 Windows DCOM，Linux 上跑不了，仍在本机执行
#   展厅巡检开机自检      —— 本机开机自检，不影响服务端巡检
#   展厅大屏巡检问答机器人 —— 本来就是停止状态（钉钉问答由平台 mon_bot 统一应答）

foreach ($name in $stop) {
  $t = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
  if (-not $t) { Write-Output ("  跳过（无此任务）：{0}" -f $name); continue }
  if ($Enable) {
    Enable-ScheduledTask -TaskName $name | Out-Null
    Write-Output ("  已启用：{0}  -> {1}" -f $name, (Get-ScheduledTask -TaskName $name).State)
  } else {
    if ((Get-ScheduledTask -TaskName $name).State -eq 'Running') {
      Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
      Start-Sleep -Seconds 2
    }
    Disable-ScheduledTask -TaskName $name | Out-Null
    Write-Output ("  已停用：{0}  -> {1}" -f $name, (Get-ScheduledTask -TaskName $name).State)
  }
}

Write-Output ''
Write-Output '当前展厅相关任务状态：'
Get-ScheduledTask | Where-Object { $_.TaskName -match '展厅' } |
  Select-Object TaskName, State | Format-Table -AutoSize | Out-String | Write-Output
