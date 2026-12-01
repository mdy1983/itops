# -*- coding: utf-8 -*-
"""人工确认「无异常」按钮 + 告警静默 回归测试

需求（2026-09-16）：钉钉告警消息上加「确认无异常」按钮，人工确认后
该告警解除、发恢复提示、静默期内不再告警。

覆盖：
  1. 按钮 token：签名 / 验签 / 过期 / 篡改
  2. 按钮构造：数量上限、标题、URL 可反解
  3. acks 存储：写 / 读 / 过期 / 撤销 / str-int 屏号兼容
  4. apply_confirm：确认（发 actionCard + 撤销按钮）/ 撤销 / 无效 token
  5. 巡检集成：已确认异常不再告警；告警消息带按钮；恢复通知不重复发
  6. 报表服务 /confirm 接口（真 HTTP，含静态服务不受影响）

全部离线（钉钉 Webhook 用假实现），acks.json 写在临时目录。
"""
import functools
import json
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import ThreadingHTTPServer
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import monitor_ack  # noqa: E402
import monitor_alert  # noqa: E402
import monitor_detect as detect  # noqa: E402
import report_server  # noqa: E402
import vnc_monitor  # noqa: E402

PASS = FAIL = 0
SEC = "test-secret-0123456789abcdef"
FIXTURE_SHOTS = None      # 由 main() 设置：模拟一次巡检的留档目录


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name}  {detail}")


class FakeWebhook:
    """记录所有发送调用，不真的发钉钉。"""

    calls: list = []

    def __init__(self, webhook_url="", secret="", at_mobiles=None, at_all=False, timeout=15):
        self.webhook_url = webhook_url
        self.secret = secret
        self.at_mobiles = list(at_mobiles or [])
        self.at_all = bool(at_all)
        self.last_error = ""

    @property
    def enabled(self):
        return True

    def send_markdown(self, title, text):
        FakeWebhook.calls.append(("markdown", title, text, []))
        return True

    def send_action_card(self, title, text, buttons=None, single_title="", single_url="",
                         btn_orientation="1"):
        FakeWebhook.calls.append(("actionCard", title, text, list(buttons or [])))
        return True

    def send_text(self, text):
        FakeWebhook.calls.append(("text", "", text, []))
        return True


# ---------------------------------------------------------------------------
def test_token():
    print("--- 1. 按钮 token ---")
    tok = monitor_ack.sign_token("左1上", [(1, "blank")], SEC, hours=1)
    p = monitor_ack.verify_token(tok, SEC)
    check("token 可验签", bool(p) and p.get("t") == "左1上" and p.get("items") == [[1, "blank"]],
          f"payload={p}")
    check("错误密钥验签失败", monitor_ack.verify_token(tok, "other-secret") is None)
    tampered = tok[:-1] + ("0" if tok[-1] != "0" else "1")
    check("签名被篡改则失败", monitor_ack.verify_token(tampered, SEC) is None)
    b64, sig = tok.split(".", 1)
    fake = monitor_ack._b64e(json.dumps({"t": "x", "items": [[1, "blank"]]}).encode())
    check("payload 被换掉则失败",
          monitor_ack.verify_token(f"{fake}.{sig}", SEC) is None)
    exp_payload = {"t": "x", "items": [[1, "blank"]], "e": int(time.time()) - 10}
    eb = monitor_ack._b64e(json.dumps(exp_payload).encode())
    check("过期 token 失败",
          monitor_ack.verify_token(f"{eb}.{monitor_ack._sign(eb, SEC)}", SEC) is None)
    check("畸形 token 失败", monitor_ack.verify_token("garbage", SEC) is None)
    check("空 token 失败", monitor_ack.verify_token("", SEC) is None)


def test_buttons():
    print("--- 2. 按钮构造 ---")
    base = "http://192.0.2.170:8080"
    a1 = detect.Anomaly(1, detect.BLANK, "空白页", None)
    btns = monitor_ack.build_ack_buttons(base, SEC, "左1上", [a1], 1)
    check("单异常 -> 1 个按钮", len(btns) == 1, f"got {len(btns)}")
    title, url = btns[0]
    check("按钮标题含「无异常」", "无异常" in title, title)
    check("按钮标题含类型短名", "白屏" in title, title)
    check("按钮 URL 指向 /confirm", "/confirm?" in url and base in url, url)
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    p = monitor_ack.verify_token(q["s"][0], SEC)
    check("按钮 URL 可反解目标与异常",
          p and p["t"] == "左1上" and p["items"] == [[1, "blank"]], f"payload={p}")
    check("默认动作是 ack", q.get("a") == ["ack"])

    # 多屏目标：标题带屏号
    a3 = detect.Anomaly(3, detect.CRASH, "崩溃", None)
    btns3 = monitor_ack.build_ack_buttons(base, SEC, "右侧6个屏", [a3], 6)
    check("多屏目标按钮带屏号", "屏3" in btns3[0][0], btns3[0][0])

    # 异常多于 4 个：3 个单独 + 1 个全部
    many = [detect.Anomaly(i, detect.CRASH, "崩溃", None) for i in range(1, 7)]
    btnsm = monitor_ack.build_ack_buttons(base, SEC, "右侧6个屏", many, 6)
    check("超过 4 个异常时按钮仍为 4 个", len(btnsm) == 4, f"got {len(btnsm)}")
    check("最后一个按钮是「全部确认」", "全部" in btnsm[-1][0], btnsm[-1][0])
    pm = monitor_ack.verify_token(
        urllib.parse.parse_qs(urllib.parse.urlparse(btnsm[-1][1]).query)["s"][0], SEC)
    check("「全部确认」token 覆盖 6 个异常", len(pm["items"]) == 6, f"got {pm['items']}")

    check("无密钥则不生成按钮",
          monitor_ack.build_ack_buttons(base, "", "左1上", [a1], 1) == [])
    check("无异常则不生成按钮",
          monitor_ack.build_ack_buttons(base, SEC, "左1上", [], 1) == [])
    check("短标签映射", monitor_ack.short_label("crash") == "崩溃"
          and monitor_ack.short_label("no_page") == "无画面")


def test_store():
    print("--- 3. acks 存储 ---")
    monitor_ack.add_acks("左1上", [(1, "blank"), (2, "crash")], hours=24, by="测试")
    check("确认后 is_acked=True", monitor_ack.is_acked("左1上", 1, "blank"))
    check("屏号 str/int 兼容", monitor_ack.is_acked("左1上", "2", "crash"))
    check("类型不同不命中", not monitor_ack.is_acked("左1上", 1, "crash"))
    check("未确认的目标不命中", not monitor_ack.is_acked("左2中", 1, "blank"))
    rows = monitor_ack.list_acks()
    check("list_acks 返回 2 条", len(rows) == 2, f"got {rows}")

    # 过期
    data = monitor_ack.load_acks()
    data["左1上"]["1"]["until"] = "2020-01-01T00:00:00"
    monitor_ack.save_acks(data)
    check("过期后不再命中", not monitor_ack.is_acked("左1上", 1, "blank"))
    check("list_acks 自动剔除过期", len(monitor_ack.list_acks()) == 1)

    removed = monitor_ack.remove_acks("左1上", [(2, "crash")])
    check("撤销单条", removed == [(2, "crash")] and not monitor_ack.is_acked("左1上", 2, "crash"))
    monitor_ack.add_acks("左2中", [(1, "blank"), (2, "blank")], hours=24)
    removed_all = monitor_ack.remove_acks("左2中")
    check("撤销目标全部", len(removed_all) == 2 and not monitor_ack.list_acks())
    check("撤销不存在的目标返回空", monitor_ack.remove_acks("不存在") == [])


def test_apply_confirm():
    print("--- 4. apply_confirm ---")
    cfg = {"alert": {"webhook_url": "http://fake", "ack_silence_hours": 24},
           "report": {"port": 8080}}
    base = "http://192.0.2.170:8080"
    tok = monitor_ack.sign_token("左2中", [(1, "crash")], SEC)

    FakeWebhook.calls.clear()
    ok, msg, detail = monitor_ack.apply_confirm(tok, SEC, "ack", cfg,
                                                by="钉钉按钮", base_url=base)
    check("确认成功", ok and "已确认" in msg, msg)
    check("静默已写入", monitor_ack.is_acked("左2中", 1, "crash"))
    last = FakeWebhook.calls[-1]
    check("确认通知用 actionCard", last[0] == "actionCard", last[0])
    check("确认通知带「撤销确认」按钮",
          bool(last[3]) and "撤销" in last[3][0][0], f"{last[3]}")
    check("通知正文含静默时长说明", "不再发钉钉告警" in last[2], last[2][:120])
    undo_url = last[3][0][1]
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(undo_url).query)
    check("撤销按钮 a=undo", qs.get("a") == ["undo"], str(qs.get("a")))
    check("撤销按钮 token 合法",
          monitor_ack.verify_token(qs["s"][0], SEC) is not None)

    # 撤销
    FakeWebhook.calls.clear()
    ok2, msg2, _ = monitor_ack.apply_confirm(tok, SEC, "undo", cfg, base_url=base)
    check("撤销成功", ok2 and "已撤销" in msg2, msg2)
    check("撤销后不再静默", not monitor_ack.is_acked("左2中", 1, "crash"))
    check("撤销通知已发出", any("撤销" in c[1] for c in FakeWebhook.calls))

    # 无效 token
    ok3, msg3, _ = monitor_ack.apply_confirm("bad.token", SEC, "ack", cfg)
    check("无效 token 被拒", not ok3 and "无效" in msg3, msg3)
    check("无效 token 不写入静默", not monitor_ack.is_acked("左2中", 1, "crash"))

    # notify=False 不发消息
    FakeWebhook.calls.clear()
    tok2 = monitor_ack.sign_token("左1下", [(1, "blank")], SEC)
    ok4, _, _ = monitor_ack.apply_confirm(tok2, SEC, "ack", cfg, notify=False)
    check("notify=False 时不发通知", ok4 and not FakeWebhook.calls)


def test_pipeline():
    print("--- 5. 巡检集成 ---")
    now = __import__("datetime").datetime.now()
    monitor_ack.remove_acks("右侧6个屏")
    monitor_ack.add_acks("右侧6个屏", [(2, "blank")], hours=24, by="测试")

    anomalies = [detect.Anomaly(1, detect.BLANK, "空白", None),
                 detect.Anomaly(2, detect.BLANK, "空白", None)]
    kept, acked = vnc_monitor.filter_acked_anomalies("右侧6个屏", anomalies, now)
    check("已确认的屏被剔除出告警", [a.screen_index for a in kept] == [1]
          and [a.screen_index for a in acked] == [2])
    kept2, acked2 = vnc_monitor.filter_acked_anomalies(
        "右侧6个屏", [detect.Anomaly(2, detect.CRASH, "崩溃", None)], now)
    check("同屏不同类型不受确认影响", len(kept2) == 1 and not acked2)

    # 告警消息带确认按钮
    cfg = {"alert": {"webhook_url": "http://fake", "ack_secret": SEC, "ack_silence_hours": 24},
           "report": {"port": 8080, "base_url": "http://192.0.2.170:8080"}}
    target = {"name": "左1上", "host": "192.0.2.122", "screens": 1}
    FakeWebhook.calls.clear()
    ok = vnc_monitor.send_alert(target, [detect.Anomaly(1, detect.BLANK, "空白页", None)],
                                cfg, {"cooldowns": {}}, now, FIXTURE_SHOTS)
    check("告警发送成功", ok)
    kind, title, text, btns = FakeWebhook.calls[-1]
    check("告警用 actionCard", kind == "actionCard", kind)
    check("告警带 1 个确认按钮", len(btns) == 1 and "无异常" in btns[0][0], str(btns))
    check("告警正文保留结论 + 报表链接",
          "结论" in text and "查看巡检详情" in text, text[:100])
    check("正文含按钮用法提示", "确认无异常" in text)

    # 未配 ack_secret 时退回 markdown（不影响告警可达性）
    FakeWebhook.calls.clear()
    vnc_monitor.send_alert(target, [detect.Anomaly(1, detect.BLANK, "空白页", None)],
                           {"alert": {"webhook_url": "http://fake"}}, {}, now, FIXTURE_SHOTS)
    check("未配 ack_secret 退回 markdown", FakeWebhook.calls[-1][0] == "markdown")

    # 正常巡检消息不带按钮
    FakeWebhook.calls.clear()
    vnc_monitor.send_alert(target, [], cfg, {}, now, FIXTURE_SHOTS)
    check("正常消息仍是 markdown", FakeWebhook.calls[-1][0] == "markdown")

    # handle_recovery：已确认的登记条目静默出表、不补发恢复
    monitor_ack.remove_acks("左1上")
    monitor_ack.add_acks("左1上", [(1, "blank")], hours=24)
    state = {"cooldowns": {}, "baselines": {}, "last_status": {}, "active_alerts": {}}
    vnc_monitor._register_active_alerts(
        state, "左1上", [detect.Anomaly(1, detect.BLANK, "空白", None)], now)
    check("告警已登记", state["active_alerts"]["左1上"][1]["kind"] == "blank")
    FakeWebhook.calls.clear()
    vnc_monitor.handle_recovery(target,
                                [detect.Anomaly(1, detect.BLANK, "空白", None)], cfg, state, now)
    check("已确认的登记条目被静默出表", not state["active_alerts"].get("左1上"),
          str(state["active_alerts"]))
    check("不再补发恢复通知",
          not any(c[0] == "markdown" and "恢复" in (c[1] or "") for c in FakeWebhook.calls))

    # 回归：未确认的告警仍正常发恢复
    monitor_ack.remove_acks("左2中")
    t2 = {"name": "左2中", "host": "192.0.2.127", "screens": 1}
    state2 = {"cooldowns": {}, "baselines": {}, "last_status": {}, "active_alerts": {}}
    vnc_monitor._register_active_alerts(
        state2, "左2中", [detect.Anomaly(1, detect.CRASH, "崩溃", None)], now)
    FakeWebhook.calls.clear()
    vnc_monitor.handle_recovery(t2, [], cfg, state2, now)
    check("未确认的告警仍发恢复通知",
          any("恢复" in (c[1] or "") for c in FakeWebhook.calls), str(FakeWebhook.calls))


def test_report_server_http(tmp: Path):
    print("--- 6. 报表服务 /confirm 端到端 ---")
    shots = tmp / "shots"
    shots.mkdir(parents=True, exist_ok=True)
    (shots / "index.html").write_text("<html><body>report ok</body></html>", encoding="utf-8")

    test_cfg = {"alert": {"webhook_url": "http://fake", "ack_secret": SEC,
                          "ack_silence_hours": 24},
                "report": {"port": 8080}}
    orig_load_cfg = report_server.load_cfg
    report_server.load_cfg = lambda: test_cfg
    handler = functools.partial(report_server.Handler, directory=str(shots))
    httpd = ThreadingHTTPServer(("203.0.113.1", 0), handler)
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    port = httpd.server_address[1]
    try:
        monitor_ack.remove_acks("左1上")
        tok = monitor_ack.sign_token("左1上", [(1, "blank")], SEC)
        r = requests.get(f"http://203.0.113.1:{port}/confirm",
                         params={"s": tok, "a": "ack"}, timeout=10)
        check("确认接口返回 200", r.status_code == 200, str(r.status_code))
        check("页面提示已确认", "已确认无异常" in r.text)
        check("HTTP 确认后静默生效", monitor_ack.is_acked("左1上", 1, "blank"))
        check("确认走的是钉钉 actionCard",
              any(c[0] == "actionCard" for c in FakeWebhook.calls))

        r2 = requests.get(f"http://203.0.113.1:{port}/confirm",
                          params={"s": "bad-token", "a": "ack"}, timeout=10)
        check("无效 token 返回提示页", r2.status_code == 200 and "无效" in r2.text)

        r3 = requests.get(f"http://203.0.113.1:{port}/confirm",
                          params={"s": tok, "a": "undo"}, timeout=10)
        check("撤销接口可用", r3.status_code == 200 and "已撤销" in r3.text)
        check("撤销后不再静默", not monitor_ack.is_acked("左1上", 1, "blank"))

        r4 = requests.get(f"http://203.0.113.1:{port}/index.html", timeout=10)
        check("静态报表服务不受影响", r4.status_code == 200 and "report ok" in r4.text)
    finally:
        httpd.shutdown()
        httpd.server_close()
        report_server.load_cfg = orig_load_cfg


def main() -> int:
    global FIXTURE_SHOTS
    tmp = Path(tempfile.mkdtemp(prefix="ack_test_"))
    FIXTURE_SHOTS = tmp / "shots" / "2026-09-16" / "left1a_110000"
    FIXTURE_SHOTS.mkdir(parents=True, exist_ok=True)
    # acks.json 落到临时目录，绝不碰生产 data/
    monitor_ack.DATA_DIR = tmp
    monitor_ack.ACK_PATH = tmp / "acks.json"
    # 钉钉发送换假实现
    monitor_alert.DingTalkWebhook = FakeWebhook  # type: ignore[assignment]

    test_token()
    test_buttons()
    test_store()
    test_apply_confirm()
    test_pipeline()
    test_report_server_http(tmp)

    print("=" * 60)
    print(f"结果：{PASS} 通过 / {FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
