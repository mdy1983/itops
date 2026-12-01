# -*- coding: utf-8 -*-
"""
exh_screen.py — Linux 采集层（替代 Windows 版 vnc_monitor 里的窗口/-screenshot 部分）

背景
----
展厅 24 台屏跑的是 RealVNC Server（握手 `RFB 005.000`，即 RealVNC 5.3 一系），
只提供 RealVNC 私有认证方式（5/13/129/133/192），**不支持 VncAuth/None**，
所以通用 VNC 客户端（vncdotool / TigerVNC / noVNC）无法认证，必须让
RealVNC Viewer 参与连接。

本模块用「一个目标 = 一个 Xvfb 虚拟显示 + 一个 Wine RealVNC Viewer 窗口」：

    Xvfb :1xx (尺寸=远端分辨率, -ac)
        └── wine vncviewer.exe  <该目标的 .vnc>
                └── 抓到 1:1 全分辨率画面（import -window）

窗尺寸 = 远端分辨率，靠往 .vnc 追加 `Scaling=<W>x<H>` 实现（Viewer 会按 1:1 开窗）。

对接：函数名与 Windows 版 vnc_monitor 里被替换的那一段保持一致，
      主程序其余 2000+ 行（检测/告警/报表/排期）无需改动。

单独自测：
    python exh_screen.py probe <slug|host|all>   探测各目标真实分辨率
    python exh_screen.py shot  <slug|host> [out] 抓一张图
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

from PIL import Image

log = logging.getLogger("exh.screen")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
CONF_DIR = BASE_DIR / "vncconf"
TMP_DIR = BASE_DIR / "tmp"
RES_PATH = DATA_DIR / "resolutions.json"

# 既有资产（统一运维平台上已部署的 RealVNC Viewer + 24 份凭据）
VIEWER_EXE = os.environ.get("EXH_VIEWER_EXE", "/opt/vnc-monitor/viewer/vncviewer.exe")
WINEPREFIX = os.environ.get("EXH_WINEPREFIX", "/opt/vnc-monitor/.wine")
SRC_CONF_DIR = Path(os.environ.get("EXH_SRC_CONF", "/opt/mon-platform/vnc-conf"))

DISPLAY_MIN = int(os.environ.get("EXH_DISPLAY_MIN", "120"))
DISPLAY_MAX = int(os.environ.get("EXH_DISPLAY_MAX", "160"))

DEFAULT_SIZE = (1920, 1080)
# 探测分辨率时用的「够大」画布（right6 是 11520x1080 的横向六联屏）
PROBE_CANVAS = (11520, 2400)

SETTLE_ROUNDS = 4          # 连续 N 次抓图字节一致视为画面稳定
SETTLE_INTERVAL = 0.7

# 连接成功后的窗口标题形如：
#   · 右侧-屏幕10-机器人监控大屏-192.0.2.20 (WIN-IRDKVV1S8LQ) - RealVNC Viewer
#   · 右侧6个屏-192.0.2.225 (WINDOWS-3P8AQ23) - RealVNC Viewer
# 连接**之前**标题是「<vnc 文件路径> - RealVNC Viewer」，此时窗口里显示的是
# Viewer 自己的「Connecting to …」启动画面 —— 早期版本把这帧当成远端画面抓走了，
# 造成 rs10/ls13 明明正常却被判低内容。所以必须等标题里的括号主机名出现。
CONNECTED_TITLE_RE = re.compile(r"\([^)]{2,}\)\s*[-–]\s*RealVNC\s+Viewer", re.I)

# 追加给每个工作用 .vnc 的参数：
#   VerifyId=0        不再弹「设备身份已变更，是否继续」确认框。
#                     这几台屏的 RealVNC Server 身份变过，默认 VerifyId=2 每次都弹，
#                     弹窗点 Continue 在系统忙时会点不掉（实测 ls13 点了 70 次、90s 超时）。
#   WarnUnencrypted=0 不显示「未加密连接」的提示横幅（否则可能被截进画面里）
VERIFY_OFF = "VerifyId=0"
EXTRA_PARAMS = ["VerifyId=0", "WarnUnencrypted=0"]


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def _run(cmd, timeout: float = 30.0, check: bool = False):
    """跑命令，返回 (returncode, stdout, stderr)。"""
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
        out = p.stdout.decode("utf-8", "replace")
        err = p.stderr.decode("utf-8", "replace")
        if check and p.returncode != 0:
            raise RuntimeError("%s -> rc=%d %s" % (cmd[0], p.returncode, err.strip()[:200]))
        return p.returncode, out, err
    except subprocess.TimeoutExpired:
        return -1, "", "timeout"
    except FileNotFoundError as exc:
        return -2, "", str(exc)


def _cfg_get(key: str, default):
    try:
        cfg = json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8"))
        return (cfg.get("exh") or {}).get(key, default)
    except Exception:
        return default


def connect_timeout() -> float:
    """建立连接的最长等待秒数。

    24 个 Wine 会话cold start 时 4 核会被打满（实测 load 4.4），
    Wine 启动 + RealVNC 握手 + 身份校验弹窗能拖到 30~40 秒，45 秒不够用。
    常驻模式只在首轮建会话，之后都是复用，所以放宽到 90 秒没有副作用。
    """
    try:
        return float(_cfg_get("connect_timeout_seconds", 90))
    except Exception:
        return 90.0


def mem_guard_mb() -> float:
    """可用内存低于这个值时主动回收会话，避免把整台机器拖进 OOM。"""
    try:
        return float(_cfg_get("mem_guard_mb", 500))
    except Exception:
        return 500.0


def avail_mem_mb() -> float:
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024.0
    except Exception:
        pass
    return 999999.0


# ---- 「刚重连」标记 ------------------------------------------------------
# 刚建好连接的那一轮，抓到的帧可能是「页面还没渲染完」的半成品：
# 2026-09-23 实测（服务重启后）rs11 抓到只剩顶栏的调度平台页面
# （edge 0.0209，平时 0.0783）、ls13 同现象，于是被误判成
# 「画面相对上一轮变化 91%」并推了一条告警到平台。
# 采集层在这里记下「本轮重建过连接」的目标，主程序对这一轮只当基线、
# 不做变化/内容缺失判定（详见 build_exh_monitor.py 的对应补丁）。
_fresh_slugs = set()
_fresh_lock = threading.Lock()


def fresh_slugs() -> set:
    """本进程内刚建立（或重建）过连接的目标 slug 集合。"""
    with _fresh_lock:
        return set(_fresh_slugs)


def clear_fresh_slugs() -> None:
    """主程序读完本轮标记后调用，保证标记只对当轮生效。"""
    with _fresh_lock:
        _fresh_slugs.clear()


def _mark_fresh(slug: str) -> None:
    with _fresh_lock:
        _fresh_slugs.add(slug)


def _is_connected_title(nm: str) -> bool:
    """标题里是否已出现「(远端计算机名)」——出现即代表会话已建立、画面是真远端画面。"""
    return bool(CONNECTED_TITLE_RE.search(nm or ""))


def _popen_detached(cmd, env=None, log_path=None):
    """脱离父进程启动（巡检进程结束也不影响）。"""
    kwargs = dict(stdin=subprocess.DEVNULL, close_fds=True,
                  start_new_session=True, env=env)
    if log_path:
        fh = open(log_path, "ab")
        kwargs["stdout"] = fh
        kwargs["stderr"] = fh
    else:
        kwargs["stdout"] = subprocess.DEVNULL
        kwargs["stderr"] = subprocess.DEVNULL
    return subprocess.Popen(cmd, **kwargs)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _slug_of(target: dict) -> str:
    return str(target.get("slug") or re.sub(r"[^0-9A-Za-z_]+", "_",
                                            str(target.get("host", "x"))))


def _stamp(target: dict) -> str:
    """用于 pgrep -f 精确定位本目标的 viewer 进程（.vnc 文件名带 slug）。"""
    return "vncconf/%s.vnc" % _slug_of(target)


# ---------------------------------------------------------------------------
# 分辨率登记表
# ---------------------------------------------------------------------------
def load_resolutions() -> dict:
    try:
        return json.loads(RES_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_resolutions(d: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RES_PATH.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")


def configured_size(target: dict) -> tuple:
    """目标远端分辨率：优先登记表（实测），其次 config 提示值。"""
    reg = load_resolutions()
    key = _slug_of(target)
    if key in reg:
        w, h = reg[key]
        if int(w) > 0 and int(h) > 0:
            return int(w), int(h)
    n = max(1, int(target.get("screens", 1) or 1))
    w = int(target.get("screen_width") or DEFAULT_SIZE[0])
    h = int(target.get("screen_height") or DEFAULT_SIZE[1])
    return w * n, h


# ---------------------------------------------------------------------------
# Xvfb 显示号分配
# ---------------------------------------------------------------------------
def _display_in_use(num: int) -> bool:
    """该 X 显示号是否真的被占用。

    不能只看 /tmp/.X{n}-lock 或 /tmp/.X11-unix/X{n} 是否存在 ——
    Xvfb 被 SIGKILL 掉时不会清理这两个文件，残留的 socket 会让显示号被误判成
    「全占用」（实测踩过：40 个僵尸 socket 直接把整轮巡检打成 19 个失败）。
    改成真的去连一下那个 unix socket：连得上说明有 X 服务在监听。
    """
    path = "/tmp/.X11-unix/X%d" % num
    if Path(path).exists():
        s = None
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(1.0)
            s.connect(path)
            return True
        except OSError:
            return False          # 陈旧 socket：没人监听
        finally:
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
    # socket 不存在：看锁文件 + 有没有对应 Xvfb 进程
    if Path("/tmp/.X%d-lock" % num).exists():
        rc, out, _ = _run(["pgrep", "-f", "Xvfb :%d " % num], timeout=5)
        return rc == 0 and bool(out.strip())
    return False


def clean_stale_display_files() -> int:
    """清掉我们显示号段里的陈旧 lock / socket 文件（只动没有 Xvfb 在跑的）。"""
    removed = 0
    for num in range(DISPLAY_MIN, DISPLAY_MAX + 1):
        if _display_in_use(num):
            continue
        for p in ("/tmp/.X%d-lock" % num, "/tmp/.X11-unix/X%d" % num):
            try:
                if Path(p).exists():
                    Path(p).unlink()
                    removed += 1
            except OSError:
                pass
    return removed


def alloc_display() -> int:
    for num in range(DISPLAY_MIN, DISPLAY_MAX + 1):
        if not _display_in_use(num):
            return num
    raise RuntimeError("没有空闲的 X 显示号（%d-%d 全占用）" % (DISPLAY_MIN, DISPLAY_MAX))


# ---------------------------------------------------------------------------
# 窗口查询（xdotool）
# ---------------------------------------------------------------------------
def _env_for(display: str = None) -> dict:
    env = dict(os.environ)
    if display:
        env["DISPLAY"] = display
    return env


def list_windows(display: str = None) -> list:
    """返回 [(win, title)]，仅可见窗口。"""
    env = _env_for(display)
    rc, out, _ = _run_env(["xdotool", "search", "--onlyvisible", "--name", "."],
                          env, timeout=8)
    if rc != 0:
        return []
    res = []
    for line in out.split():
        win = line.strip()
        if not win.isdigit():
            continue
        _, nm, _ = _run_env(["xdotool", "getwindowname", win], env, timeout=5)
        res.append((win, nm.strip()))
    return res


def find_windows(title_substr: str, display: str = None) -> list:
    """按标题子串查找窗口，返回 [(win, pid, title)]（对齐 Windows 版签名）。"""
    out = []
    for win, nm in list_windows(display):
        if title_substr and title_substr in nm:
            out.append((win, 0, nm))
    return out


def _run_env(cmd, env, timeout=10.0):
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, env=env)
        return p.returncode, p.stdout.decode("utf-8", "replace"), \
            p.stderr.decode("utf-8", "replace")
    except Exception as exc:
        return -1, "", str(exc)


def window_geometry(win: str, display: str = None):
    """返回 (x, y, w, h)；失败返回 None。"""
    cmd = ["xdotool", "getwindowgeometry", "--shell", win]
    if display:
        env = dict(os.environ)
        env["DISPLAY"] = display
        rc, out, _ = _run_env(cmd, env, timeout=8)
    else:
        rc, out, _ = _run(cmd, timeout=8)
    if rc != 0:
        return None
    vals = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            vals[k.strip()] = v.strip()
    try:
        return int(vals["X"]), int(vals["Y"]), int(vals["WIDTH"]), int(vals["HEIGHT"])
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 凭据文件准备
# ---------------------------------------------------------------------------
def _src_conf(host: str):
    """找该目标的原始 .vnc 凭据。

    优先级：本程序自带目录 vnc-src/ > 平台桥接目录 /opt/mon-platform/vnc-conf。
    **必须优先用 vnc-src/**：那种是直接从本机（Windows 巡检端）正在使用的 .vnc 复制来的，
    而平台上那份副本有的已经过期 / 张冠李戴（实测 151.14、151.20 的 Identity 与本机不一致，
    表现就是连接卡在「Device identity check failed」后一直连不上）。
    """
    for d in (BASE_DIR / "vnc-src", SRC_CONF_DIR):
        if not d or not Path(d).is_dir():
            continue
        p = Path(d) / ("%s.vnc" % host)
        if p.exists():
            return p
        cands = sorted(Path(d).glob("%s*.vnc" % host))
        if cands:
            return cands[0]
    return None


def prepare_conf(target: dict, size: tuple, force: bool = False) -> Path:
    """准备该目标的工作用 .vnc（追加 1:1 缩放参数）。

    * 已存在且缩放参数正确 → **直接复用**：RealVNC Viewer 在「设备身份校验」里
      接受新身份后会把新 Identity 写回这个文件，重建会把它丢掉、导致每次都要再点一次；
    * 否则从原始凭据（vnc-src/）重建，但保留工作副本里已更正的 Identity/Password。
    """
    host = str(target.get("host", ""))
    slug = _slug_of(target)
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    dst = CONF_DIR / ("%s.vnc" % slug)
    want = "Scaling=%dx%d" % (int(size[0]), int(size[1]))

    old_ident = old_pwd = ""
    if dst.exists():
        old = dst.read_text(encoding="utf-8", errors="replace")
        old_ident = _field(old, "Identity")
        old_pwd = _field(old, "Password")
        if not force and want in old and VERIFY_OFF in old:
            return dst

    src = _src_conf(host)
    if src is None:
        raise RuntimeError("缺少 VNC 凭据：%s.vnc（vnc-src/ 与 %s 都没有）"
                           % (host, SRC_CONF_DIR))
    body = src.read_text(encoding="utf-8", errors="replace")
    # 统一换行（原文件是从 Windows 拷来的 CRLF，不规范化会导致 Viewer 认不出端口）
    body = body.replace("\r\n", "\n").replace("\r", "\n")
    lines = [ln for ln in body.split("\n")
             if not re.match(r"^\s*(Scaling|FullScreen|ViewOnly|Shared|VerifyId|"
                             r"WarnUnencrypted)\s*=", ln, re.I)]
    # 工作副本里被 Viewer 更正过的 Identity / Password 优先
    keep = {}
    for key, val in (("Identity", old_ident), ("Password", old_pwd)):
        if val:
            keep[key] = val
    if keep:
        lines = [ln for ln in lines
                 if not re.match(r"^\s*(Identity|Password)\s*=", ln, re.I)]
        lines += ["%s=%s" % (k, v) for k, v in keep.items()]
    lines.append(want)
    lines.append("Shared=1")
    lines.extend(EXTRA_PARAMS)
    dst.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dst


def _field(text: str, key: str) -> str:
    m = re.search(r"^%s=(.+)$" % key, text, re.M | re.I)
    return m.group(1).strip() if m else ""


def _wine_path(p: Path) -> str:
    return "Z:" + str(p).replace("/", "\\")


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------
class Session(object):
    """一个目标的采集会话：Xvfb + Wine RealVNC Viewer。"""

    def __init__(self, target: dict, size: tuple = None):
        self.target = target
        self.slug = _slug_of(target)
        self.host = str(target.get("host", ""))
        self.size = size or configured_size(target)
        self.display_num = None
        self.display = None
        self.win = None
        self.xvfb_pid = 0
        self.created = 0.0
        self.shots = 0
        self.last_used = time.time()
        self.connected_title = ""   # 连接成功时的窗口标题（含远端主机名）

    # ---- 生命周期 ----
    @property
    def alive(self) -> bool:
        if not self.win:
            return False
        if not _pid_alive(self.xvfb_pid):
            return False
        return window_geometry(self.win, self.display) is not None

    @property
    def connected(self) -> bool:
        """窗口还在、且已经显示远端画面（不是 Viewer 的 Connecting 启动画面）。"""
        if not self.alive or not self.connected_title:
            return False
        title = self.window_title(self.win)
        if not title:
            return False
        return _is_connected_title(title) or title == self.connected_title

    def _env(self) -> dict:
        env = dict(os.environ)
        env["DISPLAY"] = self.display or ""
        env["WINEPREFIX"] = WINEPREFIX
        env["WINEDLLOVERRIDES"] = "mscoree,mshtml="
        return env

    def start_xvfb(self):
        self.display_num = alloc_display()
        self.display = ":%d" % self.display_num
        w, h = int(self.size[0]), int(self.size[1])
        log_path = str(TMP_DIR / ("xvfb_%s.log" % self.slug))
        TMP_DIR.mkdir(parents=True, exist_ok=True)
        p = _popen_detached(
            ["Xvfb", self.display, "-screen", "0", "%dx%dx24" % (w, h),
             "-ac", "-nolisten", "tcp"],
            log_path=log_path)
        self.xvfb_pid = p.pid
        for _ in range(30):
            time.sleep(0.2)
            if Path("/tmp/.X11-unix/X%d" % self.display_num).exists():
                break
        else:
            raise RuntimeError("Xvfb %s 启动失败（%dx%d）" % (self.display, w, h))
        log.debug("[%s] Xvfb %s 就绪 %dx%d pid=%s", self.slug, self.display, w, h, self.xvfb_pid)

    def start_viewer(self):
        conf = prepare_conf(self.target, self.size)
        log_path = str(TMP_DIR / ("wine_%s.log" % self.slug))
        _popen_detached([ "wine", VIEWER_EXE, _wine_path(conf) ],
                        env=self._env(), log_path=log_path)
        log.info("[%s] 启动 RealVNC Viewer -> %s（%dx%d）",
                 self.slug, self.host, self.size[0], self.size[1])

    def kill_viewer(self):
        _run(["pkill", "-f", _stamp(self.target)], timeout=10)

    def close(self):
        try:
            self.kill_viewer()
        except Exception:
            pass
        if self.display_num:
            _run(["pkill", "-f", "Xvfb %s" % self.display], timeout=10)
        self.win = None
        self.xvfb_pid = 0
        self.display_num = None
        self.connected_title = ""

    # ---- 弹窗 ----
    def handle_popups(self) -> int:
        """处理身份校验对话框与 RealVNC 消息框，返回处理次数。"""
        handled = 0
        env = self._env()
        # 1) 「设备身份校验」预警框：点右下角的 Continue（实测 69%/92% 命中）
        rc, out, _ = _run_env(["xdotool", "search", "--onlyvisible",
                               "--name", "Identity Check"], env, timeout=8)
        if rc == 0 and out.strip():
            dlg = out.split()[0]
            geo = window_geometry(dlg, self.display) or (0, 0, 400, 200)
            self._click_rel(dlg, geo, 0.69, 0.92, env)
            log.info("[%s] 已点 Continue（设备身份校验）", self.slug)
            handled += 1
        # 2) RealVNC 通用消息框（标题就叫 RealVNC Viewer）：抓证据 + 点 OK
        rc, out, _ = _run_env(["xdotool", "search", "--onlyvisible",
                               "--name", "^RealVNC Viewer$"], env, timeout=8)
        if rc == 0 and out.strip():
            dlg = out.split()[0]
            geo = window_geometry(dlg, self.display) or (0, 0, 474, 101)
            shot = TMP_DIR / ("msgbox_%s_%s.png"
                              % (self.slug, time.strftime("%H%M%S")))
            TMP_DIR.mkdir(parents=True, exist_ok=True)
            _run_env(["import", "-window", dlg, str(shot)], env, timeout=30)
            log.warning("[%s] RealVNC 消息框（证据 %s），点 OK", self.slug, shot.name)
            # 这类框的 OK 在右下角（实测 474x101 的框里按钮中心约在 90%/78%）
            self._click_rel(dlg, geo, 0.90, 0.78, env)
            time.sleep(0.5)
            _run_env(["xdotool", "key", "Return"], env, timeout=6)
            handled += 1
        return handled

    def _click_rel(self, win, geo, rx: float, ry: float, env) -> bool:
        """按窗口比例点击（先激活窗口，保证事件落在这个框上）。"""
        cx = int(geo[0] + geo[2] * rx)
        cy = int(geo[1] + geo[3] * ry)
        _run_env(["xdotool", "windowactivate", str(win)], env, timeout=6)
        _run_env(["xdotool", "mousemove", str(cx), str(cy)], env, timeout=6)
        time.sleep(0.3)
        rc, _, _ = _run_env(["xdotool", "click", "1"], env, timeout=6)
        return rc == 0

    def _title_matches(self, nm: str) -> bool:
        """窗口是不是本会话的 Viewer。

        每个目标独占一个 Xvfb 显示，所以只要标题里带 RealVNC Viewer 就基本可确定，
        再叠加 host / window_hints / 配置名 / slug 做兜底校验。
        """
        if not nm:
            return False
        low = nm.lower()
        if "realvnc viewer" not in low and "vncviewer" not in low:
            return False
        if _is_connected_title(nm) or _slug_of(self.target) in nm:
            return True
        if self.host and self.host in nm:
            return True
        for hint in (self.target.get("window_hints") or []):
            if str(hint) and str(hint) in nm:
                return True
        name = self.target.get("name")
        if name and str(name) in nm:
            return True
        # 同显示上只有本会话的 Viewer，标题里带 Viewer 就认（连接前标题是 vnc 文件路径）
        return "realvnc viewer" in low

    def find_viewer_window(self, require_connected: bool = False):
        """找本目标当前的 Viewer 窗口。

        坑：连接过程中 RealVNC 会先开一个临时窗口，连接完成后换成真正的窗口
        （X window id 会变）。踩过一次：缓存了临时窗口 id，后续 `import -window <失效id>`
        退化成 ImageMagick 的「交互式点选窗口」而永久挂起。
        require_connected=True 时只返回「标题已出现远端主机名」的窗口，
        确保拿到的不是 Viewer 自己的 Connecting 启动画面。
        """
        env = self._env()
        rc, out, _ = _run_env(["xdotool", "search", "--onlyvisible", "--name", "."],
                              env, timeout=8)
        if rc != 0:
            return None
        best = None
        for win in out.split():
            _, nm, _ = _run_env(["xdotool", "getwindowname", win], env, timeout=5)
            nm = nm.strip()
            if not self._title_matches(nm):
                continue
            if require_connected and not _is_connected_title(nm):
                continue
            geo = window_geometry(win, self.display)
            if not geo or geo[2] < 200 or geo[3] < 150:
                continue
            area = geo[2] * geo[3]
            if best is None or area > best[1]:
                best = (win, area, nm)
        return best[0] if best else None

    def window_title(self, win=None) -> str:
        rc, out, _ = _run_env(["xdotool", "getwindowname", str(win or self.win)],
                              self._env(), timeout=5)
        return out.strip() if rc == 0 else ""

    def fit_window(self) -> bool:
        """把窗口摆到 (0,0) 并强制成远端原生尺寸，保证抓图就是 1:1。"""
        if not self.win:
            return False
        env = self._env()
        w, h = int(self.size[0]), int(self.size[1])
        _run_env(["xdotool", "windowmove", self.win, "0", "0"], env, timeout=8)
        _run_env(["xdotool", "windowsize", self.win, str(w), str(h)], env, timeout=8)
        time.sleep(0.5)
        return True

    def window_size(self):
        return window_geometry(self.win, self.display) if self.win else None

    # ---- 连接 ----
    def ensure(self, wait_seconds: float = None) -> bool:
        """确保会话可用且**已经真正显示出远端画面**；否则重建。

        就绪判据（顺序）：
          1. 窗口标题出现「(远端计算机名) - RealVNC Viewer」→ 已建立；
          2. 兜底：窗口标题相对刚出现时已发生变化，且已等待 ≥ 8s
             （个别机器的 Viewer 标题格式不同，避免死等）。
        仅凭「窗口出现」是不够的 —— 那时窗口里是 Viewer 自己的 Connecting 启动画面，
        抓下来会误判成低内容（2026-09-23 迁移时踩过）。
        """
        if self.alive and self.connected:
            return True
        wait_seconds = float(wait_seconds or connect_timeout())
        with _create_lock():
            if self.alive and self.connected:
                return True
            self.kill_viewer()
            if _pid_alive(self.xvfb_pid):
                _run(["pkill", "-f", "Xvfb %s" % self.display], timeout=8)
            self.start_xvfb()
            self.start_viewer()
            deadline = time.time() + max(15.0, wait_seconds)
            first_title = ""
            appeared = 0.0
            while time.time() < deadline:
                time.sleep(0.8)
                self.handle_popups()
                win = self.find_viewer_window()
                if not win:
                    continue
                title = self.window_title(win)
                if not appeared:
                    appeared = time.time()
                    first_title = title
                    log.debug("[%s] Viewer 窗口出现：%s", self.slug, title[:70])
                ready = _is_connected_title(title)
                if not ready and first_title and title != first_title \
                        and time.time() - appeared >= 8.0:
                    ready = True
                    log.info("[%s] 标题已变化但未出现主机名，按已连接处理：%s",
                             self.slug, title[:70])
                if not ready:
                    continue
                self.win = win
                self.created = time.time()
                self.shots = 0
                self.connected_title = title
                time.sleep(1.5)              # 等首帧铺满
                self.handle_popups()
                again = self.find_viewer_window(require_connected=True)
                if again:
                    self.win = again
                self.fit_window()
                time.sleep(0.8)
                geo = self.window_size() or (0, 0, 0, 0)
                log.info("[%s] 已连接 %s（win=%s 窗口 %dx%d @%d,%d）标题=%s",
                         self.slug, self.host, self.win, geo[2], geo[3], geo[0], geo[1],
                         self.connected_title[:56])
                # 记下「本轮是刚建的连接」：刚连上时页面可能还没渲染完，
                # 主程序对这一轮只当基线、不做变化/内容缺失判定
                _mark_fresh(self.slug)
                return True
            log.warning("[%s] %.0fs 内未建立到 %s 的连接", self.slug, wait_seconds, self.host)
            return False

    # ---- 抓图 ----
    def grab(self, out_path: Path) -> bool:
        """抓一张图。

        两个必须的防护：
          * 抓之前确认窗口还在（id 可能已失效）——否则 `import -window <坏id>`
            会退化成「点选窗口」交互而挂死；
          * 抓失败就重新解析窗口再试一次。
        """
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        for attempt in (1, 2):
            if not self.win or window_geometry(self.win, self.display) is None:
                # 优先要「已连上」的窗口，绝不能把 Viewer 的 Connecting 启动画面当远端画面
                self.win = (self.find_viewer_window(require_connected=True)
                            or self.find_viewer_window())
            if not self.win:
                log.debug("[%s] 找不到有效的 Viewer 窗口", self.slug)
                return False
            title = self.window_title(self.win)
            if self.connected_title and not (_is_connected_title(title)
                                             or title == self.connected_title):
                log.warning("[%s] 窗口还不是已连接状态（标题 %s），放弃本次抓图",
                            self.slug, title[:60])
                self.win = None
                self.connected_title = ""
                return False
            if out_path.exists():
                try:
                    out_path.unlink()
                except OSError:
                    pass
            rc, _, err = _run_env(["import", "-window", str(self.win), str(out_path)],
                                  self._env(), timeout=25)
            if rc == 0 and out_path.exists() and out_path.stat().st_size > 1024:
                return True
            log.debug("[%s] import 失败(第%d次) rc=%s %s",
                      self.slug, attempt, rc, (err or "").strip()[:120])
            self.win = None          # 下一轮重新解析
            time.sleep(0.5)
        return False

    def shot(self, out_path: Path) -> "Image | None":
        """抓一张稳定画面（连续两次内容一致即视为稳定，最多 3 次）。"""
        if not self.ensure():
            return None
        tmp = TMP_DIR / ("settle_%s.png" % self.slug)
        prev = None
        for _ in range(3):
            if not self.grab(tmp):
                time.sleep(0.8)
                continue
            try:
                data = tmp.read_bytes()
            except OSError:
                data = None
            if data is not None and prev is not None and data == prev:
                break
            prev = data
            time.sleep(SETTLE_INTERVAL)
        if not self.grab(out_path):
            return None
        self.last_used = time.time()
        try:
            img = Image.open(out_path)
            img.load()
            img = img.convert("RGB")
        except Exception as exc:
            log.warning("[%s] 截图无法打开：%s", self.slug, exc)
            return None
        self.shots += 1
        exp = int(self.size[0])
        if abs(img.width - exp) > max(8, exp * 0.02):
            log.warning("[%s] 截图宽度 %d 与登记分辨率 %d 不符（远端可能改过分辨率，"
                        "可跑 exh_screen.py probe %s 重新探测）",
                        self.slug, img.width, exp, self.slug)
        return img


# ---------------------------------------------------------------------------
# 会话池（供主程序复用，避免每轮重连）
# ---------------------------------------------------------------------------
_sessions = {}
_sessions_lock = None


def _lock():
    global _sessions_lock
    if _sessions_lock is None:
        import threading
        _sessions_lock = threading.Lock()
    return _sessions_lock


_create_lock_obj = None


def _create_lock():
    """串行化「起 Xvfb + 起 Wine Viewer」——并发启动会抢 wineserver 导致失败。"""
    global _create_lock_obj
    if _create_lock_obj is None:
        import threading
        _create_lock_obj = threading.Lock()
    return _create_lock_obj


def get_session(target: dict) -> Session:
    slug = _slug_of(target)
    with _lock():
        s = _sessions.get(slug)
        if s is None:
            s = Session(target)
            _sessions[slug] = s
        s.last_used = time.time()
        over = len(_sessions) > max_sessions()
    if over:
        _evict_lru(slug)
    return s


def display_for_window(win) -> str:
    """按 X 窗口 id 反查它所在的显示号（输入层需要）。"""
    if win is None:
        return None
    for s in _sessions.values():
        if str(s.win) == str(win):
            return s.display
    return None


def close_session(target: dict) -> int:
    slug = _slug_of(target)
    with _lock():
        s = _sessions.pop(slug, None)
    if s:
        s.close()
        return 1
    _run(["pkill", "-f", _stamp(target)], timeout=10)
    return 0


def shutdown_all() -> int:
    with _lock():
        items = list(_sessions.values())
        _sessions.clear()
    for s in items:
        s.close()
    return len(items)


# ---------------------------------------------------------------------------
# 对齐 Windows 版 vnc_monitor 的接口
# ---------------------------------------------------------------------------
def find_target_windows(target: dict) -> list:
    """返回 [(win, pid, title)]；host 优先，其次 window_hints，最后 name。"""
    s = get_session(target)
    if not s.ensure():
        return []
    return [(str(s.win), 0, s.host)]


def find_target_viewer(target: dict):
    hits = find_target_windows(target)
    if not hits:
        return None
    return hits[0][0], hits[0][2]


def minimize_target_windows(target: dict) -> int:
    return 0  # Xvfb 上没有窗口管理器，无需最小化


def tidy_target_windows(target: dict, cfg: dict = None) -> int:
    return 0


def restore_if_minimized(target: dict) -> int:
    """Linux 下窗口不会“最小化冻结画面”；窗口丢了就整体重连。"""
    s = get_session(target)
    if s.win and not s.alive:
        s.close()
        s.ensure()
        return 1
    return 0


def close_target_viewers(target: dict) -> int:
    return close_session(target)


def launch_viewer(exe: str, config_file: str) -> None:  # pragma: no cover
    pass


def ensure_viewer(target: dict, cfg: dict, wait_seconds: int = 0) -> int:
    s = get_session(target)
    if s.ensure(wait_seconds=float(wait_seconds or connect_timeout())):
        return int(s.win) if str(s.win).isdigit() else hash(s.win) % 100000
    raise RuntimeError("VNC 连接不可用：%s" % target.get("host"))


def request_screenshot(exe, win, out_path: Path, timeout: int = 90) -> bool:
    """对齐 Windows 版签名（第二参数在 Linux 下是 X 窗口 id）。"""
    s = None
    for cand in _sessions.values():
        if str(cand.win) == str(win):
            s = cand
            break
    if s is None:
        return False
    return s.grab(Path(out_path))


def expected_width_of(target: dict):
    if target.get("expected_width"):
        return int(target["expected_width"])
    total = int(target.get("screens", 1))
    sw = int(target.get("screen_width", 0))
    if total > 1 and sw > 0:
        return total * sw
    return None


def capture_once(target: dict, cfg: dict, attempts: int = 3):
    """完成一次「确保连接 -> 抓图 -> 分辨率校验」，返回整幅画面。"""
    s = get_session(target)
    name = target.get("name", target.get("host", ""))
    exp_w = expected_width_of(target)
    tmp = TMP_DIR / ("shot_%s_%d.png" % (s.slug, os.getpid()))
    last_err = "未知错误"
    for attempt in range(1, attempts + 1):
        img = s.shot(tmp)
        if img is None:
            last_err = "抓图失败"
            s.close()
            time.sleep(1.5)
            continue
        if exp_w is None or img.width >= exp_w * 0.95:
            if attempt > 1:
                log.info("[%s] 重建采集会话后已恢复正常画面 %s", name, img.size)
            return img
        last_err = "截图分辨率 %dx%d 与预期宽度 %d 不符" % (img.width, img.height, exp_w)
        s.close()
        time.sleep(1.5)
    raise RuntimeError(last_err)


def auto_confirm_identity_checks(max_wait: float = 8.0, poll: float = 1.0) -> int:
    n = 0
    for s in list(_sessions.values()):
        if s.win:
            n += s.handle_popups()
    return n


# ---------------------------------------------------------------------------
# 分辨率探测 / 自测
# ---------------------------------------------------------------------------
def probe_resolution(target: dict) -> tuple:
    """探测远端真实分辨率。

    原理（实测得来）：
      RealVNC Viewer 的 `-screenshot <pid>` 返回的是「原生分辨率的帧缓冲」，
      **与窗口被缩放成多大无关**（窗口 640x480 时它也返回 1920x1080）。
      缩放状态下帧内容是空的（全黑），但我们只要它的**尺寸**。
      pid 必须是 Wine 内部的 Windows PID，用 winedbg 取；
      因为 winedbg 只按可执行名列出进程，探测期间必须保证只有一个 vncviewer 在跑。
    """
    with _create_lock():
        purge_viewers()
        s = Session(target, size=DEFAULT_SIZE)
        try:
            conf = prepare_conf(target, DEFAULT_SIZE)
            s.start_xvfb()
            log_path = str(TMP_DIR / ("wine_probe_%s.log" % _slug_of(target)))
            TMP_DIR.mkdir(parents=True, exist_ok=True)
            _popen_detached(["wine", VIEWER_EXE, _wine_path(conf)],
                            env=s._env(), log_path=log_path)
            deadline = time.time() + 45
            win = None
            while time.time() < deadline:
                time.sleep(1.0)
                s.handle_popups()
                win = s.find_viewer_window()
                if win:
                    break
            if not win:
                raise RuntimeError("未连上 %s" % target.get("host"))
            s.win = win
            time.sleep(3)
            pid = wine_pid_of(target)
            if not pid:
                raise RuntimeError("取 Wine 内进程号失败")
            out = TMP_DIR / ("probe_%s.png" % _slug_of(target))
            if out.exists():
                out.unlink()
            _run(["wine", VIEWER_EXE, "-screenshot", str(pid), str(out)], timeout=60)
            if not out.exists() or out.stat().st_size < 64:
                raise RuntimeError("vncviewer -screenshot 未产出文件")
            with Image.open(out) as im:
                w, h = im.size
            return int(w), int(h)
        finally:
            s.close()


def wine_pid_of(target: dict):
    """从 winedbg 拿 vncviewer.exe 的 Wine 内 PID（探测时须保证只有一个实例）。"""
    rc, out, err = _run(["wine", "winedbg", "--command", "info process"], timeout=45)
    hits = []
    for line in (out or "").splitlines():
        if "vncviewer" in line.lower():
            tok = line.strip().split()[0].lstrip("=")
            try:
                hits.append(int(tok, 16))
            except ValueError:
                pass
    if len(hits) != 1:
        log.warning("winedbg 看到 %d 个 vncviewer 进程（期望 1 个）", len(hits))
        if not hits:
            return None
    return hits[0]


def purge_viewers() -> int:
    """清掉所有本模块启动的 viewer / Xvfb（探测与异常恢复用）。"""
    n = 0
    for pat in ("vncconf/", "Xvfb :1[2-5][0-9]"):
        rc, out, _ = _run(["pgrep", "-f", pat], timeout=8)
        if rc == 0 and out.strip():
            n += len(out.split())
            _run(["pkill", "-9", "-f", pat], timeout=10)
    time.sleep(0.8)
    return n


def purge_orphans() -> int:
    """清理上一次进程退出时遗留的会话。

    服务用 systemd 管，重启/崩溃时 Python 进程没了，但 Xvfb 与 Wine Viewer 是
    setsid 脱离启动的，会留下来变成孤儿 —— 既占内存，又会让后续新会话抢不到资源
    （2026-09-23 踩过：25 个残留 wine 把新会话启动拖到 35 秒以上，巡检超时）。
    所以 --loop 启动时先清一次场，连陈旧的 lock/socket 文件一起清掉。
    """
    n = purge_viewers()
    stale = clean_stale_display_files()
    log.info("启动清理：回收 %d 个残留采集进程、%d 个陈旧 X 文件", n, stale)
    return n


def install_cleanup() -> None:
    """退出时把会话一起带走，避免留下孤儿 Xvfb / Wine。"""
    import atexit
    import signal
    atexit.register(shutdown_all)

    def _bye(signum, _frame):
        try:
            n = shutdown_all()
            log.info("收到信号 %s，已清理 %d 个采集会话", signum, n)
        except Exception:
            pass
        raise SystemExit(0)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _bye)
        except Exception:
            pass


def max_sessions(cfg: dict = None) -> int:
    """常驻会话上限（控制内存）。超过就按最近最少使用淘汰。"""
    try:
        cfg = cfg or json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8"))
        return int((cfg.get("exh") or {}).get("max_sessions", 24))
    except Exception:
        return 24


def _evict_lru(keep_slug: str) -> int:
    """回收会话：超过上限、或可用内存低于保护线时，关掉最久没用过的（不含 keep_slug）。"""
    limit = max_sessions()
    floor = mem_guard_mb()
    with _lock():
        items = sorted(_sessions.values(), key=lambda s: s.last_used)
    freed = 0
    while items:
        over_limit = len(items) > limit
        low_mem = avail_mem_mb() < floor and len(items) > 1
        if not (over_limit or low_mem):
            break
        cand = None
        for s in items:
            if s.slug != keep_slug:
                cand = s
                break
        if cand is None:
            break
        log.info("[%s] 回收会话（会话数 %d/%d，可用内存 %.0fMB）：上次使用 %.0fs 前",
                 cand.slug, len(items), limit, avail_mem_mb(), time.time() - cand.last_used)
        with _lock():
            _sessions.pop(cand.slug, None)
        cand.close()
        items = [s for s in items if s is not cand]
        freed += 1
    return freed


def probe_all(targets: list, workers: int = 1) -> dict:
    """探测所有目标分辨率。

    必须串行（workers=1）：winedbg 按名字列进程，并发会让 PID 归属不确定。
    """
    reg = load_resolutions()
    out = {}
    todo = [t for t in targets if t.get("enabled", True)]
    for t in todo:
        slug = _slug_of(t)
        try:
            w, h = probe_resolution(t)
            reg[slug] = [w, h]
            save_resolutions(reg)
            log.info("探测 %-8s %-16s -> %dx%d", slug, t.get("host"), w, h)
            out[slug] = (w, h, "ok")
        except Exception as exc:
            old = reg.get(slug)
            log.warning("探测 %s 失败：%s", slug, exc)
            out[slug] = (old[0] if old else 0, old[1] if old else 0, "失败：%s" % exc)
    return out


def _main():
    import argparse
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["probe", "shot", "list"])
    ap.add_argument("which", nargs="?", default="all")
    ap.add_argument("out", nargs="?", default="")
    args = ap.parse_args()

    cfg = json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8"))
    targets = cfg.get("targets", [])

    if args.cmd == "list":
        for t in targets:
            w, h = configured_size(t)
            print("%-8s %-16s %5dx%-5d %s" % (_slug_of(t), t.get("host"), w, h,
                                              t.get("name", "")[:40]))
        return 0

    if args.which != "all":
        key = args.which.lower()
        targets = [t for t in targets
                   if _slug_of(t) == key or t.get("host") == args.which
                   or key in str(t.get("name", "")).lower()]
        if not targets:
            print("找不到目标：%s" % args.which)
            return 2

    if args.cmd == "probe":
        res = probe_all(targets)
        print("\n%-8s %-16s %s" % ("slug", "分辨率", "结果"))
        for slug, (w, h, st) in res.items():
            print("%-8s %-16s %s" % (slug, "%dx%d" % (w, h) if w else "-", st))
        return 0

    t = targets[0]
    out = args.out or str(TMP_DIR / ("shot_%s.png" % _slug_of(t)))
    s = get_session(t)
    img = s.shot(Path(out))
    if img is None:
        print("抓图失败")
        return 1
    print("已保存 %s  %dx%d" % (out, img.width, img.height))
    s.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
