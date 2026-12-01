import sys, struct, zlib
data = open('/tmp/catalog.cab','rb').read()
def u16(b,o): return struct.unpack_from('<H',b,o)[0]
def u32(b,o): return struct.unpack_from('<I',b,o)[0]
cbReserve = u16(data,36)
kc = data.find(b'KC',60)
coff = kc - 8 - cbReserve

def walk(strategy):
    comp = bytearray()
    pos = coff
    kchits = 0
    blocks = 0
    if strategy == 'B':
        pos = coff + cbReserve
    elif strategy == 'C':
        pos = coff
    while pos + 8 <= len(data):
        if strategy == 'A':
            pos += cbReserve
        if pos + 8 > len(data):
            break
        csum=u32(data,pos); cbData=u16(data,pos+4); cbUncomp=u16(data,pos+6)
        pos += 8
        if cbData==0 and cbUncomp==0:
            break
        if pos+cbData > len(data):
            break
        block = data[pos:pos+cbData]
        pos += cbData
        blocks += 1
        if block[:2]==b'KC':
            kchits += 1
            comp += block[2:]
        else:
            # pad? just stop counting
            comp += block
    ok=False; out=b''
    try:
        d=zlib.decompressobj(-15)
        out=d.decompress(bytes(comp))+d.flush()
        ok=True
    except Exception as e:
        out=str(e).encode()
    return blocks, kchits, ok, len(out)

for s in ['A','B','C']:
    b,k,ok,l = walk(s)
    print("strategy %s: blocks=%d kcHits=%d inflateOK=%s outLen=%d" % (s,b,k,ok,l))
