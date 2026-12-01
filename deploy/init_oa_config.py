"""写 conf/config.json：新增 dingtalk_oa 段；修正失效的 dingtalk_login 凭证（统一到有效的 bot 应用）。"""
import json
import os
import shutil
import time

P = "/opt/mon-platform/conf/config.json"
STAMP = int(time.time())

with open(P, encoding="utf-8") as f:
    cfg = json.load(f)

bot = cfg.get("bot") or {}
old_login = dict(cfg.get("dingtalk_login") or {})

changes = []

# 1) dingtalk_oa：OA 事件订阅 + 审批 API 用同一个有效应用
cfg["dingtalk_oa"] = {
    "client_id": bot.get("client_id", ""),
    "client_secret": bot.get("client_secret", ""),
    "aes_key": "",          # 钉钉事件订阅「加密模式」时填 EncodingAESKey；明文模式留空
    "token": "",            # 事件订阅签名 token，与钉钉后台一致
    "corp_id": "",          # 企业 CorpId（解密结果里也能拿到，可选）
    "note": "OA 审批事件订阅与门户钉钉登录共用 bot 应用。钉钉后台需开通："
            "Contact.User.Read（通讯录个人信息读）、Workflow.Instance.Write（工作流实例写）；"
            "事件订阅 → 审批 → bpms_instance_change，请求地址 "
            "https://itops.example.com/oa/dingtalk/callback",
}
changes.append("新增 dingtalk_oa 段（client_id=%s）" % bot.get("client_id"))

# 2) dingtalk_login：原凭证已失效（invalidClientIdOrSecret），统一到有效应用
login = cfg.get("dingtalk_login") or {}
if login.get("client_id") != bot.get("client_id"):
    changes.append("dingtalk_login.client_id: %s → %s（原凭证已失效）"
                   % (login.get("client_id"), bot.get("client_id")))
    login["client_id"] = bot.get("client_id", "")
    login["client_secret"] = bot.get("client_secret", "")
login.setdefault("enabled", True)
login.setdefault("auto_bind_by_name", True)
login.setdefault("redirect_uri", "https://itops.example.com/login/dingtalk/callback")
cfg["dingtalk_login"] = login

shutil.copy2(P, P + ".bak-oa-%d" % STAMP)
with open(P, "w", encoding="utf-8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)

for c in changes:
    print("[OK]", c)
print("[BAK] %s.bak-oa-%d" % (P, STAMP))

with open(P, encoding="utf-8") as f:
    c2 = json.load(f)
print("dingtalk_login:", {k: (v[:8] + "..." if isinstance(v, str) and len(v) > 12 else v)
                           for k, v in c2["dingtalk_login"].items()})
print("dingtalk_oa:", {k: (v[:8] + "..." if isinstance(v, str) and len(v) > 12 else v)
                        for k, v in c2["dingtalk_oa"].items()})
