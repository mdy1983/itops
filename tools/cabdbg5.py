import sys, struct
data = open('/tmp/catalog.cab','rb').read()
def u16(b,o): return struct.unpack_from('<H',b,o)[0]
def u32(b,o): return struct.unpack_from('<I',b,o)[0]
kc_offs = []
i = 178800
while True:
    j = data.find(b'KC', i)
    if j < 0 or j > len(data)-10:
        break
    kc_offs.append(j)
    i = j + 1
print("num KC:", len(kc_offs))
print("first 25 KC offsets:", kc_offs[:25])
print("\nFor each KC, 8 bytes BEFORE (csum,cbData,cbUncomp):")
for k in kc_offs[:25]:
    pre = data[k-8:k]
    csum=u32(pre,0); cbData=u16(pre,4); cbUncomp=u16(pre,6)
    # expected next KC offset if this block's data is cbData and next has 20-reserve+8-header:
    gap = kc_offs[kc_offs.index(k)+1] - k if (kc_offs.index(k)+1)<len(kc_offs) else 0
    print("KC@%d csum=%d cbData=%d cbUncomp=%d gapToNextKC=%d" % (k, csum, cbData, cbUncomp, gap))
