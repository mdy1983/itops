# -*- coding: utf-8 -*-
"""幂等回填钉钉 OA 事件订阅参数到 161.200 的平台配置。

用法（在 161.200 上执行，或本地用 MON_PWD 远程执行）：
    python3 deploy/set_dingtalk_oa.py --aes-key XXXXX --token YYYYY [--corp-id ZZZZ]

行为：
  1. 备份 conf/config.json 到 config.json.bak-oa-<时间戳>
  2. 写入 dingtalk_oa.aes_key / token / corp_id（空值参数则跳过该字段，保留原值）
  3. 重启 mon-platform
  4. 回读校验并打印结果
"""
from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime

CONF = "/opt/mon-platform/conf/config.json"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--aes-key", default="")
    ap.add_argument("--token", default="")
    ap.add_argument("--corp-id", default="")
    ap.add_argument("--no-restart", action="store_true")
    args = ap.parse_args()

    if not os.path.exists(CONF):
        print("配置文件不存在:", CONF)
        return 2

    with io.open(CONF, encoding="utf-8") as f:
        cfg = json.load(f)

    oa = cfg.setdefault("dingtalk_oa", {})
    oa.setdefault("client_id", cfg.get("dingtalk_login", {}).get("client_id", ""))
    oa.setdefault("client_secret", cfg.get("dingtalk_login", {}).get("client_secret", ""))

    ts = datetime.now().strftime("%Y%m%d%H%M%S")
    bak = "%s.bak-oa-%s" % (CONF, ts)
    shutil.copy2(CONF, bak)
    print("备份 ->", bak)

    changed = []
    for key, val in (("aes_key", args.aes_key), ("token", args.token), ("corp_id", args.corp_id)):
        val = (val or "").strip()
        if val and oa.get(key) != val:
            oa[key] = val
            changed.append(key)

    if not changed:
        print("无变化，字段已是目标值")
    else:
        tmp = CONF + ".tmp"
        with io.open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(cfg, ensure_ascii=False, indent=2))
        os.replace(tmp, CONF)
        print("已更新字段:", ", ".join(changed))

    with io.open(CONF, encoding="utf-8") as f:
        back = json.load(f)["dingtalk_oa"]
    for key in ("client_id", "aes_key", "token", "corp_id"):
        v = back.get(key) or ""
        print("  %-10s = %s" % (key, (v[:12] + "…(%d)" % len(v)) if v else "(空)"))

    if not args.no_restart and changed:
        subprocess.run(["systemctl", "restart", "mon-platform"], check=False)
        subprocess.run(["systemctl", "is-active", "mon-platform"], check=False)
        print("已重启 mon-platform")

    return 0


if __name__ == "__main__":
    sys.exit(main())
