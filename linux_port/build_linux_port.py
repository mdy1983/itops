# -*- coding: utf-8 -*-
"""构建 Linux 移植包：复制可移植模块 + 适配机器人 + 生成 Linux 版 config.json。

用法: python build_linux_port.py [Windows展厅监控目录] [输出目录]
"""
import json
import re
import shutil
import sys
from pathlib import Path

SRC = Path(sys.argv[1] if len(sys.argv) > 1 else r"C:\Users\YOUR_USER\WorkBuddy\展厅监控")
DST = Path(sys.argv[2] if len(sys.argv) > 2 else
           r"C:\Users\YOUR_USER\WorkBuddy\展厅监控\linux_port\pkg")

# 逐字移植（无平台依赖）
VERBATIM = ["monitor_detect.py", "monitor_alert.py", "monitor_ack.py",
            "report.py", "report_server.py", "llm_client.py"]

# 本模块自己写的
OWN = ["exh_screen.py", "exh_input.py", "exh_monitor.py"]

PLATFORM_HOST = "192.0.2.200"
REPORT_PORT = 8081
VIEWER_CONF_DIR = "/opt/mon-platform/vnc-conf"


def main():
    DST.mkdir(parents=True, exist_ok=True)
    (DST / "data").mkdir(exist_ok=True)
    (DST / "logs").mkdir(exist_ok=True)
    (DST / "shots").mkdir(exist_ok=True)
    (DST / "vncconf").mkdir(exist_ok=True)
    (DST / "tmp").mkdir(exist_ok=True)

    # 1) 逐字移植
    for name in VERBATIM:
        shutil.copy2(SRC / name, DST / name)
        print("复制 %-22s %d 字节" % (name, (DST / name).stat().st_size))

    # 2) 本模块自研文件
    here = Path(__file__).resolve().parent
    for name in OWN:
        shutil.copy2(here / name, DST / name)
        print("复制 %-22s %d 字节" % (name, (DST / name).stat().st_size))

    # 2b) 工具脚本
    tools_src = here / "tools"
    if tools_src.is_dir():
        (DST / "tools").mkdir(exist_ok=True)
        for f in sorted(tools_src.glob("*.py")):
            shutil.copy2(f, DST / "tools" / f.name)
            print("复制 %-22s %d 字节" % ("tools/" + f.name, f.stat().st_size))

    # 2b-2) 品牌图标（报表服务从 shots/ 根提供，见 _deploy_exh.sh）
    static_src = SRC / "static"
    if static_src.is_dir():
        (DST / "static").mkdir(exist_ok=True)
        for f in sorted(static_src.glob("*")):
            if f.is_file():
                shutil.copy2(f, DST / "static" / f.name)
                print("复制 %-22s %d 字节" % ("static/" + f.name, f.stat().st_size))

    # 2e) systemd 单元与安装脚本
    dep_src = here / "deploy"
    if dep_src.is_dir():
        (DST / "deploy").mkdir(exist_ok=True)
        for f in sorted(dep_src.glob("*")):
            if f.is_file():
                shutil.copy2(f, DST / "deploy" / f.name)
                print("复制 %-22s %d 字节" % ("deploy/" + f.name, f.stat().st_size))

    # 2d) 运维文档
    readme = here / "README-LINUX.md"
    if readme.exists():
        shutil.copy2(readme, DST / "README-LINUX.md")
        print("复制 %-22s %d 字节" % ("README-LINUX.md", (DST / "README-LINUX.md").stat().st_size))

    # 2c) 上报工具（Windows 端是独立计划任务，Linux 端改成巡检末尾调用）
    rtp = (SRC / "tools" / "report_to_platform.py").read_text(encoding="utf-8")

    def patch(old, new, tag):
        nonlocal rtp
        assert rtp.count(old) == 1, "[%s] 期望 1 处，实际 %d 处" % (tag, rtp.count(old))
        rtp = rtp.replace(old, new, 1)

    patch('''# 统一监控平台
PLATFORM = "http://192.0.2.200:8080"
TOKEN = "YOUR_PLATFORM_UPLOAD_TOKEN"
TIMEOUT = 60''',
          '''# 统一监控平台（Linux 端与平台同机，地址/令牌优先取 config.json 的 platform 段）
PLATFORM = "http://192.0.2.200:8080"
TOKEN = "YOUR_PLATFORM_UPLOAD_TOKEN"
TIMEOUT = 60


def platform_target() -> tuple:
    """返回 (上报地址, 令牌)。"""
    p = (load_local_cfg().get("platform") or {})
    return (str(p.get("url") or PLATFORM).rstrip("/"),
            str(p.get("token") or TOKEN))''', 'platform_target')

    patch('''        r = requests.post(f"{PLATFORM}/api/upload", data=data, files=files or None,
                          headers={"X-Token": TOKEN}, timeout=TIMEOUT)''',
          '''        base, token = platform_target()
        r = requests.post(f"{base}/api/upload", data=data, files=files or None,
                          headers={"X-Token": token}, timeout=TIMEOUT)''', 'post_item 用配置')

    old_main = rtp[rtp.index("def main() -> int:"):]
    new_main = '''def push(cfg: dict | None = None, force: bool = False, dry: bool = False,
         only_slug: str = "", quiet: bool = False) -> tuple:
    """上报新轮次，返回 (成功数, 总数)。巡检进程直接调用这个。"""
    cfg = cfg or load_local_cfg()
    state = load_state()
    items = collect_uploads(cfg, state, force)
    if only_slug:
        items = [i for i in items if i["slug"] == only_slug]
    if not items:
        if not quiet:
            print("没有需要上报的新轮次")
        return 0, 0
    if not quiet:
        print(f"待上报 {len(items)} 个目标：")
    ok = 0
    for it in items:
        if post_item(it, dry):
            ok += 1
            if not dry:
                state[it["slug"]] = {
                    "last_time": it["when"],
                    "reported_at": dt.datetime.now().isoformat(timespec="seconds")}
    if not dry:
        save_state(state)
    if not quiet:
        print(f"完成：{ok}/{len(items)} 成功")
    return ok, len(items)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="忽略已上报标记")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--slug", default="", help="只上报指定目标")
    args = ap.parse_args()
    ok, total = push(force=args.force, dry=args.dry_run, only_slug=args.slug)
    if total == 0:
        return 0
    return 0 if ok == total else 1


if __name__ == "__main__":
    sys.exit(main())
'''
    rtp = rtp.replace(old_main, new_main)
    assert "def push(" in rtp
    (DST / "tools" / "report_to_platform.py").write_text(rtp, encoding="utf-8")
    print("适配 tools/report_to_platform.py（%d 字节，新增 push()）" % len(rtp.encode("utf-8")))

    # 3) 机器人：把 vnc_monitor / screen_recover 换成 Linux 实现
    bot = (SRC / "dingtalk_bot.py").read_text(encoding="utf-8")
    for old, new in (("import vnc_monitor", "import exh_monitor as vnc_monitor"),
                     ("import screen_recover", "import exh_input as screen_recover")):
        assert bot.count(old) >= 1, "找不到：%s" % old
        bot = bot.replace(old, new)
    (DST / "dingtalk_bot.py").write_text(bot, encoding="utf-8")
    print("适配 dingtalk_bot.py（%d 字节）" % len(bot.encode("utf-8")))

    # 4) 生成 Linux 版 config.json
    cfg = json.loads((SRC / "config.json").read_text(encoding="utf-8"))
    for k in ("viewer_exe", "viewer_window_mode", "viewer_window_size"):
        cfg.pop(k, None)

    for t in cfg.get("targets", []):
        t.pop("vnc_config", None)   # 凭据统一从 /opt/mon-platform/vnc-conf/<host>.vnc 取

    cfg["report"] = dict(cfg.get("report") or {})
    cfg["report"].update({
        "enabled": True,
        "port": REPORT_PORT,
        "bind": "203.0.113.0",
        "base_url": "http://%s:%d" % (PLATFORM_HOST, REPORT_PORT),
    })

    cfg["schedule"] = dict(cfg.get("schedule") or {})
    cfg["schedule"]["skip_dates"] = []
    cfg["schedule"]["extra_dates"] = []

    cfg["alert"] = dict(cfg.get("alert") or {})
    cfg["alert"]["platform_url"] = "http://%s:8080" % PLATFORM_HOST

    cfg["platform"] = dict(cfg.get("platform") or {})
    cfg["platform"]["url"] = "http://%s:8080" % PLATFORM_HOST

    # 事件日志采集保留在 Windows 本机（Linux 无法走 DCOM）
    ev = dict(cfg.get("eventlog") or {})
    ev["enabled"] = False
    ev["note"] = ("事件日志采集保留在 192.0.2.170 本机计划任务执行并推送到平台；"
                  "Linux 端不参与（详见迁移说明）")
    cfg["eventlog"] = ev

    cfg["bot"] = {"enabled": True}

    # Linux 采集层参数
    cfg["exh"] = {
        "display_min": 120,
        "display_max": 160,
        "viewer_exe": "/opt/vnc-monitor/viewer/vncviewer.exe",
        "wineprefix": "/opt/vnc-monitor/.wine",
        "src_conf_dir": VIEWER_CONF_DIR,
        "session_max_minutes": 720,
        # 常驻会话上限：实测每会话约 70~120MB（Wine 为主）。24 个全留时 `free` 口径
        # 约 +2.3GB，本机 7.4GB 还剩 ~1.8GB 可用，够用；真到紧张时
        # mem_guard_mb 会自动回收最久未用的会话。
        "max_sessions": 24,
        "connect_timeout_seconds": 90,
        "mem_guard_mb": 500,
        "settle_interval": 0.7,
        "note": ("本机无 X 服务器，采集靠 Xvfb + Wine RealVNC Viewer；"
                 "远端分辨率见 data/resolutions.json（可跑 exh_screen.py probe 重新探测）"),
    }

    cfg.setdefault("runtime", {})["host"] = PLATFORM_HOST

    (DST / "config.json").write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    print("生成 config.json（%d 个目标，报表端口 %d）"
          % (len(cfg.get("targets", [])), REPORT_PORT))

    # 5) 复核：没有 Windows 残留
    leftovers = []
    for f in list(DST.glob("*.py")):
        s = f.read_text(encoding="utf-8")
        for pat in ("WinDLL", "wintypes", "keybd_event", "kernel32", "user32",
                    "creationflags", "LOCALAPPDATA"):
            n = len(re.findall(pat, s))
            if n and f.name != "exh_monitor.py":
                leftovers.append("%s:%s x%d" % (f.name, pat, n))
    print("Windows 残留检查：", ", ".join(leftovers) if leftovers else "干净")


if __name__ == "__main__":
    main()
