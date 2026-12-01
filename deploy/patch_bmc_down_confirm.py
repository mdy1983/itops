# -*- coding: utf-8 -*-
"""给 bmc_exporter.py 增加"带确认的去抖"判定：
- 采集失败(拿不到 Redfish 数据) → 先 ping 该 BMC IP：
  · ping 不通 → bmc_up=0（真断开，1 个周期即告警）
  · ping 通   → 容忍：连续失败未达 down_confirm_cycles(默认5) 时 bmc_up=1；
                连续达到 5 个周期 → bmc_up=0 告警；中途成功即把计数清零。
备份 + 每条替换计数校验(必须=1) + ast.parse 校验，防静默丢改动。"""
import shutil, time, ast, sys, json

CODE = "/opt/h3c-monitor/tools/bmc_exporter.py"
CONF = "/opt/h3c-monitor/conf/bmc.json"
ts = int(time.time())
bak = "%s.bak-downconfirm-%d" % (CODE, ts)
shutil.copy(CODE, bak)
src = open(CODE, encoding="utf-8").read()

edits = []

edits.append((
"import ssl\nimport sys\n",
"import ssl\nimport subprocess\nimport sys\n",
"import subprocess"))

edits.append((
"        self.last_err = {}       # ip -> 错误信息\n",
"        self.last_err = {}       # ip -> 错误信息\n        self.fail_streak = {}    # ip -> 连续采集失败次数（带去抖确认）\n",
"init fail_streak"))

edits.append((
'    def run_host(self, h):\n        ip = h["ip"]\n',
'    def _ping_ok(self, ip):\n        """ping 探活：通则 True；-c 2 防单包丢包误判。"""\n        try:\n            r = subprocess.run(["ping", "-c", "2", "-W", "2", ip],\n                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)\n            return r.returncode == 0\n        except Exception:\n            return False\n\n    def run_host(self, h):\n        ip = h["ip"]\n',
"_ping_ok method"))

edits.append((
"        with self.lock:\n            c = self.cache.setdefault(ip, {})\n            c[\"fast\"] = fast\n",
"        with self.lock:\n            self.fail_streak[ip] = 0\n            c = self.cache.setdefault(ip, {})\n            c[\"fast\"] = fast\n",
"reset streak on success"))

edits.append((
'        except Exception as e:\n            with self.lock:\n                self.cache.setdefault(ip, {})\n                self.cache[ip]["fast"] = ["bmc_up{%s} 0" % self._lbl(h)]\n                self.cache[ip]["ts"] = time.time()\n                self.cache[ip]["err"] = str(e)\n            print("[%s] FAST 失败: %s" % (ip, e), flush=True)\n            return\n',
'        except Exception as e:\n            with self.lock:\n                self.fail_streak[ip] = self.fail_streak.get(ip, 0) + 1\n                streak = self.fail_streak[ip]\n            reachable = self._ping_ok(ip)\n            confirm = int(self.conf.get("down_confirm_cycles", 5))\n            if not reachable:\n                up, reason = 0, "ping不通->真断开,1周期告警"\n            elif streak >= confirm:\n                up, reason = 0, "ping通但连续%d周期无数据->告警" % streak\n            else:\n                up, reason = 1, "ping通(容忍中 %d/%d)" % (streak, confirm)\n            with self.lock:\n                self.cache.setdefault(ip, {})\n                self.cache[ip]["fast"] = ["bmc_up{%s} %d" % (self._lbl(h), up)]\n                self.cache[ip]["ts"] = time.time()\n                self.cache[ip]["err"] = "%s | %s" % (reason, e)\n            print("[%s] FAST失败 streak=%d ping=%s bmc_up=%d: %s" % (ip, streak, "通" if reachable else "不通", up, reason), flush=True)\n            return\n',
"grace except block"))

for old, new, desc in edits:
    n = src.count(old)
    if n != 1:
        print("ABORT: edit[%s] matched %d (expected 1) — 未写入" % (desc, n))
        sys.exit(1)
    src = src.replace(old, new)

ast.parse(src)
open(CODE, "w", encoding="utf-8").write(src)
ast.parse(open(CODE, encoding="utf-8").read())
print("CODE patched OK; backup:", bak)

cbak = "%s.bak-dcc-%d" % (CONF, ts)
shutil.copy(CONF, cbak)
d = json.load(open(CONF, encoding="utf-8"))
d["down_confirm_cycles"] = 5
json.dump(d, open(CONF, "w", encoding="utf-8"), indent=2, ensure_ascii=False)
print("CONF down_confirm_cycles =", json.load(open(CONF, encoding="utf-8")).get("down_confirm_cycles"), "; backup:", cbak)
print("DONE")
