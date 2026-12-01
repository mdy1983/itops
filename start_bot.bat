@echo off
rem start_bot.bat — 启动钉钉问答机器人（常驻）
rem 正常情况下由计划任务「展厅大屏巡检问答机器人」自动拉起；
rem 本脚本用于手动启动 / 调试。
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动展厅大屏巡检问答机器人...
"C:\Users\YOUR_USER\.workbuddy\binaries\python\envs\default\Scripts\python.exe" dingtalk_bot.py
pause
