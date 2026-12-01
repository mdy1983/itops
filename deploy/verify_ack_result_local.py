#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""巡检侧闭环验证：不实发钉钉、不写 acks.json、不改动生产确认数据。

1. mock _notify / add_acks / remove_acks，完整跑一遍 apply_confirm 的
   ack 与 undo 分支，验证钉钉消息里带「处理结果 + 网页链接」。
2. 验证 /confirm 处理里已挂上「即时重建首页」。
3. 用真实 record.json + 当前 acks.json 重建一次首页，验证「👌 已人工确认」出现。
"""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import monitor_ack as ack  # noqa: E402
import report as reporting  # noqa: E402

cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
secret = str((cfg.get("alert") or {}).get("ack_secret") or "")
assert secret, "config.json 缺少 alert.ack_secret"
base = "http://192.0.2.170:8081"
items = [(1, "no_page")]
token = ack.sign_token("闭环验证-假目标", items, secret)

print("=== 1. 钉钉确认/撤销消息（mock，未实发、未落盘） ===")
cap = {}


def fake_notify(c, title, text, buttons=None):
    cap.update(title=title, text=text, buttons=buttons)
    return True


def fake_add(name, it, hours=24, by=""):
    return it


def fake_remove(name, it=None):
    return it or []


saved = (ack._notify, ack.add_acks, ack.remove_acks)
ack._notify, ack.add_acks, ack.remove_acks = fake_notify, fake_add, fake_remove
try:
    ok_ack, msg_ack, _ = ack.apply_confirm(
        token, secret, "ack", cfg, by="钉钉按钮", base_url=base, notify=True)
    cap_ack = dict(cap)
    ok_undo, msg_undo, _ = ack.apply_confirm(
        token, secret, "undo", cfg, by="钉钉按钮", base_url=base, notify=True)
    cap_undo = dict(cap)
finally:
    ack._notify, ack.add_acks, ack.remove_acks = saved

print("ack  ok =", ok_ack, "|", msg_ack[:60])
print(cap_ack["text"])
print("--- 撤销 ---")
print("undo ok =", ok_undo, "|", msg_undo[:60])
print(cap_undo["text"])
assert ok_ack and ok_undo, "确认/撤销分支应成功"
assert "处理结果" in cap_ack["text"] and "打开巡检总览查看处理结果" in cap_ack["text"]
assert cap_ack["buttons"] and "撤销确认" in cap_ack["buttons"][0][0]
assert "打开巡检总览查看处理结果" in cap_undo["text"]
print("PASS: 钉钉消息带处理结果 + 网页链接，撤销按钮仍在")

print("=== 2. /confirm 即时重建首页（模拟成功请求，不实发/不写数据） ===")
rs_src = (ROOT / "report_server.py").read_text(encoding="utf-8")
assert "reporting.rebuild_index(SHOTS_DIR, cfg)" in rs_src
assert "import report as reporting" in rs_src

import types  # noqa: E402
import urllib.parse  # noqa: E402
import unittest.mock as umock  # noqa: E402
import report_server as rs  # noqa: E402

fake = types.SimpleNamespace(
    headers={"Host": "203.0.113.1:8081"},
    send_response=lambda *a: None,
    send_header=lambda *a: None,
    end_headers=lambda: None,
    wfile=types.SimpleNamespace(write=lambda b: None),
)
called = {"n": 0}


def fake_rebuild(shots_root, cfg):
    called["n"] += 1
    return Path(shots_root) / "index.html"


with umock.patch.object(rs, "load_cfg", return_value={"alert": {"ack_secret": "x"}}), \
     umock.patch.object(rs.monitor_ack, "apply_confirm", return_value=(True, "已确认", {})), \
     umock.patch.object(rs, "render_confirm_page", return_value="<html>ok</html>"), \
     umock.patch.object(rs.reporting, "rebuild_index", side_effect=fake_rebuild):
    rs.Handler.handle_confirm(fake, urllib.parse.urlparse("/confirm?s=fake&a=ack"))

print("rebuild_index 调用次数 =", called["n"])
assert called["n"] == 1, "确认成功必须立即重建首页"
print("PASS: /confirm 成功后立即 rebuild_index（网页与钉钉同步显示结果）")

print("=== 3. 真实首页渲染「👌 已人工确认」 ===")
acks = ack.load_acks()
valid = []
now = dt.datetime.now()
for name, per in acks.items():
    if not isinstance(per, dict):
        continue
    for scr, info in per.items():
        if not isinstance(info, dict):
            continue
        until = ack._parse_ts(info.get("until", ""))
        if until is not None and now < until:
            valid.append((name, scr, info.get("kind")))
print("当前有效人工确认条目：", len(valid), valid[:4])

out = reporting.rebuild_index(ROOT / "shots", cfg)
html = out.read_text(encoding="utf-8")
n_ack = html.count("👌 已人工确认")
print("首页文件：", out, "| 已确认标记数 =", n_ack,
      "| 双通道说明 =", "异常在网页与钉钉同时告警" in html)
assert "异常在网页与钉钉同时告警" in html
if valid:
    assert n_ack >= 1, "有有效确认条目，首页应显示「已人工确认」"
    print("PASS: 人工确认结果已在网页显示")
else:
    print("PASS(结构): 当前无有效确认条目，状态列逻辑已就位")

print("ALL_ASSERTIONS = True")
