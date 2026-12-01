# uninstall_task.ps1 — 删除展厅大屏巡检相关的计划任务
$names = @('展厅大屏VNC巡检', '展厅大屏VNC巡检日报', '展厅大屏巡检报表服务', '展厅大屏巡检问答机器人')
foreach ($n in $names) {
    $task = Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue
    if ($task) {
        Unregister-ScheduledTask -TaskName $n -Confirm:$false
        Write-Host "✅ 已删除计划任务：$n" -ForegroundColor Green
    } else {
        Write-Host "未找到计划任务：$n"
    }
}
