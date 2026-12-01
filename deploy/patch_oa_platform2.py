"""补丁 2：OA 回调端点加入免登录白名单 + 接入说明补充加密模式要求。"""
import ast
import os
import shutil
import sys
import time

ROOT = os.environ.get("OAPATCH_ROOT", "/opt/mon-platform")
APP = os.path.join(ROOT, "app.py")
STAMP = int(time.time())

PUB_OLD = '''                "/login/dingtalk", "/login/dingtalk/callback",'''
PUB_NEW = '''                "/login/dingtalk", "/login/dingtalk/callback",
                # 钉钉 OA 审批事件回调：钉钉服务器不会带平台会话，只能靠请求本身鉴权。
                # 安全依据：加密模式下强制 AES 解密 + SHA1 验签（mon_oa.decrypt_event）；
                # 明文模式下强制校验事件签名且未配置 token 时一律拒绝执行（fail-closed），
                # 避免任何人伪造审批事件触发 MAC 登记 / 交换机配置变更。
                "/oa/dingtalk/callback",'''

SETUP_OLD = '''            "<li>推送方式选「HTTP 推送」；加密模式请把 EncodingAESKey 填入 "
            "<code>dingtalk_oa.aes_key</code>、签名 token 填入 <code>dingtalk_oa.token</code>"
            "（明文模式可留空）</li>"'''
SETUP_NEW = '''            "<li>推送方式选「HTTP 推送」，<b>加密模式</b>（推荐）：把 EncodingAESKey 填入 "
            "<code>dingtalk_oa.aes_key</code>、签名 token 填入 <code>dingtalk_oa.token</code>。"
            "若选明文模式，必须同时填 <code>dingtalk_oa.token</code>，否则回调只记录不执行"
            "（安全兜底，防伪造审批事件改交换机配置）</li>"'''

TAIL_OLD = '''if __name__ == "__main__":
    port = int(FILE_CFG.get("listen_port", 8080))'''


def main():
    src = open(APP, encoding="utf-8").read()
    todo = []
    if "钉钉 OA 审批事件回调：钉钉服务器不会带平台会话" not in src:
        todo.append(("免登录白名单", PUB_OLD, PUB_NEW))
    if "dingtalk_oa.token</code>，否则回调只记录不执行" not in src:
        todo.append(("接入说明", SETUP_OLD, SETUP_NEW))
    if not todo:
        print("[SKIP] 两处均已是新版")
        return 0
    for label, old, new in todo:
        cnt = src.count(old)
        if cnt != 1:
            raise RuntimeError("[ABORT] %s 锚点命中 %d 次（应为 1）" % (label, cnt))
        src = src.replace(old, new, 1)
        print("[OK] %s" % label)
    ast.parse(src)
    shutil.copy2(APP, APP + ".bak-oa2-%d" % STAMP)
    print("[BAK] %s.bak-oa2-%d" % (APP, STAMP))
    with open(APP, "w", encoding="utf-8") as f:
        f.write(src)
    ast.parse(open(APP, encoding="utf-8").read())
    print("[OK] app.py 已写入并复校")
    return 0


if __name__ == "__main__":
    sys.exit(main())
