@echo off
chcp 65001 >nul
cd /d "%~dp0"
rem 手动发一次巡检日报（加 --force 可忽略「当天已发过」的限制）
echo === 立即执行一轮巡检并发送日报 ===
"C:\Users\YOUR_USER\.workbuddy\binaries\python\envs\default\Scripts\python.exe" vnc_monitor.py --daily-report --force
pause
