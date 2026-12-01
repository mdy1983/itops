import sys, struct
data = open('/tmp/catalog.cab', 'rb').read()
print("size", len(data))
print("sig", data[:4])
def u16(b,o): return struct.unpack_from('<H',b,o)[0]
def u32(b,o): return struct.unpack_from('<I',b,o)[0]
for o in range(0, 64, 2):
    print("off %d: u16=%5d u32=%12d  hex=%s" % (o, u16(data,o), (u32(data,o) if o+4<=len(data) else -1), data[o:o+8].hex()))
# interpret as if no reserve: folder0 at 36
print("--- assume no reserve, folder0 at 36 ---")
print("coffCabStart", u32(data,36), "cCfData", u16(data,40), "typeCompress", u16(data,42))
print("--- assume reserve: cbReserve@36, hdrReserve@38 ---")
print("cbReserve", u16(data,36), "cbHeaderReserve", data[38], "then folder0 at", 36+2+1+data[38])
fo = 36+2+1+data[38]
print("folder0 coffCabStart", u32(data,fo), "cCfData", u16(data,fo+4), "typeCompress", u16(data,fo+6))
