@echo off
chcp 65001 >nul
cd /d "%~dp0"
rem 用法: send_snapshot.bat            推送全部监控目标
rem       send_snapshot.bat 左1中      只推送名称含「左1中」的目标
echo === 立即抓取当前大屏画面并推送到钉钉 %1 ===
"C:\Users\YOUR_USER\.workbuddy\binaries\python\envs\default\Scripts\python.exe" vnc_monitor.py --send-snapshot --target "%1"
pause
