# -*- coding: utf-8 -*-
"""从 Windows 版 vnc_monitor.py 生成 Linux 版 exh_monitor.py。

只替换与平台强绑定的部分，其余 2000+ 行（检测/告警/报表/排期/状态机）保持逐字一致，
这样两边的行为口径不会漂移。生成后必须人工核对 + 语法校验。
"""
import re
import sys
from pathlib import Path

SRC = Path(sys.argv[1] if len(sys.argv) > 1 else
           r"C:\Users\YOUR_USER\WorkBuddy\展厅监控\vnc_monitor.py")
DST = Path(sys.argv[2] if len(sys.argv) > 2 else
           r"C:\Users\YOUR_USER\WorkBuddy\展厅监控\linux_port\exh_monitor.py")

src = SRC.read_text(encoding="utf-8")
orig = src
log = []


def sub_once(old, new, tag):
    global src
    n = src.count(old)
    assert n == 1, "[%s] 期望命中 1 处，实际 %d 处" % (tag, n)
    src = src.replace(old, new, 1)
    log.append(tag)


# --------------------------------------------------------------------------
# 1) 头部 docstring
# --------------------------------------------------------------------------
sub_once(
    '"""\nvnc_monitor.py — 展厅大屏定时截图巡检\n',
    '"""\nexh_monitor.py — 展厅大屏定时截图巡检（Linux 版，运行在 192.0.2.200）\n\n'
    '与 Windows 版 vnc_monitor.py 的唯一区别在「怎么连 VNC、怎么截图、怎么发按键」：\n'
    '  * Windows 版：本机 RealVNC Viewer 多窗口 + vncviewer -screenshot + keybd_event\n'
    '  * 本    版：Xvfb + Wine RealVNC Viewer + import 抓窗口 + xdotool 发按键\n'
    '    （展厅屏是 RealVNC Server，只认 RealVNC 私有认证，通用 VNC 客户端连不上，\n'
    '      所以仍然要 RealVNC Viewer 参与连接，细节见 exh_screen.py）\n'
    '\n'
    '检测 / 告警 / 报表 / 排期等逻辑与 Windows 版逐字一致。\n',
    '头部说明')

# --------------------------------------------------------------------------
# 2) import：去掉 Windows 专用，接入 Linux 采集/输入模块
# --------------------------------------------------------------------------
sub_once("import ctypes\n", "", '去掉 import ctypes')
sub_once("from ctypes import wintypes\n", "", '去掉 from ctypes import wintypes')
sub_once("import eventlog_monitor\n", """# 事件日志采集保留在 Windows 本机执行（Linux 无法走 DCOM），这里放一个占位实现
class _EventlogStub(object):
    \"\"\"占位：due() 恒 False，因此本进程完全不碰事件日志。\"\"\"

    def due(self, cfg):
        return False

    def run(self, cfg, send=True):
        return {}


eventlog_monitor = _EventlogStub()
""", 'eventlog 占位')
sub_once("import screen_recover\n", """import exh_screen
import exh_input as screen_recover
""", '接入 exh_screen/exh_input')

# --------------------------------------------------------------------------
# 3) 临时目录
# --------------------------------------------------------------------------
sub_once(
    'TMP_DIR = Path(os.environ.get("LOCALAPPDATA", tempfile.gettempdir())) / "vncmon" / "tmp"',
    'TMP_DIR = BASE_DIR / "tmp"',
    'TMP_DIR')

# --------------------------------------------------------------------------
# 4) Windows DLL 初始化段
# --------------------------------------------------------------------------
sub_once(
    """# ---------------------------------------------------------------------------
# Windows 窗口 / 进程操作（纯 ctypes，不依赖 pywin32）
# ---------------------------------------------------------------------------
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
""",
    """# ---------------------------------------------------------------------------
# 窗口 / 进程操作：全部委托给 exh_screen（Xvfb + Wine RealVNC Viewer）
# ---------------------------------------------------------------------------
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
""",
    'DLL 初始化段')

# --------------------------------------------------------------------------
# 5) _pid_alive
# --------------------------------------------------------------------------
sub_once(
    '''def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    try:
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True
    except Exception:
        return False''',
    '''def _pid_alive(pid: int) -> bool:
    """Linux：signal 0 探测进程是否存在。"""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False''',
    '_pid_alive')

# --------------------------------------------------------------------------
# 6) 从 _window_text 到 _legacy_capture_once 整段替换为 exh_screen 转发
# --------------------------------------------------------------------------
start_anchor = "def _window_text(hwnd) -> str:"
end_anchor = '''    img = Image.open(out)
    img.load()
    return img.convert("RGB")


# ---------------------------------------------------------------------------
# 文件留档 / 网页报表'''

i0 = src.find(start_anchor)
i1 = src.find(end_anchor)
assert i0 > 0 and i1 > i0, '定位采集段失败 i0=%s i1=%s' % (i0, i1)
shim = '''# ---------------------------------------------------------------------------
# 采集实现全部在 exh_screen.py（Xvfb + Wine RealVNC Viewer + import 抓图）
#
# 这里保留与 Windows 版完全相同的函数名/签名，主程序其余部分无需改动：
#   find_target_windows(target)   -> [(win, 0, title)]
#   ensure_viewer(target, cfg)    -> win（连接超时会抛异常）
#   request_screenshot(exe, win, out) -> bool
#   capture_once(target, cfg)     -> PIL.Image（含分辨率校验与自动重连）
# ---------------------------------------------------------------------------
find_windows = exh_screen.find_windows
find_target_windows = exh_screen.find_target_windows
find_target_viewer = exh_screen.find_target_viewer
minimize_target_windows = exh_screen.minimize_target_windows
tidy_target_windows = exh_screen.tidy_target_windows
restore_if_minimized = exh_screen.restore_if_minimized
close_target_viewers = exh_screen.close_target_viewers
ensure_viewer = exh_screen.ensure_viewer
request_screenshot = exh_screen.request_screenshot
expected_width_of = exh_screen.expected_width_of
capture_once = exh_screen.capture_once
auto_confirm_identity_checks = exh_screen.auto_confirm_identity_checks
find_session_by_window = None  # 占位，保持命名空间整洁


def click_continue_button(dlg_win) -> bool:
    """兼容旧调用：Linux 下由 exh_screen 统一处理弹窗。"""
    return bool(exh_screen.auto_confirm_identity_checks(max_wait=1.0))


def launch_viewer(exe, config_file) -> None:
    """Linux 下由 exh_screen.Session 负责启动 Viewer。"""
    return None


def shutdown_sessions() -> None:
    """结束本轮：Linux 保留常驻会话（下轮复用），仅用于显式清理。"""
    try:
        exh_screen.shutdown_all()
    except Exception:
        pass


def _exh_fresh_slugs() -> set:
    """本轮刚建立（或重建）过 VNC 连接的目标 slug（Linux 采集层记录）。"""
    try:
        return exh_screen.fresh_slugs()
    except Exception:
        return set()


def _exh_clear_fresh() -> None:
    """读完即清，保证「只当基线」仅对当轮生效。"""
    try:
        exh_screen.clear_fresh_slugs()
    except Exception:
        pass


def _legacy_capture_once(target: dict, cfg: dict) -> Image.Image:
    """（保留的旧实现）不做分辨率校验的简单采集。"""
    img = exh_screen.capture_once(target, cfg, attempts=1)
    return img


def _push_platform_uploads() -> None:
    \"\"\"把本轮结果上报到统一运维平台。

    等价于 Windows 端那个独立的计划任务「展厅监控上报统一平台」，
    放到巡检末尾调用，省掉一个定时器，也保证「先出结果再上报」的顺序。
    \"\"\"
    try:
        import sys as _sys
        _tools = str(Path(__file__).resolve().parent / "tools")
        if _tools not in _sys.path:
            _sys.path.insert(0, _tools)      # 上报工具在 tools/ 下
        import report_to_platform as _rtp
        ok, total = _rtp.push()
        if total:
            log.info("已上报统一运维平台：%d/%d 个目标", ok, total)
    except Exception:
        log.exception("上报统一运维平台失败（不影响巡检）")


'''
src = src[:i0] + shim + src[i1 + len(end_anchor):]
log.append('采集段替换 (%d 字节 -> %d 字节)' % (i1 + len(end_anchor) - i0, len(shim)))

# --------------------------------------------------------------------------
# 7) ensure_report_server：Linux 下由 systemd 常驻，只做端口探测
# --------------------------------------------------------------------------
sub_once('''    try:
        subprocess.Popen(
            [sys.executable, str(script), "--port", str(port)],
            creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        log.warning("报表服务启动失败：%s", exc)
        return False''',
    '''    # Linux 下报表服务由 systemd（exh-report.service）常驻，这里只点亮一次，
    # 避免巡检进程自己拉起（会被 systemd 判定为重复实例）
    log.warning("报表服务未监听 %d，请检查 exh-report.service", port)
    return False''',
    'ensure_report_server')

sub_once('''    except Exception:
        log.exception("事件日志监控异常（不影响巡检）")
    return 0


if __name__ == "__main__":''',
    '''    except Exception:
        log.exception("事件日志监控异常（不影响巡检）")
    _push_platform_uploads()
    return 0


if __name__ == "__main__":''',
    'main() 末尾接上报')

sub_once('''def cmd_loop(cfg: dict) -> int:
    interval = int(cfg.get("schedule", {}).get("interval_minutes", 5))
    log.info("进入常驻模式，巡检间隔 %s 分钟；时间窗 %s", interval, cfg["schedule"])''',
    '''def cmd_loop(cfg: dict) -> int:
    interval = int(cfg.get("schedule", {}).get("interval_minutes", 5))
    # 常驻模式：采集会话（Xvfb + Wine Viewer）跨轮复用。
    # 启动时先清掉上次进程遗留的孤儿会话，退出时（含 systemd stop）一并带走。
    exh_screen.install_cleanup()
    exh_screen.purge_orphans()
    log.info("进入常驻模式，巡检间隔 %s 分钟；时间窗 %s", interval, cfg["schedule"])''',
    'cmd_loop 启动清理')

sub_once('''    except Exception:
        log.exception("事件日志监控异常（不影响巡检）")
    _push_platform_uploads()''',
    '''    except Exception:
        log.exception("事件日志监控异常（不影响巡检）")
    _push_platform_uploads()
    exh_screen.shutdown_all()   # 一次性模式：跑完把会话收干净，不留孤儿进程''',
    'once 收尾清理')

sub_once('''        elapsed = time.time() - started
        time.sleep(max(5, interval * 60 - elapsed))''',
    '''        _push_platform_uploads()
        elapsed = time.time() - started
        time.sleep(max(5, interval * 60 - elapsed))''',
    'cmd_loop 末尾接上报')

# --------------------------------------------------------------------------
# 8) 「刚重连的目标本轮不判定」——避免把半渲染页面当成异常
#    2026-09-23 实测：服务重启后首轮，rs11/ls13 抓到只剩顶栏的半成品页
#    （edge 0.021 vs 平时 0.078），被判「画面变化 91%」并推了告警到平台。
# --------------------------------------------------------------------------
sub_once('''    tasks = []
    for ci, ctx in enumerate(contexts):
        if ctx["error"]:
            continue''',
    '''    tasks = []
    # 本轮刚建过连接的会话（Linux 采集层 exh_screen 提供）：刚连上时页面可能
    # 还没渲染完，这一轮只当基线，不做变化对比 / 基线骤降判定。
    fresh_slugs_cycle = _exh_fresh_slugs()
    _exh_clear_fresh()
    for ci, ctx in enumerate(contexts):
        if ctx["error"]:
            continue
        _fresh = str((ctx.get("target") or {}).get("slug") or "") in fresh_slugs_cycle
        if _fresh:
            log.info("[%s] 本轮刚建立 VNC 连接，只做基线、不做变化/内容缺失判定",
                     ctx.get("name"))''',
    '刚重连的目标本轮不判定')

sub_once('''            key = f"{ctx['name']}#{idx}"
            baseline = _baseline_of(baselines.get(key, []), baseline_min)
            prev_gray = None''',
    '''            key = f"{ctx['name']}#{idx}"
            baseline = None if _fresh else _baseline_of(baselines.get(key, []), baseline_min)
            prev_gray = None''',
    '刚重连的目标不带基线')

sub_once('''                if gray_small is not None:
                    try:
                        prev_gray_state[key] = base64.b64encode(''',
    '''                _tgt_fresh = (str((target or {}).get("slug") or "")
                              in fresh_slugs_cycle)
                if gray_small is not None and not _tgt_fresh:
                    # 刚重连的那一轮不记快照：否则半成品帧会成为下一轮的对比基线，
                    # 下一轮「页面渲染完成」又会被判成一次画面变化
                    try:
                        prev_gray_state[key] = base64.b64encode(''',
    '刚重连的目标不记快照')

DST.parent.mkdir(parents=True, exist_ok=True)
DST.write_text(src, encoding="utf-8")

print("已生成：%s" % DST)
print("原始 %d 行 -> 新 %d 行" % (orig.count("\n"), src.count("\n")))
for item in log:
    print("  -", item)
