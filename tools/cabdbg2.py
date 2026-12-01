import sys, struct, zlib
data = open('/tmp/catalog.cab','rb').read()
def u16(b,o): return struct.unpack_from('<H',b,o)[0]
def u32(b,o): return struct.unpack_from('<I',b,o)[0]
cbReserve = u16(data,36)
flags = u16(data,30)
print("flags",flags,"cbReserve",cbReserve)
kc = data.find(b'KC',60)
print("first KC at",kc, "context hex:", data[kc-12:kc+20].hex())

# candidate A: reserve before each block
for coff in [kc-8-cbReserve, kc-8, kc-cbReserve]:
    print("\n=== coffCabStart candidate",coff,"===")
    pos = coff
    # read first CFDATA
    p = pos + cbReserve
    if p+8 > len(data): print("too short"); continue
    csum=u32(data,p); cbData=u16(data,p+4); cbUncomp=u16(data,p+6)
    print("csum",csum,"cbData",cbData,"cbUncomp",cbUncomp)
    p+=8
    block = data[p:p+cbData]
    print("block[:8] hex:", block[:8].hex(), "first2:", block[:2])
    if block[:2]==b'KC':
        try:
            d=zlib.decompressobj(-15)
            out=d.decompress(block[2:])+d.flush()
            print("single-block inflate OK len",len(out), "head:", out[:80])
        except Exception as e:
            print("single-block inflate ERR:", e)
        # try whole-stream approach: from this block start (KC) to end
        try:
            d2=zlib.decompressobj(-15)
            # strip all 'KC' occurrences? just feed from after first KC
            stream = data[p+2:]  # everything after first KC
            out2=d2.decompress(stream)+d2.flush()
            print("whole-stream inflate len", len(out2), "head:", out2[:80])
        except Exception as e:
            print("whole-stream inflate ERR:", e)
