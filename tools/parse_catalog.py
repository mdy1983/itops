import sys, re
path = sys.argv[1]
txt = open(path, 'r', encoding='utf-16', errors='replace').read()
print("len", len(txt), flush=True)

# capture full path attributes that reference iDRAC LC firmware EXE
paths = re.findall(r'path="([^"]*iDRAC-with-Lifecycle-Controller_Firmware_[^"]*\.EXE)"', txt)
print("iDRAC LC firmware path hits:", len(paths), flush=True)

ver_re = re.compile(r'iDRAC-with-Lifecycle-Controller_Firmware_([A-Z0-9]+)_WN64_(\d+\.\d+\.\d+\.\d+)_A00\.EXE')
items = []
for p in paths:
    m = ver_re.search(p)
    if m:
        rel, ver = m.group(1), m.group(2)
        items.append((ver, rel, p))
    else:
        # some use WN32 or different suffix
        m2 = re.search(r'Firmware_([A-Z0-9]+)_WN\d+_(\d+\.\d+\.\d+\.\d+)', p)
        if m2:
            items.append((m2.group(2), m2.group(1), p))

def vkey(v):
    return tuple(int(x) for x in v.split('.'))

uniq = {}
for ver, rel, p in items:
    uniq.setdefault((ver, rel), p)
print("unique iDRAC firmware versions:", len(uniq), flush=True)
rows = sorted(uniq.items(), key=lambda kv: vkey(kv[0][0]), reverse=True)
for (ver, rel), p in rows[:15]:
    print("VER %-14s REL %-8s -> %s" % (ver, rel, p))
print("DONE", flush=True)
