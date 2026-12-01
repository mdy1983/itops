import paramiko, time, sys

IP = "192.0.2.210"
USER, PW = "root", "YOUR_BMC_PASSWORD"

def flush(s):
    sys.stdout.write(s + "\n")
    sys.stdout.flush()

ssh = paramiko.SSHClient()
ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
ssh.connect(IP, username=USER, password=PW, look_for_keys=False,
            allow_agent=False, timeout=25, disabled_algorithms={},
            banner_timeout=30, auth_timeout=25)
flush("CONNECTED")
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
    s = out.decode("utf-8", "replace")
    flush("CMD[%s]:\n%s" % (cmd, s[:1000]))

for cmd in ["help", "getconfig -g idracinfo", "get iDRAC.Info", "version", "fwupdate -h"]:
    rac(cmd)

c.close()
ssh.close()
flush("DONE")
