# -*- coding: utf-8 -*-
"""探测 3 台 iDRAC7（192.0.2.70/.201/.210）的 TLS 能力与 Redfish 现状。
目的：确认之前“无 Redfish”是真实缺失，还是因旧固件只支持 TLS1.0/1.1 导致握手失败（误判）。
- TLS：依次用 -tls1 / -tls1_1 / -tls1_2 握手，看哪个版本能成功（决定 bmc-exporter 能否连上）
- Redfish：用宽松 SSL 上下文 GET /redfish/v1 与 Managers 端点，提取 FirmwareVersion
"""
import ssl, json, subprocess, sys, urllib.request

IPS = ["192.0.2.70", "192.0.2.201", "192.0.2.210"]
USER, PWD = "root", "YOUR_BMC_PASSWORD"


def tls_probe(ip):
    res = {}
    for ver in ("tls1", "tls1_1", "tls1_2"):
        try:
            out = subprocess.run(
                ["openssl", "s_client", "-connect", "%s:443" % ip, "-" + ver],
                input=b"", capture_output=True, timeout=20)
            txt = out.stdout.decode("utf-8", "replace") + out.stderr.decode("utf-8", "replace")
            proto = ""; vrc = ""
            for line in txt.splitlines():
                if line.startswith("Protocol"):
                    proto = line.split(":", 1)[1].strip()
                if "Verify return code" in line:
                    vrc = line.split(":", 1)[1].strip()
            res[ver] = {"protocol": proto, "verify": vrc}
        except Exception as e:  # noqa
            res[ver] = {"error": str(e)[:120]}
    return res


def rf_probe(ip):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        ctx.set_ciphers("ALL:@SECLEVEL=0")
    except Exception:  # noqa
        pass
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.options |= ssl.OP_NO_TLSv1_3
    out = {}
    for path in ("/redfish/v1/", "/redfish/v1/Managers/iDRAC.Embedded.1"):
        try:
            req = urllib.request.Request(
                "https://%s%s" % (ip, path),
                headers={"Accept": "application/json"})
            r = urllib.request.urlopen(req, timeout=20, context=ctx)
            body = r.read().decode("utf-8", "replace")
            fw = ""
            try:
                j = json.loads(body)
                fw = j.get("FirmwareVersion", "")
                if not fw and "RedfishVersion" in j:
                    fw = "(root, RedfishVersion=%s)" % j.get("RedfishVersion")
            except Exception:  # noqa
                pass
            out[path] = {"status": r.status, "FirmwareVersion": fw,
                         "snippet": body[:300]}
        except Exception as e:  # noqa
            out[path] = {"error": str(e)[:200]}
    return out


if __name__ == "__main__":
    for ip in IPS:
        print("=" * 64)
        print("IP", ip)
        print("TLS :", json.dumps(tls_probe(ip), ensure_ascii=False))
        print("RF  :", json.dumps(rf_probe(ip), ensure_ascii=False))
