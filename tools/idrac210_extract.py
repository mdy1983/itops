import os, paramiko, time, sys

for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
    os.environ.pop(k, None)

MON_HOST = "192.0.2.200"
MON_USER = "root"
MON_PWD = os.environ["MON_PWD"]
TARGET = 121918360

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(MON_HOST, username=MON_USER, password=MON_PWD, timeout=15,
          banner_timeout=15, auth_timeout=15)

def run(cmd, t=180):
    _, o, e = c.exec_command(cmd, timeout=t)
    return o.read().decode(), e.read().decode()

# 1) wait for background DUP download to finish
print("waiting for /opt/fw/VWF72.exe to reach %d bytes..." % TARGET, flush=True)
for i in range(80):  # 80*15s = 20min max
    so, _ = run("stat -c%s /opt/fw/VWF72.exe 2>/dev/null")
    s = so.strip()
    if s.isdigit() and int(s) >= TARGET:
        print("DOWNLOAD COMPLETE size=%s" % s, flush=True)
        break
    print("  [%ds] size=%s" % (i * 15, s), flush=True)
    time.sleep(15)
else:
    print("TIMEOUT waiting for download", flush=True)
    sys.exit(1)

# 2) extract with 7zz
print("=== extracting DUP with 7zz ===", flush=True)
out, err = run("cd /opt/fw && ./7zz x -y VWF72.exe -o fwout 2>&1 | tail -25")
print(out, flush=True)
if err.strip():
    print("[7zz err]", err, flush=True)

# 3) find firmware payload
print("=== locating payload ===", flush=True)
out, _ = run("find /opt/fw/fwout -iname '*.d7' -o -iname '*.bin' -o -iname '*.hdr' -o -iname '*.rom' 2>/dev/null")
print("PAYLOAD CANDIDATES:\n" + out, flush=True)
out, _ = run("ls -la /opt/fw/fwout 2>/dev/null | head -40")
print("FWOUT TOP:\n" + out, flush=True)
out, _ = run("find /opt/fw/fwout -type f -exec ls -la {} \\; 2>/dev/null | sort -k5 -rn | head -20")
print("LARGEST FILES:\n" + out, flush=True)
c.close()
print("DONE", flush=True)
