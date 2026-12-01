# -*- coding: utf-8 -*-
"""test_eventlog.py — 事件日志监控回归（指纹/聚合/冷却/告警卡/PS 脚本安全）。

不连真实设备：用注入的 fetcher 喂事件行；state 用临时文件。
"""
import json
import sys
import tempfile
import datetime as dt
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import eventlog_monitor as E

PASS = 0
FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("[PASS] %s" % name)
    else:
        FAIL += 1
        print("[FAIL] %s  %s" % (name, extra))


def ts(min_ago):
    return (dt.datetime.now() - dt.timedelta(minutes=min_ago)).strftime("%Y-%m-%d %H:%M:%S")


print("=" * 62)
print("1. 消息规范化（数字归一 → 同一错误模板聚成一条）")
check("纯数字差异不影响指纹", E.norm_msg("设备 \\Device\\Harddisk0\\DR0 上有坏块") ==
      E.norm_msg("设备 \\Device\\Harddisk3\\DR7 上有坏块"))
check("空白压缩", E.norm_msg("a\n  b\tc") == "a b c")
check("空消息安全", E.norm_msg(None) == "")

print()
print("2. 分类")
cfg_hw = E.DEFAULTS["hardware_provider_re"]
check("WHEA-Logger → hardware", E.classify("WHEA-Logger", "已更正的硬件错误", cfg_hw) == "hardware")
check("disk → hardware", E.classify("disk", "设备上有坏块", cfg_hw) == "hardware")
check("Kernel-Power → hardware（意外断电）", E.classify("Kernel-Power", "系统已重启", cfg_hw) == "hardware")
check("Chrome provider → chrome", E.classify("Chrome", "渲染进程崩溃", cfg_hw) == "chrome")
check("Application Error + chrome.exe 消息 → chrome",
      E.classify("Application Error", "错误应用程序名称: chrome.exe，版本: 1.0", cfg_hw) == "chrome")
check("Application Error + 非 Chrome 消息 → 忽略",
      E.classify("Application Error", "错误应用程序名称: outlook.exe", cfg_hw) is None)
check("DCOM 10016 → 忽略（噪音）", E.classify("Microsoft-Windows-DistributedCOM",
      "应用程序-特定 权限设置未授予", cfg_hw) is None)
check("Google Update → chrome", E.classify("Google Update", "更新失败", cfg_hw) == "chrome")

print()
print("3. 聚合（24h 窗口 + 超过 2 次）")
evs = [
    {"log": "System", "t": ts(10), "p": "WHEA-Logger", "i": 18, "m": "已更正的硬件错误 code 1"},
    {"log": "System", "t": ts(60), "p": "WHEA-Logger", "i": 18, "m": "已更正的硬件错误 code 2"},
    {"log": "System", "t": ts(200), "p": "WHEA-Logger", "i": 18, "m": "已更正的硬件错误 code 3"},
    {"log": "System", "t": ts(120), "p": "disk", "i": 7, "m": "坏块"},
    {"log": "System", "t": ts(130), "p": "disk", "i": 7, "m": "坏块"},          # 只有 2 次 → 不达标
    {"log": "Application", "t": ts(30), "p": "Application Error", "i": 1000,
     "m": "错误应用程序名称: chrome.exe，异常代码 0xc0000005"},
    {"log": "Application", "t": ts(50), "p": "Application Error", "i": 1000,
     "m": "错误应用程序名称: chrome.exe，异常代码 0xc0000005"},
    {"log": "Application", "t": ts(80), "p": "Application Error", "i": 1000,
     "m": "错误应用程序名称: chrome.exe，异常代码 0xc0000005"},
    # 窗口外（30h 前）→ 不计数
    {"log": "System", "t": ts(30 * 60), "p": "WHEA-Logger", "i": 99, "m": "窗口外"},
]
hits = E.aggregate(evs, window_hours=24, min_count=3, hw_re=cfg_hw)
by_fp = {h["provider"] + "#" + str(h["event_id"]): h for h in hits}
check("WHEA 3 次达标", by_fp.get("WHEA-Logger#18", {}).get("count") == 3,
      json.dumps(hits[:2], ensure_ascii=False)[:150])
check("chrome.exe 崩溃 3 次达标（分类为 chrome）",
      by_fp.get("Application Error#1000", {}).get("cat") == "chrome")
check("disk 2 次不达标（>2 才告）", "disk#7" not in by_fp)
check("窗口外事件不计数", "WHEA-Logger#99" not in by_fp)
hits2 = E.aggregate(evs, window_hours=24, min_count=3, hw_re=cfg_hw,
                    now=dt.datetime.now() + dt.timedelta(days=2))
check("2 天后重放：24h 滚动窗口内无事件 → 不告", hits2 == [])

print()
print("4. 冷却（同一指纹 24h 内只告一次）")
tmp = Path(tempfile.mkdtemp())
E.STATE_FILE = tmp / "eventlog_state.json"
E.LAST_FILE = tmp / "eventlog_last.json"
cfg = {"alert": {}, "eventlog": {
    "enabled": True, "targets": [{"name": "后端-屏幕3-播控电脑", "host": "192.0.2.20",
                                  "user": "admin", "pwd": "YOUR_PASSWORD"}],
    "min_count": 3, "scan_interval_minutes": 30, "alert_cooldown_hours": 24,
}}
sent = []


def fake_fetch():
    """新架构：fetcher 无参，返回采集器落盘结构 [{name,host,at,error,events}]。"""
    assert True
    return [{"name": "后端-屏幕3-播控电脑", "host": "192.0.2.20",
             "at": ts(0), "error": "", "events": evs}]


E.run(cfg, send=False, dry=True, fetcher=fake_fetch)
st1 = E.load_state()
check("dry 模式不写冷却标记", st1.get("fingerprints") in (None, {}),
      json.dumps(st1, ensure_ascii=False)[:120])
E.run(cfg, send=False, dry=False, fetcher=fake_fetch)
st2 = E.load_state()
check("真实运行会写冷却标记", len(st2.get("fingerprints") or {}) >= 2)
n_before = len(st2["fingerprints"])
r3 = E.run(cfg, send=False, dry=False, fetcher=fake_fetch)
check("第二次扫描：全部命中冷却 → 无新告警", r3["scanned"][0]["fresh"] == 0
      and len(E.load_state()["fingerprints"]) == n_before)

print()
print("5. 告警卡")
ec = E.load_config(cfg)
target = cfg["eventlog"]["targets"][0]
title, text = E.build_alert_markdown(target, hits, ec)
check("标题含目标名与类数", "后端-屏幕3-播控电脑" in title and "2 类" in title, title)
check("卡片含「告警」关键词（机器人关键词限制）", "告警" in title or "告警" in text)
check("卡片含次数与最近时间", "24h 内 3 次" in text and "最近" in text)
check("卡片含阈值说明（超过 2 次）", "超过 2 次" in text)
check("样例消息被引用", "chrome.exe" in text)

print()
print("6. PS 采集器脚本（eventlog_fetch.ps1）静态守卫")
ps = (BASE / "eventlog_fetch.ps1").read_text(encoding="utf-8")
check("ps1 是 UTF-8 带 BOM（PS5.1：无 BOM 中文乱码 / 带 BOM 才按 UTF-8 读）",
      (BASE / "eventlog_fetch.ps1").read_bytes()[:3] == bytes([0xEF, 0xBB, 0xBF]), "缺 BOM")
check("ps1 含中文系统的『无事件』消息匹配（不当作错误）",
      "找不到任何与指定的选择条件匹配的事件" in ps)
check("ps1 含远程读取（Get-WinEvent -ComputerName）", "Get-WinEvent -ComputerName $t.host" in ps)
check("ps1 拉两个日志（System + Application）", "@('System','Application')" in ps)
check("ps1 错误级筛选（Level 1,2）", "Level = @(1,2)" in ps)
check("ps1 凭据可选（有 user 才构造 PSCredential）",
      "if ($t.user)" in ps and "ConvertTo-SecureString $t.pwd" in ps)
check("ps1 结果落 data/eventlog_events.json（python 读这个）",
      "eventlog_events.json" in ps and "Out-File" in ps)
check("ps1 错误不中断（单目标失败不影响其它）",
      "error = $err" in ps and "$_.Exception.Message" in ps)
check("ps1 从脚本位置推断根目录（避免中文路径写死）",
      "$PSScriptRoot" in ps)
check("模块改为读采集器输出（不再直接调 powershell）",
      "read_results" in E.__doc__ + str(dir(E)) and not hasattr(E, "build_ps_script"))

print()
print("7. due 节流")
ecfg = {"eventlog": {"enabled": True, "scan_interval_minutes": 30,
                     "targets": [{"host": "x"}]}}
E.STATE_FILE = tmp / "eventlog_state.json"     # 空 state
E.STATE_FILE.write_text("{}", encoding="utf-8")
check("无 last_scan → 该扫", E.due(ecfg) is True)
E.STATE_FILE.write_text(json.dumps(
    {"last_scan": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}), encoding="utf-8")
check("刚扫过 5 分钟 → 不扫", E.due(ecfg) is False)
check("30.1 分钟前扫过 → 该扫", E.due(
    ecfg, now=dt.datetime.now() + dt.timedelta(minutes=31)) is True)
check("disabled → 永不扫", E.due({"eventlog": {"enabled": False, "targets": [{"host": "x"}]}}) is False)

print()
print("8. 配置合并与关闭")
r = E.run({"eventlog": {"enabled": False, "targets": [{"host": "x"}]}}, send=False, dry=True,
          fetcher=fake_fetch)
check("enabled=false → 直接返回", r.get("disabled") is True)

print()
print("9. 已知噪音忽略规则（2026-09-25 NetBT 4321 工作组主浏览器争抢）")
_cfg = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
rules = _cfg["eventlog"]["ignore_rules"]
# 线上真实白名单（config 里补过 netbt|browser；DEFAULTS 那份没有，会让 NetBT 分类为 None）
hw_re_cfg = _cfg["eventlog"].get("hardware_provider_re") or cfg_hw
check("config 已配置 ignore_rules", bool(rules))
NETBT = ('名称 "WORKGROUP      :1d" 不能注册到 IP 地址 192.0.2.20 的界面上。 '
         '具有 IP 地址 192.0.2.9 的计算机不允许这个名称被此计算机占用。')
check("真实 NetBT 4321 → 命中忽略", E.match_ignore("NetBT", 4321, NETBT, rules) is not None)
check("NetBT 其它 ID 不忽略（不误伤）", E.match_ignore("NetBT", 4319, NETBT, rules) is None)
check("NetBT 4321 但消息无关 → 不忽略", E.match_ignore("NetBT", 4321, "其它错误", rules) is None)
check("disk 坏块不受影响", E.match_ignore("disk", 7, "坏块", rules) is None)
check("WHEA 不受影响", E.match_ignore("WHEA-Logger", 18, "已更正的硬件错误", rules) is None)
check("空规则列表 → 不忽略", E.match_ignore("NetBT", 4321, NETBT, []) is None)
check("脏规则（无任何筛选项）不误伤", E.match_ignore("NetBT", 4321, NETBT, [{"reason": "x"}]) is None)
check("event_id 非数字不崩（有 ID 白名单时不忽略，不抛异常）",
      E.match_ignore("NetBT", None, NETBT, rules) is None)

st9: dict = {}
evs9 = [{"log": "System", "t": ts(5 * i), "p": "NetBT", "i": 4321, "m": NETBT} for i in range(6)]
evs9 += [{"log": "System", "t": ts(11), "p": "disk", "i": 7, "m": "坏块"},
         {"log": "System", "t": ts(13), "p": "disk", "i": 7, "m": "坏块"},
         {"log": "System", "t": ts(17), "p": "disk", "i": 7, "m": "坏块"}]
hits9 = E.aggregate(evs9, window_hours=24, min_count=3, hw_re=hw_re_cfg,
                    ignore_rules=rules, stats=st9)
check("NetBT 302 条被抑制 → 不达标", all(h["provider"] != "NetBT" for h in hits9),
      json.dumps(hits9, ensure_ascii=False)[:150])
check("真实故障不受抑制影响（disk 仍达标）",
      any(h["provider"] == "disk" for h in hits9))
check("抑制计数正确", st9.get("ignored") == 6, str(st9))
check("抑制分组带原因", "主浏览器" in (st9.get("ignored_groups") or [{}])[0].get("reason", ""))
t9, txt9 = E.build_alert_markdown({"name": "屏幕3", "host": "192.0.2.20"}, hits9,
                                  E.DEFAULTS, ignored=st9.get("ignored_groups"))
check("告警卡注明已抑制（不是静默丢掉）", "已按规则抑制" in txt9 and "NetBT" in txt9, txt9[-160:])
check("卡片仍含真实故障", "disk" in txt9)

# 真实采集数据回放（data/eventlog_events.json 里有 300+ 条 NetBT 4321）
real = BASE / "data" / "eventlog_events.json"
if real.exists():
    try:
        rd = json.loads(real.read_text(encoding="utf-8-sig"))
        rd = rd if isinstance(rd, list) else [rd]
        rev = (rd[0].get("events") or []) if rd else []
        st_r: dict = {}
        hits_r = E.aggregate(rev, window_hours=24, min_count=3, hw_re=hw_re_cfg,
                             ignore_rules=rules, stats=st_r)
        nb = [e for e in rev if str(e.get("p")) == "NetBT"]
        def _in24(e):
            try:
                return (dt.datetime.now() - dt.datetime.strptime(
                    str(e.get("t")), "%Y-%m-%d %H:%M:%S")).total_seconds() <= 24 * 3600
            except (ValueError, TypeError):
                return False

        nb_in = [e for e in nb if _in24(e)]      # 采集窗口 26h，24h 窗口外的不计
        check("真实数据回放：NetBT 条数 > 3", len(nb) > 3, str(len(nb)))
        check("真实数据回放：NetBT 全部被抑制，不再告警",
              all(h["provider"] != "NetBT" for h in hits_r))
        check("真实数据回放：抑制计数 = 24h 窗口内 NetBT 条数",
              st_r.get("ignored") == len(nb_in) and len(nb_in) > 0,
              "%s vs %s" % (st_r.get("ignored"), len(nb_in)))
    except Exception as exc:                                    # noqa: BLE001
        check("真实数据回放可解析", False, str(exc))
else:
    print("[SKIP] 无 data/eventlog_events.json，跳过真实回放")

print("=" * 62)
print("结果：%d 通过 / %d 失败" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)