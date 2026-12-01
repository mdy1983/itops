@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === 注册「展厅大屏VNC巡检」计划任务（周一~周六 09:00-20:00 每 5 分钟）===
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_task.ps1"
pause
