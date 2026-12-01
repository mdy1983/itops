@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === 删除「展厅大屏VNC巡检」计划任务 ===
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall_task.ps1"
pause
