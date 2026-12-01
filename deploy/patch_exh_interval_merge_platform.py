#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
平台侧：把「展厅采集间隔」与「展厅大屏巡检间隔」合并为一个入口，并下发到采集机。

改动（161.200 /opt/mon-platform）
1. app.py 配置页隐藏 interval_exhibition；保存 exh_interval_minutes 时
   - 自动把同值写入 interval_exhibition（平台采集节流，保持数据一致）
   - 调用 _push_exh_interval() 下发到采集机 162.170 的 /bot/config
   - 下发结果追加到 flash，失败不静默
2. app.py 新增 _push_exh_interval()：用 exhibition_api.collector_url（新增）+
   exhibition_api.token，GET 采集机报表服务 /bot/config?token=&interval=
3. conf/config.json 的 exhibition_api 增 collector_url = http://192.0.2.170:8081
   （原 base_url 指向 161.200:8081，实测无监听，是历史遗留失效地址）
4. tools/collect.py 让 interval_exhibition 真正生效：
   - collect_exhibition() 纳入 run() 的 due() 节流
   - due() 排除采集机逐屏上报写的 collect_run（note='来自 xxx'），
     否则会被上报刷成「刚采集过」而永远跳过
   - collect_exhibition 在未启用离线判定时也写一条 collect_run 供 due 计时

幂等：逐条 new 片段存在即跳过；ast/json 校验 + 落盘复读；先备份。
"""
from __future__ import annotations

import ast
import json
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("EXHMERGE_ROOT") or "/opt/mon-platform")
STAMP = int(time.time())
APP = ROOT / "app.py"
COLL = ROOT / "tools" / "collect.py"
CONF = ROOT / "conf" / "config.json"

PUSH_FN = '''def _push_exh_interval(value: int) -> str:
    """把「展厅大屏巡检间隔」下发到采集机 162.170 的报表服务。

    平台 exhibition_api.base_url 指向 161.200:8081（实测无监听，历史遗留），
    所以用新增的 collector_url 直连采集机；token 复用同一段的 bot_token。
    采集机巡检每轮重新加载 config.json，下发后下一轮自动生效，无需重启服务。
    """
    import urllib.parse
    import urllib.request
    try:
        api = FILE_CFG.get("exhibition_api") or {}
        base = str(api.get("collector_url") or api.get("base_url") or "").rstrip("/")
        token = str(api.get("token") or "")
        if not base:
            return "（未配置 exhibition_api.collector_url，未下发到采集机）"
        url = base + "/bot/config?" + urllib.parse.urlencode(
            {"token": token, "interval": int(value)})
        with urllib.request.urlopen(url, timeout=10) as r:
            j = json.loads(r.read().decode("utf-8"))
        if j.get("ok"):
            return "（已下发采集机：%s）" % (j.get("detail") or "OK")
        return "（下发采集机失败：%s）" % (j.get("error") or "未知错误")
    except Exception as exc:                                  # noqa: BLE001
        return "（下发采集机异常：%s）" % exc

'''

REPL = [
    ("app.py", "新增下发函数",
     '''    except Exception as exc:                                    # noqa: BLE001
        print("[config] 同步展厅巡检配置失败：%s" % exc)
        return ""

@app.route("/config", methods=["GET", "POST"])
''',
     '''    except Exception as exc:                                    # noqa: BLE001
        print("[config] 同步展厅巡检配置失败：%s" % exc)
        return ""

''' + PUSH_FN + '''@app.route("/config", methods=["GET", "POST"])
'''),
    ("app.py", "保存时联动 + 下发",
     '''        for k in keys:
            ex("UPDATE app_config SET v=%s WHERE k=%s", (str(request.form[k]).strip(), k))
        conf(reload=True)
        flash("配置已保存并生效" + _sync_exh_config(request.form))
        return redirect(url_for("config_view"))
''',
     '''        for k in keys:
            ex("UPDATE app_config SET v=%s WHERE k=%s", (str(request.form[k]).strip(), k))
        # 「展厅大屏巡检间隔」是唯一入口：自动联动平台采集间隔，并下发到采集机
        note = ""
        raw = (request.form.get("exh_interval_minutes") or "").strip()
        if raw:
            try:
                iv = int(raw)
            except ValueError:
                iv = 0
            if 1 <= iv <= 120:
                ex("UPDATE app_config SET v=%s WHERE k='interval_exhibition'", (str(iv),))
                ex("UPDATE app_config SET v=%s WHERE k='exh_interval_minutes'", (str(iv),))
                note = _push_exh_interval(iv)
            else:
                note = "（⚠️ 展厅巡检间隔需为 1~120 的整数，未联动下发）"
        conf(reload=True)
        flash("配置已保存并生效" + _sync_exh_config(request.form) + note)
        return redirect(url_for("config_view"))
'''),
    ("app.py", "配置页隐藏被合并的项",
     '''        fields = []
        for r in items:
            itype = "text"
''',
     '''        fields = []
        for r in items:
            if r["k"] == "interval_exhibition":
                continue  # 已合并进「展厅大屏巡检间隔」，保存时自动同步
            itype = "text"
'''),
    ("app.py", "配置页说明",
     '''            f"采集器每分钟检查一次，到达各类型设定的间隔才真正采集。"
            f"设备的增删改请到 <a href='/devices'>设备管理</a>。</div>")
''',
     '''            f"采集器每分钟检查一次，到达各类型设定的间隔才真正采集。"
            f"<b>展厅大屏巡检间隔</b>只保留一项：保存时同时作用于平台展厅采集，"
            f"并自动下发到采集机 162.170，下一轮巡检生效（无需重启）。"
            f"设备的增删改请到 <a href='/devices'>设备管理</a>。</div>")
'''),
    ("tools/collect.py", "due 排除上报记录污染",
     '''        cur.execute("""SELECT MAX(finished_at) t FROM collect_run
                       WHERE source=%s AND ok=1""", (source,))
''',
     '''        # exhibition 的 collect_run 同时被采集机逐屏上报写入（note='来自 xxx'），
        # 节流只能看采集器自己写的记录，否则会被上报刷成「刚采集过」而永远跳过。
        cur.execute("""SELECT MAX(finished_at) t FROM collect_run
                       WHERE source=%s AND ok=1
                         AND (source <> 'exhibition'
                              OR note IS NULL OR note NOT LIKE '来自 %%')""", (source,))
'''),
    ("tools/collect.py", "未启用离线判定也记录一轮",
     '''        if stale_min <= 0:
            print("[exhibition] 未开启「长时间未上报」判定（exhibition_stale_minutes=0），跳过")
            return
''',
     '''        if stale_min <= 0:
            cur.execute("""INSERT INTO collect_run (source,started_at,finished_at,ok,devices,errors,note)
                           VALUES ('exhibition',%s,NOW(),1,0,0,%s)""",
                        (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "已检查（未启用离线判定）"))
            print("[exhibition] 未开启「长时间未上报」判定（exhibition_stale_minutes=0），跳过")
            return
'''),
    ("tools/collect.py", "展厅采集纳入间隔节流",
     '''    if mode in ("all", "exhibition"):
        try:
            collect_exhibition()
        except Exception as e:
            print("[exhibition] 失败:", e)
''',
     '''    if mode in ("all", "exhibition"):
        try:
            run("exhibition", collect_exhibition, "exhibition")
        except Exception as e:
            print("[exhibition] 失败:", e)
'''),
]

PATHS = {"app.py": APP, "tools/collect.py": COLL}


def main() -> int:
    texts = {n: p.read_text(encoding="utf-8") for n, p in PATHS.items()}
    ctext = CONF.read_text(encoding="utf-8")

    pending = [(n, l, o, w) for n, l, o, w in REPL if w not in texts[n]]
    need_conf = '"collector_url"' not in ctext
    if not pending and not need_conf:
        print("[SKIP] 平台侧所有改动均已应用")
        return 0

    for p in list(PATHS.values()) + [CONF]:
        shutil.copy2(p, p.with_name(p.name + ".bak-exhmerge-%d" % STAMP))
    print("[BAK] app.py / collect.py / config.json 已备份 *.bak-exhmerge-%d" % STAMP)

    for name, label, old, new in pending:
        cnt = texts[name].count(old)
        if cnt != 1:
            raise RuntimeError("[ABORT] %s / %s 锚点命中 %d 次" % (name, label, cnt))
        texts[name] = texts[name].replace(old, new, 1)
        print("[OK] %s :: %s" % (name, label))

    if need_conf:
        anchor = '    "base_url": "http://192.0.2.200:8081",\n'
        if ctext.count(anchor) != 1:
            raise RuntimeError("[ABORT] config.json exhibition_api.base_url 锚点不唯一")
        ctext = ctext.replace(
            anchor,
            anchor + '    "collector_url": "http://192.0.2.170:8081",\n', 1)
        json.loads(ctext)
        CONF.write_text(ctext, encoding="utf-8")
        print("[OK] conf/config.json 增 collector_url")

    for n, s in texts.items():
        ast.parse(s)
        PATHS[n].write_text(s, encoding="utf-8")

    for n, key in (("app.py", "_push_exh_interval"),
                   ("app.py", "interval_exhibition"),
                   ("tools/collect.py", "run(\"exhibition\", collect_exhibition"),
                   ("tools/collect.py", "note NOT LIKE '来自 %%'")):
        assert key in PATHS[n].read_text(encoding="utf-8"), "落盘校验失败: " + n
    assert '"collector_url": "http://192.0.2.170:8081"' in CONF.read_text(encoding="utf-8")
    print("[OK] ast/json + 落盘复读校验通过")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("[FAIL]", exc)
        sys.exit(1)
