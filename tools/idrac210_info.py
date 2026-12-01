import paramiko, time, sys, ssl, requests

IP = "192.0.2.210"
USER, PW = "root", "YOUR_BMC_PASSWORD"

def flush(s):
    sys.stdout.write(s + "\n"); sys.stdout.flush()

# ---- 1) SMASH CLP show (model + firmware) ----
ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect(IP, username=USER, password=PW, look_for_keys=False,
            allow_agent=False, timeout=25, disabled_algorithms={},
            banner_timeout=30, auth_timeout=25)
c = ssh.invoke_shell()
c.settimeout(20)
time.sleep(2)
try:
    c.recv(65536)
except Exception:
    pass

def rac(cmd, wait=7):
    c.send(cmd + "\n")
    out = b""
    end = time.time() + wait
    while time.time() < end:
        if c.recv_ready():
            out += c.recv(4096)
        else:
            time.sleep(0.2)
    flush("CMD[%s]:\n%s" % (cmd, out.decode("utf-8", "replace")[:1500]))

for cmd in ["show /system1", "show /admin1/firmware1", "show /admin1"]:
    rac(cmd)
c.close(); ssh.close()

# ---- 2) /data management API test ----
flush("\n##### /data API test #####")
try:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.set_ciphers("ALL:@SECLEVEL=0")
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.options &= ~getattr(ssl, "OP_NO_TLSv1", 0)
    ctx.options &= ~getattr(ssl, "OP_NO_TLSv1_1", 0)
except Exception as e:
    flush("ctx warn %s" % e)
s = requests.Session()
s.verify = False
try:
    from requests.adapters import HTTPAdapter
    class A(HTTPAdapter):
        def init_poolmanager(self, *a, **k):
            k["ssl_context"] = ctx
            return super().init_poolmanager(*a, **k)
    s.mount("https://", A())
except Exception:
    pass

# try several login variants
for login in [
    ("/data/login", {"user": USER, "password": PW}),
    ("/cgi-bin/login", {"user": USER, "password": PW}),
]:
    try:
        r = s.post(f"https://{IP}{login[0]}", data=login[1], timeout=(20, 30))
        flush("LOGIN %s -> %s cookie=%s body=%s" % (login[0], r.status_code, dict(r.cookies), r.text[:120]))
    except Exception as e:
        flush("LOGIN %s ERR %s" % (login[0], e))

# try data pulls with whatever session we have
for ep in ["/data?get=sysDesc", "/data?get=health", "/data?get=thermal", "/data?get=power"]:
    try:
        r = s.get(f"https://{IP}{ep}", timeout=(20, 30))
        flush("GET %s -> %s  body=%s" % (ep, r.status_code, r.text[:200]))
    except Exception as e:
        flush("GET %s ERR %s" % (ep, e))
flush("DONE")
