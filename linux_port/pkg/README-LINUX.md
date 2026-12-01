# 展厅大屏监控（Linux 版，运行在 192.0.2.200）

移植自本机（192.0.2.170）的 Windows 版 `vnc_monitor.py`，检测/告警/报表/排期逻辑
与 Windows 版**逐字一致**，只有「怎么连 VNC、怎么截图、怎么发按键」换成了 Linux 实现。

---

## 1. 为什么不能用通用 VNC 客户端

展厅 24 台屏跑的是 **RealVNC Server**（握手 `RFB 005.000`，即 RealVNC 5.3 一系）。
实测它提供的认证方式是 `{5, 13, 129, 133, 192}` —— 全是 RealVNC 私有方案：

| 认证类型 | 结果 |
|---|---|
| `1`（None，免密） | 服务器**直接断开** |
| `2`（VncAuth，标准密码） | 服务器**直接断开** |
| `5/13/129/133/192` | RealVNC 私有，只有 RealVNC Viewer 会 |

所以 vncdotool / TigerVNC / noVNC 这类通用客户端**连不上**，必须让 RealVNC Viewer 参与连接。
`.vnc` 文件里的 `Password` 字段是 RealVNC Viewer 的私有存储格式（固定密钥 DES 解不出），
所以也别想绕过 Viewer 自己拿密码。

## 2. 采集原理

```
Xvfb :1xx  (尺寸 = 该屏远端分辨率, -ac)
   └── wine /opt/vnc-monitor/viewer/vncviewer.exe  <该目标 .vnc>
          └── import -window <X 窗口 id>  →  1:1 全分辨率 PNG
```

关键点（都是踩坑踩出来的）：

1. **`Scaling=<W>x<H>` 必须等于远端原生分辨率**，否则 Viewer 只是把画面缩放塞进窗口，
   `import` 抓到的就是缩放后的图。往 `.vnc` 追加该参数后，Viewer 会按 1:1 开窗。
2. **分辨率来自 `data/resolutions.json`**（从 Windows 版 350+ 轮历史实测值播种）。
   改了分辨率可以跑 `exh_screen.py probe all` 重新探测 —— 探测用的是
   `vncviewer -screenshot <wine pid>`：它返回的永远是**原生分辨率的帧缓冲**，
   即使缩放下帧内容是空的，**尺寸仍然是准的**，正好用来量分辨率。
   （探测必须串行：winedbg 按可执行名取 Wine 内 PID，并发会认错进程。）
3. **必须等「真的连上」再抓图**：窗口一出现时，里面显示的是 Viewer 自己的
   `Connecting to …` 启动画面（白底 + VNC logo + Stop 按钮）。早期版本把它当远端画面抓走，
   导致 rs10/ls13 明明正常却被判成「低内容」。
   就绪判据用**窗口标题**：连接后标题会变成
   `<FriendlyName> (远端计算机名) - RealVNC Viewer`（例如 `… (DESKTOP-Q23CT6V) - RealVNC Viewer`），
   能匹配到括号主机名才算就绪（兜底：标题相对刚出现时已变化且已等 ≥8s）。
4. **窗口 id 会变**：连接过程中 RealVNC 先开一个临时窗口，连接完成后换成真正的窗口。
   早期版本缓存了临时窗口 id，后续 `import -window <失效 id>` 会退化成
   ImageMagick 的「点选窗口」交互而**永久挂起**。现在每次抓图都重新解析窗口
   （标题匹配 + 几何有效 + 取面积最大者）。
5. **`wine` 启动要串行**：多个 wine 同时启动会抢 wineserver，并发起会话会失败。
   建会话加了锁，抓图不受影响。
6. **会话常驻 + 孤儿进程**：`--once` 每轮是新进程，进程一退 Xvfb/Wine 就成孤儿进程。
   所以服务跑的是 `--loop`：会话跨轮复用。另外 `--loop` 启动时会先 `purge_orphans()`
   清一次场，收到 SIGTERM 时会把所有会话带走 —— 否则 systemd 重启几次就会攒下
   一堆残留的 Xvfb/Wine，把新会话启动拖到 30 秒以上并最终超时（实测踩过）。
7. **X 显示号不能只看 lock/socket 文件是否存在**：Xvfb 被 `kill -9` 时不会清理
   `/tmp/.X{n}-lock` 与 `/tmp/.X11-unix/X{n}`，残留 socket 会让显示号被误判成
   「全占用」（实测 40 个僵尸 socket 直接把整轮打成 19 个失败）。
   现在 `_display_in_use()` 是真的去 connect 那个 unix socket。
8. **必须先用 `VerifyId=0` 关掉身份校验**：这几台屏的 RealVNC Server 身份变更过，
   默认 `VerifyId=2` 每次连接都弹「Device identity check failed」确认框，
   靠脚本点 Continue 在系统忙时点不掉（实测 ls13 点了 70 次、90 秒超时失败）。
   追加 `VerifyId=0`（never warn）后，全部 24 台冷启动一次通过。
9. **键盘必须先抢焦点**：Xvfb 上没有窗口管理器（`xdotool windowactivate` 会因缺
   `_NET_ACTIVE_WINDOW` 失败），要用 `xdotool windowfocus` 设 XSetInputFocus 并
   用 `getwindowfocus` 确认焦点真的落上去；焦点没上时 `xdotool key` 发的键**到不了远端**。
   （实测：设好焦点后 F11 能造成 40% 画面变化；鼠标滚轮/点击则靠指针位置投递，不需要焦点。）

## 3. 目录与服务

```
/opt/exh-monitor/
  config.json            配置（由 Windows 版派生，报表端口改成 8081）
  exh_screen.py          采集层：Xvfb + Wine Viewer 会话/抓图/分辨率探测
  exh_input.py           输入层：xdotool 发 F5 / 点击 / 滚轮（替代 keybd_event）
  exh_monitor.py         主程序（fork 自 Windows vnc_monitor.py，逻辑一致）
  monitor_detect.py      检测（OCR / 空白 / 崩溃 / 登录 / 变化）
  monitor_alert.py       钉钉告警
  monitor_ack.py         人工确认「无异常」
  report.py / report_server.py   网页报表（只读静态 + /confirm + /bot/*）
  dingtalk_bot.py        机器人指令实现（由平台 mon_bot 转发调用，本机不常驻）
  tools/                 运维工具：check_capture / dry_cycle / test_input_live / report_to_platform
  data/                  state.json / acks.json / resolutions.json / cycle.lock
  shots/                 截图与报表（保留 7 天，每轮自动清理）
  logs/                  日志
```

systemd：

| 单元 | 作用 |
|---|---|
| `exh-monitor.service` | 常驻巡检（`--loop`，5 分钟一轮，时间窗由程序内部按 config.schedule 判定） |
| `exh-report.service` | 报表网页服务 `http://192.0.2.200:8081/` |
| `exh-probe.timer` | 每周一 07:00 重新探测各屏分辨率 |
| ~~`exh-bot.service`~~ | **不启动**：钉钉问答由统一运维平台的 `mon_bot` 统一应答（唯一机器人架构），它通过报表服务的 `/bot/refresh` 转发过来；本机再起一个会重复应答 |

## 4. 常用操作

```bash
cd /opt/exh-monitor
V=./venv/bin/python

# 状态 / 单轮 / 日报补发 / 测试告警
$V exh_monitor.py --status
$V exh_monitor.py --once            # 手动跑一轮（注意：会另起一套会话，别和 --loop 抢）
$V exh_monitor.py --daily-report --force
$V exh_monitor.py --test-alert

# 采集专项
$V tools/check_capture.py           # 全目标实拍：分辨率、画面统计、内存占用
$V tools/check_capture.py rs10 bs3  # 只测指定目标
$V exh_screen.py list               # 列出目标与登记分辨率
$V exh_screen.py probe all          # 重新探测远端分辨率（串行，约 10 分钟）

# 干跑一轮（完整采集+检测+报表，但不发钉钉）
$V tools/dry_cycle.py

# 输入层实机验证（F5 / 点击 / 滚轮）
$V tools/test_input_live.py rs10
```

重启服务：

```bash
systemctl restart exh-monitor     # 巡检
systemctl restart exh-report      # 报表服务
systemctl status exh-monitor -l
journalctl -u exh-monitor -n 100 --no-pager
tail -f logs/vncmon.log
```

## 5. 排障

| 现象 | 处理 |
|---|---|
| `找不到有效的 Viewer 窗口` | 看 `tmp/wine_<slug>.log`；确认 `/opt/vnc-monitor/viewer/vncviewer.exe` 与 WINEPREFIX 在 |
| 截图与登记分辨率不符 | 远端改过分辨率：`exh_screen.py probe <slug>` 重测 |
| 残留 Xvfb / wine | `./venv/bin/python -c "import exh_screen;exh_screen.purge_viewers()"`；`pkill -f vncviewer.exe` |
| 内存吃紧 | `config.exh.max_sessions` 调小（超上限按最近最少使用淘汰，代价是这些目标每轮要重连，约 10s/台） |
| 会话卡死反复重连 | 看 `logs/vncmon.log` 里 `frame_state` 的「连续不变强制重连」记录 |
| 想彻底重来 | `systemctl stop exh-monitor` → `./venv/bin/python -c "import exh_screen;exh_screen.purge_viewers()"` → 起服务 |

> 手动敲 `pkill -f xxx` 时注意：`pkill -f` 会匹配**自己所在命令行**，
> 在 SSH 一行命令里写 `pkill -f vncviewer.exe` 会把自己那条 shell 一起杀掉（表现为命令无输出就结束）。
> 用正则括号规避：`pkill -9 -f 'vncviewer[.]exe'`、`pkill -9 -f 'Xvfb :1[2-5][0-9]'`。

要临时改巡检/告警窗口：直接改 `config.json` 的 `schedule`（`--loop` 每轮会重新读配置，不用重启）。

## 6. 与 Windows 端的分工（迁移后的边界）

| 功能 | 位置 |
|---|---|
| 屏幕巡检、告警、恢复、报表、确认按钮 | **161.200**（本程序） |
| 播控电脑事件日志采集（`eventlog_fetch.ps1`） | **仍在本机 162.170**（走 Windows DCOM，Linux 上无法执行），结果推送到统一平台 |
| 钉钉问答机器人 | 统一运维平台 `mon_bot`（转发到本报表服务 `/bot/*`） |
| 统一平台上报（`/api/upload`） | 本程序的 `tools/report_to_platform.py`，在每轮巡检末尾调用 |

> 迁移完成后本机的计划任务会停用（保留程序文件可随时回退）。**两套不能同时跑**，
> 否则同一异常会告警两次。
