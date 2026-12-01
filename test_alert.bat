@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === 发送一条测试告警到钉钉，验证通道 ===
"C:\Users\YOUR_USER\.workbuddy\binaries\python\envs\default\Scripts\python.exe" vnc_monitor.py --test-alert
pause
