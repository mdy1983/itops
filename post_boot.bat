@echo off
rem post_boot.bat — 开机/迁移后一键自检并拉起 VNC 巡检相关程序
rem 直接回车 = 自检+自动拉起（几秒钟）
rem 需要完整验证就用： post_boot.bat --probe --round --notify
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================================
echo  展厅大屏 VNC 巡检 · 开机自检
echo ============================================================
"C:\Users\YOUR_USER\.workbuddy\binaries\python\envs\default\Scripts\python.exe" tools\post_boot.py %*
echo.
echo 如果上面还有红色项目，按提示处理；详细记录见 logs\post_boot.log
pause
