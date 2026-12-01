"""大文件上传：分块 base64 经 ssh_exec 追加到远端，再解码。"""
import base64
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SSH_EXEC = os.path.join(HERE, "..", "tools", "ssh_exec.py")
PY = sys.executable
CHUNK = 5000


def sh(cmd, timeout=60):
    env = dict(os.environ)
    env["MSYS_NO_PATHCONV"] = "1"          # 防止 Git Bash 把 /opt/... 转成 Windows 路径
    p = subprocess.run([PY, SSH_EXEC, cmd, "--timeout", str(timeout)],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", env=env)
    out = (p.stdout or "") + (p.stderr or "")
    return out


def main():
    local, remote = sys.argv[1], sys.argv[2]
    data = open(local, "rb").read()
    b64 = base64.b64encode(data).decode()
    tmp = "/tmp/_put_%s.b64" % os.path.basename(remote)
    sh("rm -f %s" % tmp)
    n = 0
    for i in range(0, len(b64), CHUNK):
        piece = b64[i:i + CHUNK]
        out = sh("printf '%%s' '%s' >> %s" % (piece, tmp))
        n += 1
        if "Permission denied" in out or "Traceback" in out:
            print("CHUNK_FAIL at %d:\n%s" % (i, out[:400]))
            return 2
    out = sh("base64 -d %s > %s.dec" % (tmp, tmp))
    out += sh("cp %s.dec %s" % (tmp, remote))
    out += sh("rm -f %s %s.dec" % (tmp, tmp))
    out += sh("wc -c %s" % remote)
    print("chunks=%d" % n)
    print(out.strip()[:300])
    return 0 if "wc" in out else 1


if __name__ == "__main__":
    sys.exit(main())
