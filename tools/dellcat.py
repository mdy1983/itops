import urllib.request, ssl, sys, re, zlib, struct

ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE
url = "https://downloads.dell.com/catalog/catalog.cab"
print("downloading catalog.cab ...", flush=True)
data = urllib.request.urlopen(url, context=ctx, timeout=180).read()
open('/tmp/catalog.cab', 'wb').write(data)
print("catalog.cab size =", len(data), flush=True)

def u16(b, o): return struct.unpack_from('<H', b, o)[0]
def u32(b, o): return struct.unpack_from('<I', b, o)[0]

flags = u16(data, 30)
cbReserve = u16(data, 36)
print("flags=0x%04x cbReserve=%d" % (flags, cbReserve), flush=True)

kc = data.find(b'KC', 60)
coffCabStart = kc - 8 - cbReserve
print("coffCabStart =", coffCabStart, flush=True)

# walk CFDATA, accumulate raw deflate streams (strip 2-byte KC per block)
comp = bytearray()
pos = coffCabStart
bad = 0
guard = 0
while guard < 500000:
    guard += 1
    if pos + 8 > len(data):
        break
    pos += cbReserve
    if pos + 8 > len(data):
        break
    csum = u32(data, pos)
    cbData = u16(data, pos + 4)
    cbUncomp = u16(data, pos + 6)
    pos += 8
    if cbData == 0 and cbUncomp == 0:
        break
    if pos + cbData > len(data):
        break
    block = data[pos:pos + cbData]
    pos += cbData
    if block[:2] == b'KC':
        comp += block[2:]
    else:
        bad += 1
        if bad > 5:
            break
        # try without expecting KC
        comp += block

print("accumulated deflate bytes:", len(comp), "bad_blocks:", bad, flush=True)
try:
    d = zlib.decompressobj(-15)
    xml_bytes = d.decompress(bytes(comp)) + d.flush()
    xml_text = xml_bytes.decode('utf-8', 'replace')
    print("decompressed XML bytes:", len(xml_text), flush=True)
except Exception as e:
    print("final inflate ERR:", e, flush=True)
    xml_text = ""

if '<Component' not in xml_text:
    print("XML not found; head:", xml_text[:200], flush=True)
    sys.exit(1)

comps = xml_text.split('<Component')
hits = []
for c in comps:
    if 'iDRAC' in c and ('PowerEdge R730' in c or 'R730' in c):
        name = re.search(r'<Name>([^<]+)</Name>', c)
        ver = re.search(r'<DellVersion>([^<]+)</DellVersion>', c)
        rel = re.search(r'<ReleaseID>([^<]+)</ReleaseID>', c)
        path = re.search(r'<Path>([^<]+)</Path>', c)
        hits.append((name.group(1) if name else '?',
                     ver.group(1) if ver else '?',
                     rel.group(1) if rel else '?',
                     path.group(1) if path else '?'))
print("==== iDRAC R730 firmware candidates:", len(hits), "====", flush=True)
seen = set()
for h in hits:
    key = (h[0], h[1], h[3])
    if key in seen:
        continue
    seen.add(key)
    print("NAME:", h[0])
    print("  VER:", h[1], " REL:", h[2])
    print("  PATH:", h[3])
print("DONE", flush=True)
