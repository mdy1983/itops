import os, paramiko, time

for k in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
    os.environ.pop(k, None)

MON_HOST = "192.0.2.200"
MON_USER = "root"
MON_PWD = os.environ["MON_PWD"]
LOCAL = r"C:\Users\YOUR_USER\AppData\Local\Temp\fw\VWF72.exe"
REMOTE = "/opt/fw/VWF72.exe"

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect(MON_HOST, username=MON_USER, password=MON_PWD, timeout=15,
          banner_timeout=15, auth_timeout=15)
sftp = c.open_sftp()
total = os.path.getsize(LOCAL)
print("local size %d" % total, flush=True)
last = 0
def cb(sent, tot):
    global last
    if sent - last >= 8 * 1024 * 1024 or sent == tot:
        print("  uploaded %d / %d (%.1f%%)" % (sent, tot, 100.0 * sent / tot), flush=True)
        last = sent
print("SFTP put -> %s ..." % REMOTE, flush=True)
t0 = time.time()
sftp.put(LOCAL, REMOTE, callback=cb)
dt = time.time() - t0
st = sftp.stat(REMOTE)
print("PUT DONE remote=%d match=%s elapsed=%.1fs" % (st.st_size, st.st_size == total, dt), flush=True)
sftp.close(); c.close()
print("UPLOAD COMPLETE", flush=True)
