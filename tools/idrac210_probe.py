import ssl, requests, re, sys, time
try:
    import urllib3
    urllib3.disable_warnings()
except Exception:
    pass

LOG = "/tmp/idrac210.txt"
def log(*a):
    line = " ".join(str(x) for x in a)
    with open(LOG, "a") as f:
        f.write(line + "\n")
    print(line, flush=True)

class TLSAdapter(requests.adapters.HTTPAdapter):
    def init_poolmanager(self, *a, **k):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        try:
            ctx.set_ciphers("ALL:@SECLEVEL=0")
        except Exception as e:
            log("set_ciphers warn:", e)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        ctx.options &= ~getattr(ssl, "OP_NO_TLSv1", 0)
        ctx.options &= ~getattr(ssl, "OP_NO_TLSv1_1", 0)
        k["ssl_context"] = ctx
        return super().init_poolmanager(*a, **k)

def mk():
    s = requests.Session()
    s.mount("https://", TLSAdapter())
    s.verify = False
    return s

IP = "192.0.2.210"
paths = [
    ("/redfish/v1/", "Redfish root"),
    ("/redfish/v1/Systems", "Redfish Systems"),
    ("/", "web root"),
    ("/data?get=sysDesc", "1.x data sysDesc"),
]

open(LOG, "w").close()
s = mk()
for path, label in paths:
    t0 = time.time()
    try:
        r = s.get(f"https://{IP}{path}", auth=("root", "YOUR_BMC_PASSWORD"), timeout=(20, 40))
        body = r.text
        snippet = re.sub(r"\s+", " ", body)[:500]
        m = re.findall(r"PowerEdge [A-Za-z0-9]+\s*[A-Za-z0-9]*|R7[0-9x]{2}|R6[0-9x]{2}|iDRAC[^<\"]*", body)
        log(f"[{label}] {path} -> HTTP {r.status_code} ({round(time.time()-t0,1)}s)")
        log("    snippet:", snippet)
        if m:
            log("    model-hint:", list(dict.fromkeys(m))[:8])
    except Exception as e:
        log(f"[{label}] {path} -> ERR {type(e).__name__}: {str(e)[:160]} ({round(time.time()-t0,1)}s)")
log("DONE")
