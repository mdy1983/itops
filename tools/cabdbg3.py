import sys, struct
data = open('/tmp/catalog.cab','rb').read()
def u16(b,o): return struct.unpack_from('<H',b,o)[0]
def u32(b,o): return struct.unpack_from('<I',b,o)[0]
cbReserve = u16(data,36)
kc = data.find(b'KC',60)
coff = kc - 8 - cbReserve
print("cbReserve",cbReserve,"kc",kc,"coff",coff)
print("hexdump from coff-4:")
for i in range(0, 800, 16):
    base = coff-4+i
    print("%8d: %s" % (base, data[base:base+16].hex()))
print("\n--- walk (reserve BEFORE header) ---")
pos = coff
for n in range(12):
    print("blk",n,"pos",pos,"hex",data[pos:pos+16].hex())
    p = pos + cbReserve
    if p+8>len(data): print("  eof"); break
    csum=u32(data,p); cbData=u16(data,p+4); cbUncomp=u16(data,p+6)
    print("   csum",csum,"cbData",cbData,"cbUncomp",cbUncomp,"afterHdr",data[p+8:p+12].hex())
    pos = p+8+cbData
