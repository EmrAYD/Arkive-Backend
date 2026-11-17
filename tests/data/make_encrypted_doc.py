"""Test verisi üretir: düz bir Word 97-2003 .doc dosyasından parolalı .doc (Word'ün yazdığı biçimde).

    python make_encrypted_doc.py girdi.doc cikti.doc PAROLA rc4            # RC4, Office 97/2000 uyumlu (MD5)
    python make_encrypted_doc.py girdi.doc cikti.doc PAROLA capi 128       # RC4 CryptoAPI (SHA-1), 40 ya da 128 bit

Girdi, tablo akışı "1Table" olan bir .doc olmalıdır (LibreOffice'in kaydettiği gibi). Şifreleme başlığı Table akışının
başına eklenir, FIB'deki tüm Table konumları buna göre kaydırılır; akışlar 512 baytlık bloklar halinde RC4'lenir.
Üretilen dosyalar msoffcrypto ve LibreOffice ile (doğru parolayla açılır, yanlışla açılmaz) doğrulanmıştır.
Yalnızca test içindir."""
import hashlib, os, struct, sys
import olefile

def rc4(key, data):
    s = list(range(256)); j = 0
    for i in range(256):
        j = (j + s[i] + key[i % len(key)]) & 255
        s[i], s[j] = s[j], s[i]
    i = j = 0; out = bytearray()
    for b in data:
        i = (i + 1) & 255; j = (j + s[i]) & 255
        s[i], s[j] = s[j], s[i]
        out.append(b ^ s[(s[i] + s[j]) & 255])
    return bytes(out)

def key_rc4(pw, salt, block):
    h0 = hashlib.md5(pw.encode('utf-16-le')).digest()[:5]
    h1 = hashlib.md5((h0 + salt) * 16).digest()[:5]
    return hashlib.md5(h1 + struct.pack('<I', block)).digest()

def key_capi(pw, salt, bits, block):
    h0 = hashlib.sha1(salt + pw.encode('utf-16-le')).digest()
    hf = hashlib.sha1(h0 + struct.pack('<I', block)).digest()
    return hf[:5] + b'\0' * 11 if bits == 40 else hf[:bits // 8]

def crypt(keyfn, data, start):
    out = bytearray(data)
    for blk in range(0, (len(data) + 511) // 512):
        lo, hi = blk * 512, min(len(data), blk * 512 + 512)
        ks = rc4(keyfn(blk), bytes(hi - lo))
        for i in range(lo, hi):
            if i >= start:
                out[i] = data[i] ^ ks[i - lo]
    return bytes(out)

def build_header(scheme, pw, salt, verifier, bits):
    if scheme == 'rc4':
        kf = lambda b: key_rc4(pw, salt, b)
        enc = rc4(kf(0), verifier + hashlib.md5(verifier).digest())
        return struct.pack('<HH', 1, 1) + salt + enc[:16] + enc[16:32], kf
    kf = lambda b: key_capi(pw, salt, bits, b)
    csp = ('Microsoft Enhanced Cryptographic Provider v1.0' if bits > 40 else 'Microsoft Base Cryptographic Provider v1.0')
    csp = csp.encode('utf-16-le') + b'\0\0'
    info = struct.pack('<IIIIIIII', 4, 0, 0x6801, 0x8004, bits, 1, 0, 0) + csp
    plain = verifier + hashlib.sha1(verifier).digest()
    enc = rc4(kf(0), plain)
    hdr = struct.pack('<HH', 3, 2) + struct.pack('<II', 4, len(info)) + info
    hdr += struct.pack('<I', 16) + salt + enc[:16] + struct.pack('<I', 20) + enc[16:36]
    return hdr, kf

def patch_fib_offsets(wd, delta):
    wd = bytearray(wd)
    csw = struct.unpack_from('<H', wd, 0x20)[0]
    p = 0x22 + csw * 2
    cslw = struct.unpack_from('<H', wd, p)[0]; p += 2 + cslw * 4
    cb = struct.unpack_from('<H', wd, p)[0]; p += 2
    for n in range(cb):
        fc, lcb = struct.unpack_from('<II', wd, p + n * 8)
        if lcb:
            struct.pack_into('<I', wd, p + n * 8, fc + delta)
    return bytes(wd)

# ---- en küçük CFB (v3, 512 bayt sektör) yazıcısı ----
def write_cfb(streams, path):
    SEC, MINI, CUT = 512, 64, 4096
    ENDOFCHAIN, FREE, FATSECT = 0xFFFFFFFE, 0xFFFFFFFF, 0xFFFFFFFD
    small = {n: d for n, d in streams.items() if len(d) < CUT}
    big = {n: d for n, d in streams.items() if len(d) >= CUT}
    # mini akış
    mini_data = bytearray(); mini_fat = []; mini_start = {}
    for n, d in small.items():
        mini_start[n] = len(mini_data) // MINI
        cnt = (len(d) + MINI - 1) // MINI
        for k in range(cnt): mini_fat.append(len(mini_fat) + 1 if k < cnt - 1 else ENDOFCHAIN)
        mini_data += d + b'\0' * (cnt * MINI - len(d))
    nodes = list(streams.keys())
    dir_entries = 1 + len(nodes)
    dir_secs = (dir_entries + 3) // 4
    minifat_secs = (len(mini_fat) * 4 + SEC - 1) // SEC
    mini_secs = (len(mini_data) + SEC - 1) // SEC
    big_secs = {n: (len(d) + SEC - 1) // SEC for n, d in big.items()}
    payload = dir_secs + minifat_secs + mini_secs + sum(big_secs.values())
    fat_secs = 1
    while fat_secs * 128 < payload + fat_secs: fat_secs += 1
    total = fat_secs + payload
    fat = [FREE] * (fat_secs * 128)
    sector = 0
    for _ in range(fat_secs): fat[sector] = FATSECT; sector += 1
    def chain(count):
        nonlocal sector
        first = sector
        for k in range(count):
            fat[sector] = sector + 1 if k < count - 1 else ENDOFCHAIN; sector += 1
        return first if count else ENDOFCHAIN
    dir_first = chain(dir_secs)
    minifat_first = chain(minifat_secs)
    mini_first = chain(mini_secs)
    big_first = {n: chain(c) for n, c in big_secs.items()}
    # dizin
    def pack_entry(name, typ, color, left, right, child, start, size):
        nm = (name.encode('utf-16-le') + b'\0\0') if name else b''
        b = bytearray(128)
        b[0:len(nm)] = nm
        struct.pack_into('<H', b, 0x40, len(nm)); b[0x42] = typ; b[0x43] = color
        struct.pack_into('<III', b, 0x44, left, right, child)
        struct.pack_into('<I', b, 0x74, start)
        struct.pack_into('<I', b, 0x78, size & 0xFFFFFFFF)
        return bytes(b)
    order = sorted(range(len(nodes)), key=lambda i: (len(nodes[i]), nodes[i].upper()))
    NOSTREAM = 0xFFFFFFFF
    left = {i: NOSTREAM for i in range(len(nodes))}; right = dict(left)
    def build(lo, hi):
        if lo >= hi: return NOSTREAM
        mid = (lo + hi) // 2
        i = order[mid]
        left[i] = build(lo, mid); right[i] = build(mid + 1, hi)
        return i + 1  # dizin dizini (kök 0)
    root_child = build(0, len(order))
    ents = [pack_entry('Root Entry', 5, 1, NOSTREAM, NOSTREAM, root_child, mini_first if mini_secs else ENDOFCHAIN, len(mini_data))]
    for i, n in enumerate(nodes):
        d = streams[n]
        start = mini_start[n] if n in small else big_first[n]
        ents.append(pack_entry(n, 2, 1, left[i] if left[i] == NOSTREAM else left[i], right[i], NOSTREAM, start, len(d)))
    while len(ents) % 4: ents.append(b'\0' * 128)
    hdr = bytearray(512)
    hdr[0:8] = bytes.fromhex('D0CF11E0A1B11AE1')
    struct.pack_into('<HHHHH', hdr, 0x18, 0x3E, 3, 0xFFFE, 9, 6)
    struct.pack_into('<I', hdr, 0x2C, fat_secs)
    struct.pack_into('<I', hdr, 0x30, dir_first)
    struct.pack_into('<I', hdr, 0x38, CUT)
    struct.pack_into('<I', hdr, 0x3C, minifat_first); struct.pack_into('<I', hdr, 0x40, minifat_secs)
    struct.pack_into('<I', hdr, 0x44, ENDOFCHAIN); struct.pack_into('<I', hdr, 0x48, 0)
    for k in range(109): struct.pack_into('<I', hdr, 0x4C + 4 * k, k if k < fat_secs else FREE)
    out = bytearray(hdr)
    for v in fat: out += struct.pack('<I', v)
    for e in ents: out += e
    mf = b''.join(struct.pack('<I', v) for v in mini_fat)
    out += mf.ljust(minifat_secs * SEC, b'\xff')
    out += bytes(mini_data).ljust(mini_secs * SEC, b'\0')
    for n, d in big.items(): out += d.ljust(big_secs[n] * SEC, b'\0')
    open(path, 'wb').write(out)

def main(src, dst, pw, scheme, bits=40):
    ole = olefile.OleFileIO(src)
    wd = bytearray(ole.openstream('WordDocument').read())
    flags = struct.unpack_from('<H', wd, 0x0A)[0]
    assert flags & 0x200, '1Table bekleniyor'
    table = ole.openstream('1Table').read()
    data = ole.openstream('Data').read() if ole.exists('Data') else None
    salt, verifier = os.urandom(16), os.urandom(16)
    hdr, kf = build_header(scheme, pw, salt, verifier, bits)
    delta = len(hdr)
    wd = bytearray(patch_fib_offsets(bytes(wd), delta))
    struct.pack_into('<H', wd, 0x0A, flags | 0x0100)
    struct.pack_into('<I', wd, 0x0E, delta)
    new_table = hdr + table
    streams = {
        'WordDocument': crypt(kf, bytes(wd), 68),
        '1Table': crypt(kf, new_table, delta),
    }
    if data is not None:
        streams['Data'] = crypt(kf, data, 0)
    write_cfb(streams, dst)

if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5]) if len(sys.argv) > 5 else 40)
