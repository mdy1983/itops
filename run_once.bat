@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === 手动执行一轮巡检（忽略时间窗限制）===
"C:\Users\YOUR_USER\.workbuddy\binaries\python\envs\default\Scripts\python.exe" vnc_monitor.py --once --force
echo.
echo 详细日志：%~dp0logs\vnc_monitor.log
pause
