@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === 启动报表网页服务（常驻，端口由 config.json 的 report.port 决定）===
schtasks /Run /TN "展厅大屏巡检报表服务"
timeout /t 3 >nul
"C:\Users\YOUR_USER\.workbuddy\binaries\python\envs\default\Scripts\python.exe" -c "import sys;sys.path.insert(0,'.');import vnc_monitor as vm;cfg=vm.load_config();print('报表地址：', vm.report_base_url(cfg)+'/index.html');print('端口监听：', vm._port_open('203.0.113.1', int(cfg.get('report',{}).get('port',8080))))"
pause
