"""Eski Word belgesi (.doc, Word 97-2003 ikili biçimi) okuma: parola durumu ve düz metin.

Biçim [MS-DOC] belirtimindedir. Belgenin metni "WordDocument" akışındadır; hangi baytın hangi karakter olduğunu
"Table" akışındaki parça tablosu (CLX / piece table) söyler. Burada yalnızca ana metin okunur (üst/alt bilgi, dipnot ve
metin kutuları dahil değildir) ve biçim yok sayılır; özetleme için düz metin yeter.

Parolalı belgeler ([decrypt]): Word'ün "parola ile aç" ayarının .doc'a yazdığı iki yöntem çözülür, ikisi de [MS-OFFCRYPTO]
belirtimindedir: RC4 (Office 97/2000 uyumlu, MD5, 40 bit) ve RC4 CryptoAPI (SHA-1, 40-128 bit). XOR gizleme ve Word 6/95
çözülemez. Her şey bellekte yapılır: ne parola ne çözülmüş içerik diske yazılır ve çözülmüş belge yeni bir OLE dosyası olarak
YENİDEN YAZILMAZ (bozuk bir dosyanın yazıcı kütüphanede çok uzun döngü / bellek patlaması başlatmasına yol açmasın diye);
yalnızca metnin okunduğu iki akış tutulur ([DecryptedDoc]).
"""
import hashlib
import io
import re
import struct

OLE_MAGIC = bytes.fromhex("D0CF11E0A1B11AE1")

# Karakter başına Word'ün kullandığı denetim karakterleri
_FIELD_BEGIN, _FIELD_SEP, _FIELD_END = "\x13", "\x14", "\x15"
_CELL_END = "\x07"

# Parça tablosundaki sıkıştırılmış (8 bit) metin windows-1252'dir.
_CP = "cp1252"

# Okunacak akışların ve metnin üst sınırları (bozuk dosyaya karşı)
_MAX_STREAM = 64 * 1024 * 1024
_MAX_CHARS = 20_000_000


class LegacyDocError(Exception):
    """Dosya okunamadı (bozuk ya da .doc değil)."""


class WrongPassword(Exception):
    """Verilen parola yanlış."""


class DecryptedDoc(bytes):
    """Parolası çözülmüş eski .doc. Gerçek bir dosya DEĞİLDİR (içeriği boştur): metnin okunduğu çözülmüş WordDocument ve
    Table akışlarını, [summarize.unlock] ile [summarize.extract] arasında bellekte taşır; hiçbir yere yazılmaz."""

    word_document: bytes
    table: bytes


def _u16(b: bytes, o: int) -> int:
    return struct.unpack_from("<H", b, o)[0]


def _u32(b: bytes, o: int) -> int:
    return struct.unpack_from("<I", b, o)[0]


def _word_stream(ole) -> bytes:
    if not ole.exists("WordDocument") or ole.get_type("WordDocument") != 2:
        raise LegacyDocError("WordDocument akışı yok")
    size = ole.get_size("WordDocument")
    if size > _MAX_STREAM or size < 0x100:
        raise LegacyDocError("WordDocument akışı geçersiz")
    wd = ole.openstream("WordDocument").read()
    if _u16(wd, 0) != 0xA5EC:
        raise LegacyDocError("Word imzası yok")
    return wd


def encryption(data: bytes) -> str | None:
    """Parolalı mı? None: şifresiz. "rc4": [decrypt]'in çözebildiği yöntemler (RC4 ve RC4 CryptoAPI; yöntemin ayrıntısı
    başlıkta olduğundan desteklenmeyen başlıklar [decrypt]'te anlaşılır). "unsupported": XOR gizleme ya da Word 6/95."""
    import olefile

    try:
        ole = olefile.OleFileIO(io.BytesIO(data))
        try:
            wd = _word_stream(ole)
        finally:
            ole.close()
        n_fib, flags = _u16(wd, 2), _u16(wd, 0x0A)
    except LegacyDocError:
        raise
    except (OSError, struct.error, IndexError, ValueError, TypeError, MemoryError):
        raise LegacyDocError("Word belgesi okunamadı") from None
    if not flags & 0x0100:
        return None
    if n_fib < 0xC1 or flags & 0x8000:
        return "unsupported"
    return "rc4"


def is_word_document(data: bytes) -> bool:
    """OLE kapsayıcıda "WordDocument" akışı var mı (eski .doc; şifreli .docx'te "EncryptedPackage" vardır)?"""
    import olefile

    try:
        ole = olefile.OleFileIO(io.BytesIO(data))
        try:
            return ole.exists("WordDocument")
        finally:
            ole.close()
    except (OSError, struct.error, TypeError, ValueError, IndexError, MemoryError):
        return False


def extract_text(data: bytes) -> str:
    """Şifresiz .doc'un ana metni (paragraf başına bir satır; tablo satırları " | " ile). [DecryptedDoc] da kabul edilir.
    Okunamazsa [LegacyDocError]."""
    import olefile

    try:
        if isinstance(data, DecryptedDoc):
            return _text(data.word_document, data.table)
        ole = olefile.OleFileIO(io.BytesIO(data))
        try:
            wd = _word_stream(ole)
            flags = _u16(wd, 0x0A)
            if flags & 0x0100:
                raise LegacyDocError("belge şifreli")
            if _u16(wd, 2) < 0xC1:
                return _text(wd, b"")
            table_name = "1Table" if flags & 0x0200 else "0Table"
            return _text(wd, _stream(ole, table_name))
        finally:
            ole.close()
    except LegacyDocError:
        raise
    except (OSError, struct.error, IndexError, ValueError, KeyError, TypeError, UnicodeError, MemoryError) as e:
        raise LegacyDocError(str(e)) from e


def _stream(ole, name: str) -> bytes:
    if not ole.exists(name) or ole.get_type(name) != 2 or ole.get_size(name) > _MAX_STREAM:
        raise LegacyDocError(f"{name} akışı yok")
    return ole.openstream(name).read()


def _text(wd: bytes, table: bytes) -> str:
    n_fib = _u16(wd, 2)
    if n_fib < 0xC1:  # Word 6/95: metin tek parça, windows-1252
        fc_min, fc_mac = _u32(wd, 0x18), _u32(wd, 0x1C)
        if not 0 < fc_min <= fc_mac <= len(wd):
            raise LegacyDocError("Word 6 metni bulunamadı")
        return _clean(wd[fc_min:fc_mac].decode(_CP, "replace"))

    csw = _u16(wd, 0x20)
    pos = 0x22 + csw * 2
    cslw = _u16(wd, pos)
    rg_lw = pos + 2
    ccp_text = struct.unpack_from("<i", wd, rg_lw + 12)[0]
    pos = rg_lw + cslw * 4
    pair_count = _u16(wd, pos)
    base = pos + 2
    clx_index = 33
    if ccp_text <= 0 or clx_index >= pair_count:
        raise LegacyDocError("metin yok")
    fc_clx, lcb_clx = _u32(wd, base + clx_index * 8), _u32(wd, base + clx_index * 8 + 4)
    if lcb_clx == 0 or fc_clx + lcb_clx > len(table):
        raise LegacyDocError("parça tablosu yok")

    chunks: list[str] = []
    total = 0
    for cp_start, cp_end, fc, compressed in _pieces(table[fc_clx : fc_clx + lcb_clx]):
        if cp_start >= ccp_text or total >= _MAX_CHARS:
            break
        count = min(cp_end, ccp_text) - cp_start
        if count <= 0:
            continue
        if compressed:
            start = fc // 2
            chunks.append(wd[start : start + count].decode(_CP, "replace"))
        else:
            chunks.append(wd[fc : fc + count * 2].decode("utf-16-le", "replace"))
        total += count
    return _clean("".join(chunks))


def _pieces(clx: bytes) -> list[tuple[int, int, int, bool]]:
    """CLX → [(cp başı, cp sonu, bayt konumu, sıkıştırılmış mı)]."""
    pos = 0
    while pos < len(clx):
        kind = clx[pos]
        if kind == 1:  # Prc: atla
            pos += 3 + _u16(clx, pos + 1)
        elif kind == 2:  # Pcdt
            size = _u32(clx, pos + 1)
            plc = clx[pos + 5 : pos + 5 + size]
            n = (size - 4) // 12
            if n <= 0 or size < 4 + 12 * n:
                raise LegacyDocError("parça tablosu bozuk")
            cps = [_u32(plc, 4 * i) for i in range(n + 1)]
            out = []
            for i in range(n):
                pcd = 4 * (n + 1) + 8 * i
                fc_raw = _u32(plc, pcd + 2)
                compressed = bool(fc_raw & 0x40000000)
                fc = fc_raw & 0x3FFFFFFF
                if cps[i + 1] < cps[i]:
                    raise LegacyDocError("parça tablosu bozuk")
                out.append((cps[i], cps[i + 1], fc, compressed))
            return out
        else:
            raise LegacyDocError("parça tablosu bozuk")
    raise LegacyDocError("parça tablosu yok")


def _clean(raw: str) -> str:
    """Word'ün denetim karakterlerini düz metne çevirir: alan kodları atılır (yalnızca sonuçları kalır), paragraf ve
    hücre sonları satır/ayraç olur, resim ve not işaretleri atılır."""
    out: list[str] = []
    fields: list[bool] = []  # her açık alan için: şu an komut bölümünde mi (metin atlanır)
    for ch in raw:
        if ch == _FIELD_BEGIN:
            fields.append(True)
            continue
        if ch == _FIELD_SEP:
            if fields:
                fields[-1] = False
            continue
        if ch == _FIELD_END:
            if fields:
                fields.pop()
            continue
        if any(fields):
            continue
        if ch == "\r":
            out.append("\n")
        elif ch == _CELL_END:
            out.append(_CELL_END)
        elif ch == "\x0b":
            out.append("\n")
        elif ch == "\x0c":
            out.append("\n\n")
        elif ch == "\t":
            out.append(" ")
        elif ch == "\x1e":
            out.append("-")
        elif ch in "\x01\x02\x03\x04\x05\x08\x1f":
            continue
        elif ch < " ":
            continue
        else:
            out.append(ch)
    text = "".join(out)
    # Tablo: her hücre "\x07" ile biter, satırın sonunda bir de satır sonu işareti ("\x07") olur; yani satır sonu
    # ardışık iki "\x07"dir (boş hücreler fazladan "\x07" ekler). Satırlar " | " ile ayrılmış hücrelerden oluşur.
    def row_marks(m: re.Match) -> str:
        k = len(m.group())
        return "\x00C" * (k - 2) + "\x00R\n" if k >= 2 else "\x00C"

    text = re.sub(_CELL_END + "+", row_marks, text)
    lines = []
    for line in text.split("\n"):
        if "\x00" in line:
            cells = line.replace("\x00R", "").split("\x00C")
            line = " | ".join(cell.strip() for cell in cells).strip(" |")
        lines.append(line)
    return "\n".join(lines)


# --- Parola çözme -----------------------------------------------------------------------------------------

_PLAIN_FIB_BYTES = 68  # FIB'in şifrelenmeyen ilk bölümü
_BLOCK = 512  # her 512 baytlık blok kendi anahtarıyla RC4'lenir; blok numarası akışın başından sayılır


def _rc4(key: bytes, data: bytes) -> bytes:
    try:
        from cryptography.hazmat.decrepit.ciphers.algorithms import ARC4
    except ImportError:  # eski cryptography
        from cryptography.hazmat.primitives.ciphers.algorithms import ARC4
    from cryptography.hazmat.primitives.ciphers import Cipher

    return Cipher(ARC4(key), mode=None).encryptor().update(data)


class _Scheme:
    """Bir şifreleme yöntemi: anahtar türetme ve parola doğrulama."""

    def __init__(self, salt: bytes, enc_verifier: bytes, enc_hash: bytes) -> None:
        self.salt, self.enc_verifier, self.enc_hash = salt, enc_verifier, enc_hash

    def key(self, password: bytes, block: int) -> bytes:
        raise NotImplementedError

    def digest(self, data: bytes) -> bytes:
        raise NotImplementedError

    def verify(self, password: bytes) -> bool:
        plain = _rc4(self.key(password, 0), self.enc_verifier + self.enc_hash)  # doğrulayıcı ve özeti tek RC4 akışındadır
        verifier, digest = plain[: len(self.enc_verifier)], plain[len(self.enc_verifier) :]
        return self.digest(verifier) == digest


class _Rc4Scheme(_Scheme):
    """Office 97/2000 uyumlu RC4: MD5 tabanlı, anahtar 16 bayt."""

    def key(self, password: bytes, block: int) -> bytes:
        h0 = hashlib.md5(password).digest()[:5]
        h1 = hashlib.md5((h0 + self.salt) * 16).digest()[:5]
        return hashlib.md5(h1 + struct.pack("<I", block)).digest()

    def digest(self, data: bytes) -> bytes:
        return hashlib.md5(data).digest()


class _CryptoApiScheme(_Scheme):
    """RC4 CryptoAPI: SHA-1 tabanlı; 40 bitlik anahtar 128 bite sıfırla tamamlanır."""

    def __init__(self, salt: bytes, key_bits: int, enc_verifier: bytes, enc_hash: bytes) -> None:
        super().__init__(salt, enc_verifier, enc_hash)
        self.key_bits = key_bits

    def key(self, password: bytes, block: int) -> bytes:
        h0 = hashlib.sha1(self.salt + password).digest()
        final = hashlib.sha1(h0 + struct.pack("<I", block)).digest()
        return final[:5] + b"\0" * 11 if self.key_bits == 40 else final[: self.key_bits // 8]

    def digest(self, data: bytes) -> bytes:
        return hashlib.sha1(data).digest()


def _parse_scheme(table: bytes, header_size: int) -> _Scheme:
    """Table akışının başındaki şifreleme başlığı. Desteklenmeyen/bozuk başlıkta [LegacyDocError]."""
    corrupt = LegacyDocError("şifreleme başlığı bozuk")
    unsupported = LegacyDocError("desteklenmeyen şifreleme yöntemi")
    if not 4 <= header_size <= len(table):
        raise corrupt
    major, minor = _u16(table, 0), _u16(table, 2)
    if (major, minor) == (1, 1):  # RC4: sürüm(4) + tuz(16) + şifreli doğrulayıcı(16) + şifreli özet(16)
        if header_size < 52:
            raise corrupt
        return _Rc4Scheme(table[4:20], table[20:36], table[36:52])
    if major in (2, 3, 4) and minor == 2:  # RC4 CryptoAPI
        limit = min(header_size, len(table))
        if limit < 12 + 32:
            raise corrupt
        flags, info_size = _u32(table, 4), _u32(table, 8)
        if info_size < 32 or 12 + info_size > limit:
            raise corrupt
        alg_id, key_bits = _u32(table, 12 + 8), _u32(table, 12 + 16) or 40
        # bayrak 0x04: CryptoAPI (şart), 0x20: AES. Yalnızca RC4 (algId 0 ya da 0x6801) desteklenir.
        if not flags & 0x04 or flags & 0x20 or alg_id not in (0, 0x6801):
            raise unsupported
        if key_bits not in (40, 56, 64, 80, 128):
            raise corrupt
        v = 12 + info_size  # doğrulayıcı
        if v + 60 > limit or _u32(table, v) != 16 or _u32(table, v + 36) != 20:
            raise corrupt
        return _CryptoApiScheme(table[v + 4 : v + 20], key_bits, table[v + 20 : v + 36], table[v + 40 : v + 60])
    raise unsupported


def _crypt(scheme: _Scheme, password: bytes, data: bytes, start: int) -> bytes:
    """[data]'nın [start] baytından sonrasını çözer; önceki baytlar (şifrelenmemiş başlık) aynen kalır."""
    out = bytearray(data)
    for block in range(start // _BLOCK, (len(data) + _BLOCK - 1) // _BLOCK):
        lo, hi = block * _BLOCK, min(len(data), (block + 1) * _BLOCK)
        # anahtar akışı bloğun başından ilerler; açık kalan baytlar için de tüketilir
        clear = _rc4(scheme.key(password, block), data[lo:hi])
        begin = max(lo, start)
        out[begin:hi] = clear[begin - lo :]
    return bytes(out)


def decrypt(data: bytes, password: str) -> DecryptedDoc:
    """Parolalı .doc'un şifresini çözer. Parola yanlışsa [WrongPassword], yöntem desteklenmiyorsa ya da dosya bozuksa
    [LegacyDocError]. Çözülmüş içerik yalnızca bellekte, [DecryptedDoc] içinde tutulur."""
    import olefile

    try:
        ole = olefile.OleFileIO(io.BytesIO(data))
        try:
            wd = _word_stream(ole)
            flags = _u16(wd, 0x0A)
            if not flags & 0x0100:
                raise LegacyDocError("belge şifreli değil")
            if _u16(wd, 2) < 0xC1 or flags & 0x8000:
                raise LegacyDocError("desteklenmeyen şifreleme yöntemi")
            table = _stream(ole, "1Table" if flags & 0x0200 else "0Table")
        finally:
            ole.close()
        header_size = _u32(wd, 0x0E)
        scheme = _parse_scheme(table, header_size)
        pw = password.encode("utf-16-le")
        if not scheme.verify(pw):
            raise WrongPassword
        clear = DecryptedDoc()
        clear.word_document = _clear_word_document(wd, scheme, pw)
        clear.table = _crypt(scheme, pw, table, header_size)
        return clear
    except (LegacyDocError, WrongPassword):
        raise
    except (OSError, struct.error, IndexError, ValueError, KeyError, TypeError, MemoryError) as e:
        raise LegacyDocError(str(e)) from e


def _clear_word_document(wd: bytes, scheme: _Scheme, pw: bytes) -> bytes:
    """Çözülmüş WordDocument akışı; şifreli/gizli bayrakları ve başlık boyutu temizlenir (normal bir belge gibi okunur)."""
    clear = bytearray(_crypt(scheme, pw, wd, _PLAIN_FIB_BYTES))
    flags = _u16(clear, 0x0A) & ~0x0100 & ~0x8000
    struct.pack_into("<H", clear, 0x0A, flags)
    struct.pack_into("<I", clear, 0x0E, 0)
    return bytes(clear)
