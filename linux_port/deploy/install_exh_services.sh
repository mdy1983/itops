#!/bin/bash
# 安装展厅监控的 systemd 服务（在 161.200 上执行）
set -u
BASE=/opt/exh-monitor
SRC=/tmp/exhpkg/deploy
NAME="展厅大屏"

echo "=== 1) 安装 unit 文件 ==="
cp -f $SRC/exh-report.service $SRC/exh-monitor.service \
      $SRC/exh-probe.service $SRC/exh-probe.timer \
      /etc/systemd/system/ || exit 1
# 早期版本用过 timer 触发 --once，这里清掉，避免和常驻 --loop 打架
rm -f /etc/systemd/system/exh-monitor.timer
systemctl disable exh-monitor.timer 2>/dev/null
systemctl daemon-reload
echo "已复制："; ls -1 /etc/systemd/system/exh-* | sed 's/^/  /'

echo "=== 2) 防火墙放行 8081 ==="
if systemctl is-active --quiet firewalld; then
  firewall-cmd --permanent --add-port=8081/tcp 2>&1 | tail -1
  firewall-cmd --reload 2>&1 | tail -1
  firewall-cmd --list-ports | tr ' ' '\n' | grep -E '^(8081|8080)/tcp' | sed 's/^/  已放行 /'
else
  echo "  firewalld 未运行，跳过"
fi

echo "=== 3) 启动服务 ==="
systemctl enable --now exh-report.service 2>&1 | tail -1
systemctl enable --now exh-monitor.service 2>&1 | tail -1
systemctl enable --now exh-probe.timer    2>&1 | tail -1
# 机器人不启动：钉钉问答由统一运维平台的 mon_bot 统一应答（唯一机器人架构），
# 它通过本报表服务的 /bot/refresh 转发过来；这里再起一个会重复应答。
systemctl disable --now exh-bot.service 2>/dev/null
echo "  钉钉机器人未启动（由平台 mon_bot 统一应答，转发到本机报表服务 /bot/*）"

echo "=== 4) 状态 ==="
systemctl --no-pager --plain is-active exh-report.service exh-monitor.service exh-probe.timer || true
printf '  等待首轮巡检启动...\n'
sleep 45
systemctl --no-pager --plain is-active exh-monitor.service || true
echo "--- 报表服务端口 ---"
ss -lntp 2>/dev/null | grep -E ':8081' || echo "  8081 未监听"
echo "--- 定时器下次触发 ---"
systemctl list-timers 'exh-*' --no-pager 2>/dev/null | head -5
echo "--- 首轮日志 ---"
tail -15 /opt/exh-monitor/logs/vncmon.log 2>/dev/null || tail -15 /opt/exh-monitor/logs/*.log 2>/dev/null | tail -20
