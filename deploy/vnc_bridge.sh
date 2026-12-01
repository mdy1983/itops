#!/bin/bash
# vnc_bridge.sh <target_ip> [--async]
# 在常驻 Xvnc :90 里为指定展厅屏启动 RealVNC Viewer（Wine），自动处理弹窗。
# 由平台 /vnc/<did> 调用：先起桥接（异步），再把 noVNC 指向 203.0.113.1:5910。
#
# 2026-09-28 修复（网页 VNC 全黑）：
#   A. pkill 只杀桥 viewer（原来 pkill -f vncviewer.exe 会把巡检的 20+ 个 viewer 全杀）
#   B. 连接成功判定：老逻辑匹配 *$IP*RealVNC* 会命中「凭据路径标题」造成误判
#      （路径里本来就含 IP，实际可能还停在 Connecting/报错框）→ 现在排除 .vnc 标题，
#      只认「xxx - RealVNC Viewer」这种连接后的标题
#   C. 把 viewer 主窗口拉回可视区：Xvnc :90 只有 1920x1080，Wine 给新窗口做级联
#      偏移，启动次数一多窗口就落到 x>1920 的屏外 → noVNC 看到纯黑
set -u
IP="${1:-}"
ASYNC="${2:-}"
BASE=/opt/vnc-monitor
CONFDIR=/opt/mon-platform/vnc-conf
CONF="$CONFDIR/$IP.vnc"
DISP=:90
export DISPLAY=$DISP
export WINEPREFIX=$BASE/.wine
export WINEDLLOVERRIDES="mscoree,mshtml="
LOG=/var/log/mon-vnc-bridge.log

log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }

[ -z "$IP" ] && { echo "用法: vnc_bridge.sh <target_ip> [--async]"; exit 1; }

if [ "$ASYNC" = "--async" ]; then
  setsid nohup "$0" "$IP" >>"$LOG" 2>&1 &
  echo "桥接已在后台启动：$IP"
  exit 0
fi

if [ ! -f "$CONF" ]; then
  log "!! 无凭据文件 $CONF，无法桥接 $IP"
  exit 2
fi

# 0) 凭据兜底：确保带 VerifyId=0（免「设备身份变更」确认框）/Shared/WarnUnencrypted
#    （缺这些时 RealVNC 会卡在确认框或断开 —— 与巡检侧 vncconf 的坑相同）
if ! grep -q "^VerifyId=0" "$CONF"; then
  cp "$CONF" "$CONF.bak-$(date +%Y%m%d-%H%M%S)"
  printf "\nScaling=1920x1080\nShared=1\nVerifyId=0\nWarnUnencrypted=0\n" >> "$CONF"
  log "凭据 $CONF 缺 VerifyId=0，已补写"
fi

# 1) 确保 Xvnc 存在
if ! pgrep -f "Xvnc $DISP" >/dev/null 2>&1; then
  log "启动 Xvnc $DISP"
  setsid nohup Xvnc $DISP -rfbport 5910 -SecurityTypes None \
      -geometry 1920x1080 -depth 24 -localhost -AlwaysShared >>"$LOG" 2>&1 &
  sleep 3
fi

# 2) 关掉旧桥 viewer（只杀桥的 —— 巡检 viewer 用的是 exh-monitor/vncconf，不能动）
pkill -f "vncviewer.exe Z:.opt.mon-platfor.m" 2>/dev/null
sleep 3

# 3) 启动新 viewer：用 .vnc 里的凭据与服务器指纹
WPATH="Z:\\opt\\mon-platform\\vnc-conf\\$IP.vnc"
setsid nohup wine "$BASE/viewer/vncviewer.exe" "$WPATH" </dev/null >>"$LOG" 2>&1 &
log "启动 viewer -> $IP（凭据 $CONF）"

# 4) 弹窗处理 + 连接确认（最多 ~70 秒）
#    连接成功判据：标题形如「(远端名) - RealVNC Viewer」；凭据路径标题（*.vnc）
#    与附属窗口（File Transfer / Chat / Remote File Browser）不算
OK=0
MAINW=""
for i in $(seq 1 35); do
  sleep 2
  for w in $(xdotool search --onlyvisible --name "RealVNC" 2>/dev/null); do
    nm=$(xdotool getwindowname "$w" 2>/dev/null)
    case "$nm" in
      *".vnc"*|*"- File Transfer"*|*"Chat"*|*"Remote File Browser"*) ;;
      *" - RealVNC Viewer") OK=1; MAINW="$w"; break ;;
    esac
  done
  if [ $OK -eq 1 ]; then break; fi

  IDW=$(xdotool search --onlyvisible --name 'Identity Check' 2>/dev/null | head -1)
  if [ -n "$IDW" ]; then
    eval "$(xdotool getwindowgeometry --shell "$IDW")"
    xdotool mousemove --window "$IDW" $((WIDTH * 69 / 100)) $((HEIGHT * 92 / 100)) click 1
    log "处理 Identity Check（点 Continue）"
    continue
  fi

  MBW=$(xdotool search --onlyvisible --name '^RealVNC Viewer$' 2>/dev/null | head -1)
  if [ -n "$MBW" ]; then
    xdotool windowactivate "$MBW" 2>/dev/null
    xdotool key --window "$MBW" Tab; sleep 0.4
    xdotool key --window "$MBW" Tab; sleep 0.4
    xdotool key --window "$MBW" Return
    log "关闭 RealVNC 消息框"
    continue
  fi
done

# 5) 把 viewer 主窗口拉回可视区左上角（Wine 级联偏移可能把窗口放到屏外 → 纯黑）
sleep 1
for w in $(xdotool search --onlyvisible --name "RealVNC" 2>/dev/null); do
  nm=$(xdotool getwindowname "$w" 2>/dev/null)
  case "$nm" in
    *".vnc"*|*"- File Transfer"*|*"Chat"*|*"Remote File Browser"*) continue ;;
  esac
  eval "$(xdotool getwindowgeometry --shell "$w")"
  X=${X:-0}; Y=${Y:-0}; WIDTH=${WIDTH:-0}; HEIGHT=${HEIGHT:-0}
  if [ "$X" -gt 1900 ] || [ "$Y" -gt 1000 ] || [ "$WIDTH" -gt 1920 ] || [ "$HEIGHT" -gt 1080 ]; then
    xdotool windowmove "$w" 0 0 2>/dev/null
    log "窗口 $w 在 [$X,$Y ${WIDTH}x${HEIGHT}]，已移回 0,0"
  fi
done

# 6) 鼠标挪到角落，避免影响远端画面
xdotool mousemove 3 3 2>/dev/null

if [ $OK -eq 1 ]; then
  log "✅ $IP 桥接连接成功"
  echo "OK $IP"
else
  log "⚠️ $IP 未确认连接（窗口标题未出现「(远端名) - RealVNC Viewer」）"
  echo "FAIL $IP"
fi
