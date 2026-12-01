# -*- coding: utf-8 -*-
"""给 bmc_exporter 的 Redfish Session 增加兼容老旧 iDRAC 的 TLS 上下文。
问题：iDRAC8 2.50 等老旧固件只协商旧 TLS/弱套件，requests 默认 TLS 握手失败 ->
bmc_up=0（“Redfish 根资源不可访问”）。放宽到 ALL:@SECLEVEL=0 即可连上（仅影响内网 BMC）。
幂等：已打过补丁（含 [tls-compat] 标记）则跳过。改前备份。
"""
import os, datetime

P = "/opt/h3c-monitor/tools/bmc_exporter.py"
src = open(P, encoding="utf-8").read()

MARK = "[tls-compat]"
OLD = '            ad = HTTPAdapter(max_retries=rt, pool_connections=4, pool_maxsize=4)'
NEW = (
    '            # [tls-compat] 兼容老旧 iDRAC（iDRAC8 2.50 等只协商旧 TLS/弱套件）\n'
    '            try:\n'
    '                import ssl as _ssl\n'
    '                _ctx = _ssl.SSLContext(_ssl.PROTOCOL_TLS_CLIENT)\n'
    '                _ctx.set_ciphers("ALL:@SECLEVEL=0")\n'
    '                _ctx.check_hostname = False\n'
    '                _ctx.verify_mode = _ssl.CERT_NONE\n'
    '                _ctx.options &= ~getattr(_ssl, "OP_NO_TLSv1", 0)\n'
    '                _ctx.options &= ~getattr(_ssl, "OP_NO_TLSv1_1", 0)\n'
    '            except Exception:\n'
    '                _ctx = None\n'
    '            ad = HTTPAdapter(max_retries=rt, pool_connections=4, pool_maxsize=4,\n'
    '                             ssl_context=_ctx)'
)

if MARK in src:
    print("ALREADY_PATCHED skip")
elif OLD not in src:
    print("OLD_BLOCK_NOT_FOUND !! 需要人工核对 bmc_exporter.py 适配器创建代码")
else:
    ts = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    bak = P + ".bak-" + ts
    # ast 校验（与项目约定一致：改动后全量语法校验）
    import ast
    ast.parse(src.replace(OLD, NEW))
    os.rename(P, bak)
    open(P, "w", encoding="utf-8").write(src.replace(OLD, NEW))
    print("PATCHED ; backup=%s" % bak)
