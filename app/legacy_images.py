"""Eski Office (.doc, .xls, .ppt) dosyalarındaki resimleri çıkarır.

Üç biçim de resimleri OfficeArt BLIP kayıtları olarak saklar ([MS-ODRAW] 2.2.23-2.2.31): PowerPoint "Pictures"
akışında, Word "Data" akışında (yazının içindeki resimler) ve "WordDocument" akışında (yüzen resimler), Excel
"Workbook" akışında MSODRAWINGGROUP kayıtlarının içinde (8 KB'lık parçalara bölünmüş, CONTINUE kayıtlarıyla). JPEG, PNG,
TIFF ve DIB (BMP) resimlerle EMF ve WMF çizimleri okunur; Macintosh PICT çizimleri atlanır.
"""
import hashlib
import io
import struct
import zlib
from collections.abc import Iterator

from app import legacy_doc, legacy_ppt

_MAX_STREAM = 128 * 1024 * 1024
_MAX_METAFILE = 64 * 1024 * 1024

_JPEG, _PNG, _DIB, _TIFF, _EMF, _WMF = "jpeg", "png", "dib", "tiff", "emf", "wmf"
_BLIP_TYPES = {
    0xF01D: _JPEG, 0xF02A: _JPEG, 0xF01E: _PNG, 0xF01F: _DIB, 0xF029: _TIFF, 0xF01A: _EMF, 0xF01B: _WMF,
}
_INSTANCES = {
    _JPEG: {0x46A, 0x46B, 0x6E2, 0x6E3},
    _PNG: {0x6E0, 0x6E1},
    _DIB: {0x7A8, 0x7A9},
    _TIFF: {0x6E4, 0x6E5},
    _EMF: {0x3D4, 0x3D5},
    _WMF: {0x216, 0x217},
}
"""Her BLIP türünün geçerli recInstance değerleri; tek sayılar iki UID'li kayıttır."""
_METAFILES = {_EMF, _WMF}
_METAFILE_HEADER = 34
"""Çizim BLIP'lerinde UID'lerden sonra gelen OfficeArtMetafileHeader: açık boyut, sınır dikdörtgeni, EMU cinsinden
boyut, kayıtlı boyut, sıkıştırma (0 deflate, 0xFE yok) ve filtre."""
_EMU_PER_INCH = 914400
_PLACEABLE_KEY = 0x9AC6CDD7

_MAGIC = {
    _JPEG: (b"\xff\xd8\xff",),
    _PNG: (b"\x89PNG\r\n\x1a\n",),
    _TIFF: (b"II*\x00", b"MM\x00*"),
}
_DIB_HEADERS = {12, 40, 52, 56, 108, 124}

_BIFF_FILEPASS = 0x002F
_BIFF_CONTINUE = 0x003C
_BIFF_DRAWING_GROUP = 0x00EB


class LegacyImagesError(Exception):
    """Dosya okunamadı."""


class EncryptedLegacy(LegacyImagesError):
    """Dosya parolalı; resimler okunamaz."""


def _u16(b: bytes, o: int) -> int:
    return struct.unpack_from("<H", b, o)[0]


def _u32(b: bytes, o: int) -> int:
    return struct.unpack_from("<I", b, o)[0]


def _bmp(dib: bytes) -> bytes | None:
    """Başlıksız DIB'in önüne BMP dosya başlığı ekler; geçersizse None."""
    if len(dib) < 16:
        return None
    header = _u32(dib, 0)
    if header not in _DIB_HEADERS or len(dib) < header:
        return None
    if header == 12:
        bits = _u16(dib, 10)
        palette = (1 << bits) * 3 if bits <= 8 else 0
    else:
        bits, compression, used = _u16(dib, 14), _u32(dib, 16), _u32(dib, 32)
        colors = used or (1 << bits if bits <= 8 else 0)
        palette = colors * 4
        if header == 40 and compression in (3, 6):
            palette += 12 if compression == 3 else 16
    offset = 14 + header + palette
    if offset > 14 + len(dib):
        return None
    return b"BM" + struct.pack("<IHHI", 14 + len(dib), 0, 0, offset) + dib


def _inflate(data: bytes) -> bytes | None:
    for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
        try:
            out = zlib.decompressobj(wbits).decompress(data, _MAX_METAFILE + 1)
        except zlib.error:
            continue
        return out if len(out) <= _MAX_METAFILE else None
    return None


def _placeable(wmf: bytes, bounds: tuple[int, int, int, int], width_emu: int) -> bytes | None:
    """Office WMF'yi başlıksız saklar; Pillow'un tanıması için önüne Aldus "placeable" başlığı eklenir. Sınır
    dikdörtgeni kayıttan, inç başına birim de dikdörtgenin genişliği ile EMU cinsinden genişlikten bulunur."""
    if wmf[:2] not in (b"\x01\x00", b"\x02\x00") or wmf[2:4] != b"\x09\x00":
        return None
    left, top, right, bottom = bounds
    if right <= left or bottom <= top or not all(-0x8000 <= v <= 0x7FFF for v in bounds):
        return None
    inch = round((right - left) * _EMU_PER_INCH / width_emu) if width_emu > 0 else 1440
    head = struct.pack("<IH4hHI", _PLACEABLE_KEY, 0, left, top, right, bottom, min(max(inch, 1), 0xFFFF), 0)
    checksum = 0
    for (word,) in struct.iter_unpack("<H", head):
        checksum ^= word
    return head + struct.pack("<H", checksum) + wmf


def _metafile(kind: str, record: bytes) -> bytes | None:
    """Çizim BLIP'inin EMF ya da (başlık eklenmiş) WMF baytları; geçersizse None."""
    if len(record) <= _METAFILE_HEADER:
        return None
    left, top, right, bottom, width_emu, _ = struct.unpack_from("<4i2i", record, 4)
    saved, compression = _u32(record, 28), record[32]
    data = record[_METAFILE_HEADER : _METAFILE_HEADER + saved]
    if len(data) < saved:
        return None
    if compression == 0x00:
        data = _inflate(data)
    elif compression != 0xFE:
        return None
    if data is None:
        return None
    if kind == _EMF:
        return data if data[:4] == b"\x01\x00\x00\x00" and data[40:44] == b" EMF" else None
    return _placeable(data, (left, top, right, bottom), width_emu)


def blips(buf: bytes) -> Iterator[bytes]:
    """Tampondaki BLIP kayıtlarının resimleri (JPEG, PNG, TIFF, BMP, EMF ya da WMF baytları), tampondaki sırayla.

    Kayıt başlığı aranıp türü, recInstance değeri, uzunluğu ve resmin ilk baytları denetlenir; başka verinin içinde
    tesadüfen eşleşen baytlar böylece elenir. Bir resmin içine denk gelen eşleşmelere bakılmaz.
    """
    candidates: list[tuple[int, str]] = []
    for rtype, kind in _BLIP_TYPES.items():
        needle = struct.pack("<H", rtype)
        start = 2
        while (found := buf.find(needle, start)) != -1:
            candidates.append((found - 2, kind))
            start = found + 1
    candidates.sort()
    taken_until = 0
    for header, kind in candidates:
        if header < taken_until or header + 8 > len(buf):
            continue
        ver_inst, length = _u16(buf, header), _u32(buf, header + 4)
        instance = ver_inst >> 4
        if ver_inst & 0xF or instance not in _INSTANCES[kind]:
            continue
        body = header + 8
        uids = 32 if instance & 1 else 16
        skip = uids + 1
        if length <= skip or body + length > len(buf):
            continue
        image = buf[body + skip : body + length]
        if kind in _METAFILES:
            image = _metafile(kind, buf[body + uids : body + length])
            if image is None:
                continue
        elif kind == _DIB:
            image = _bmp(image)
            if image is None:
                continue
        elif not image.startswith(_MAGIC[kind]):
            continue
        taken_until = body + length
        yield image


def _drawing_group(workbook: bytes) -> bytes:
    """Excel çalışma kitabındaki MSODRAWINGGROUP kayıtlarını CONTINUE parçalarıyla birleştirir. Parolalıysa
    EncryptedLegacy atar."""
    parts: list[bytes] = []
    pos, grouping = 0, False
    while pos + 4 <= len(workbook):
        rtype, size = struct.unpack_from("<HH", workbook, pos)
        data = workbook[pos + 4 : pos + 4 + size]
        if rtype == _BIFF_FILEPASS:
            raise EncryptedLegacy("çalışma kitabı parolalı")
        if rtype == _BIFF_DRAWING_GROUP:
            parts.append(data)
            grouping = True
        elif rtype == _BIFF_CONTINUE and grouping:
            parts.append(data)
        else:
            grouping = False
        pos += 4 + size
    return b"".join(parts)


def _stream(ole, name: str) -> bytes:
    if not ole.exists(name) or ole.get_type(name) != 2:
        return b""
    if ole.get_size(name) > _MAX_STREAM:
        raise LegacyImagesError(f"{name} akışı çok büyük")
    return ole.openstream(name).read()


def _buffers(data: bytes, ole) -> list[bytes]:
    """Biçime göre resimlerin aranacağı akışlar; parolalı dosyada EncryptedLegacy atar."""
    if ole.exists("PowerPoint Document"):
        current_user = _stream(ole, "Current User") or None
        if ole.exists("EncryptedSummary") or legacy_ppt.is_encrypted(_stream(ole, "PowerPoint Document"), current_user):
            raise EncryptedLegacy("sunu parolalı")
        return [_stream(ole, "Pictures")]
    if ole.exists("WordDocument"):
        try:
            if legacy_doc.encryption(data) is not None:
                raise EncryptedLegacy("belge parolalı")
        except legacy_doc.LegacyDocError as e:
            raise LegacyImagesError("Word belgesi okunamadı") from e
        return [_stream(ole, name) for name in ("Data", "WordDocument")]
    for name in ("Workbook", "Book"):
        if ole.exists(name):
            return [_drawing_group(_stream(ole, name))]
    return []


def images(data: bytes) -> Iterator[bytes]:
    """Eski Office dosyasındaki resimler, her biri bir kez. Parolalıysa EncryptedLegacy, okunamazsa
    LegacyImagesError atar."""
    import olefile

    try:
        ole = olefile.OleFileIO(io.BytesIO(data))
        try:
            buffers = _buffers(data, ole)
        finally:
            ole.close()
    except LegacyImagesError:
        raise
    except (OSError, struct.error, IndexError, ValueError, TypeError, MemoryError) as e:
        raise LegacyImagesError("dosya açılamadı") from e
    seen: set[bytes] = set()
    for buf in buffers:
        for image in blips(buf):
            digest = hashlib.sha1(image, usedforsecurity=False).digest()
            if digest in seen:
                continue
            seen.add(digest)
            yield image
