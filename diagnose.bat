@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === 展厅大屏巡检 · 环境自检 ===
echo 网页打不开时先跑这个，会告诉你卡在哪一环
echo.
"C:\Users\YOUR_USER\.workbuddy\binaries\python\envs\default\Scripts\python.exe" tools\doctor.py
pause
