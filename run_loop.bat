@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === 常驻模式：按配置的间隔循环巡检（Ctrl+C 退出）===
"C:\Users\YOUR_USER\.workbuddy\binaries\python\envs\default\Scripts\python.exe" vnc_monitor.py --loop
pause
