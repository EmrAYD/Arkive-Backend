"""Eski PowerPoint (.ppt, PowerPoint 97-2003) dosyalarından slayt metinlerini ve konuşmacı notlarını okur ([MS-PPT])."""
import io
import re
import struct
from collections.abc import Iterator
from dataclasses import dataclass, field

_MAX_STREAM = 64 * 1024 * 1024
_MAX_DEPTH = 32

_DOCUMENT = 0x03E8
_SLIDE = 0x03EE
_SLIDE_ATOM = 0x03EF
_NOTES = 0x03F0
_SLIDE_PERSIST = 0x03F3
_MAIN_MASTER = 0x03F8
_DRAWING = 0x040C
_OUTLINE_TEXT_REF = 0x0F9E
_TEXT_HEADER = 0x0F9F
_TEXT_CHARS = 0x0FA0
_TEXT_BYTES = 0x0FA8
_SLIDE_LIST = 0x0FF0
_USER_EDIT = 0x0FF5
_CURRENT_USER = 0x0FF6
_PERSIST_DIRECTORY = 0x1772
_CLIENT_TEXTBOX = 0xF00D

_SLIDES, _NOTES_LIST = 0, 2
_NOTES_TEXT = 2

_CONTROL = re.compile(r"[\x00-\x08\x0c\x0e-\x1f]")


class LegacyPptError(Exception):
    """Sunu okunamadı."""


class EncryptedPpt(LegacyPptError):
    """Sunu parolalı; önce çözülmeli."""


@dataclass
class Slide:
    """Bir slaydın yazıları (sırayla) ve konuşmacı notu."""

    texts: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class _Record:
    version: int
    instance: int
    type: int
    body: int
    end: int


def _u32(b: bytes, o: int) -> int:
    return struct.unpack_from("<I", b, o)[0]


def _record_at(buf: bytes, offset: int, end: int | None = None) -> _Record:
    end = len(buf) if end is None else end
    if offset < 0 or offset + 8 > end:
        raise LegacyPptError("kayıt sınır dışında")
    head, rtype, length = struct.unpack_from("<HHI", buf, offset)
    body = offset + 8
    if body + length > end:
        raise LegacyPptError("kayıt sınır dışında")
    return _Record(head & 0x0F, head >> 4, rtype, body, body + length)


def _children(buf: bytes, parent: _Record) -> Iterator[_Record]:
    pos = parent.body
    while pos + 8 <= parent.end:
        rec = _record_at(buf, pos, parent.end)
        yield rec
        pos = rec.end


def _text(buf: bytes, rec: _Record) -> str:
    raw = buf[rec.body:rec.end]
    text = raw.decode("utf-16-le", errors="replace") if rec.type == _TEXT_CHARS else raw.decode("latin-1")
    text = text.replace("\r", "\n").replace("\x0b", "\n")
    return _CONTROL.sub("", text).strip()


def _persist_directory(doc: bytes, current_user: bytes | None) -> tuple[dict[int, int], int]:
    """Kalıcı nesnelerin akıştaki yerleri ve belge kapsayıcısının kimliği; son kaydedişteki hali."""
    offset = None
    if current_user and len(current_user) >= 20:
        rec = _record_at(current_user, 0)
        if rec.type == _CURRENT_USER and rec.end - rec.body >= 12:
            offset = _u32(current_user, rec.body + 8)
    if offset is None:
        raise LegacyPptError("Current User akışı yok")
    edits: list[tuple[int, int]] = []
    seen: set[int] = set()
    doc_ref = None
    while offset and offset not in seen and len(seen) < 10_000:
        seen.add(offset)
        rec = _record_at(doc, offset)
        if rec.type != _USER_EDIT or rec.end - rec.body < 28:
            raise LegacyPptError("UserEditAtom bozuk")
        last_edit, persist_offset, ref = struct.unpack_from("<III", doc, rec.body + 8)
        if doc_ref is None:
            doc_ref = ref
            if rec.end - rec.body >= 32 and _u32(doc, rec.body + 28):
                raise EncryptedPpt("sunu parolalı")
        edits.append((persist_offset, ref))
        offset = last_edit
    if doc_ref is None:
        raise LegacyPptError("UserEditAtom yok")
    persist: dict[int, int] = {}
    for persist_offset, _ in reversed(edits):
        rec = _record_at(doc, persist_offset)
        if rec.type != _PERSIST_DIRECTORY:
            raise LegacyPptError("PersistDirectoryAtom bozuk")
        pos = rec.body
        while pos + 4 <= rec.end:
            entry = _u32(doc, pos)
            first, count = entry & 0xFFFFF, entry >> 20
            if pos + 4 + 4 * count > rec.end:
                raise LegacyPptError("PersistDirectoryAtom bozuk")
            for k in range(count):
                persist[first + k] = _u32(doc, pos + 4 + 4 * k)
            pos += 4 + 4 * count
    return persist, doc_ref


def _container(doc: bytes, persist: dict[int, int], ref: int, rtype: int) -> _Record | None:
    offset = persist.get(ref)
    if offset is None:
        return None
    rec = _record_at(doc, offset)
    return rec if rec.type == rtype else None


def _drawing_texts(
    doc: bytes, rec: _Record, outline: list[str], used: set[int], depth: int = 0,
) -> list[tuple[int, str]]:
    """Çizimdeki metin kutularının yazıları (yazı türüyle); yer tutucuların yazısı slayt listesinden gelir."""
    out: list[tuple[int, str]] = []
    if depth > _MAX_DEPTH:
        return out
    for child in _children(doc, rec):
        if child.type == _CLIENT_TEXTBOX:
            text_type = -1
            for part in _children(doc, child):
                if part.type == _TEXT_HEADER and part.end - part.body >= 4:
                    text_type = _u32(doc, part.body)
                elif part.type in (_TEXT_CHARS, _TEXT_BYTES):
                    out.append((text_type, _text(doc, part)))
                elif part.type == _OUTLINE_TEXT_REF and part.end - part.body >= 4:
                    index = _u32(doc, part.body)
                    if index < len(outline):
                        used.add(index)
                        out.append((text_type, outline[index]))
        elif child.version == 0x0F:
            out.extend(_drawing_texts(doc, child, outline, used, depth + 1))
    return out


def _slide_list(doc: bytes, document: _Record, instance: int) -> list[tuple[int, int, list[str]]]:
    """Slayt listesi: (kalıcı nesne kimliği, slayt kimliği, yer tutucu yazıları), sunudaki sırayla."""
    out: list[tuple[int, int, list[str]]] = []
    for rec in _children(doc, document):
        if rec.type != _SLIDE_LIST or rec.instance != instance:
            continue
        for child in _children(doc, rec):
            if child.type == _SLIDE_PERSIST and child.end - child.body >= 16:
                persist_ref, _, _, slide_id = struct.unpack_from("<IIiI", doc, child.body)
                out.append((persist_ref, slide_id, []))
            elif child.type in (_TEXT_CHARS, _TEXT_BYTES) and out:
                out[-1][2].append(_text(doc, child))
    return out


def _useful(text: str) -> bool:
    """Boş ve yalnızca alan işaretinden ("*": slayt numarası, tarih) oluşan yazılar atlanır."""
    return bool(text) and text != "*"


def _slides(doc: bytes, current_user: bytes | None) -> list[Slide]:
    persist, doc_ref = _persist_directory(doc, current_user)
    document = _container(doc, persist, doc_ref, _DOCUMENT)
    if document is None:
        raise LegacyPptError("belge kapsayıcısı yok")
    notes_by_id = {slide_id: ref for ref, slide_id, _ in _slide_list(doc, document, _NOTES_LIST)}
    slides: list[Slide] = []
    for ref, _, outline in _slide_list(doc, document, _SLIDES):
        slide = Slide()
        used: set[int] = set()
        container = _container(doc, persist, ref, _SLIDE)
        notes_ref = None
        if container is not None:
            for child in _children(doc, container):
                if child.type == _SLIDE_ATOM and child.end - child.body >= 20:
                    notes_ref = notes_by_id.get(_u32(doc, child.body + 16))
                elif child.type == _DRAWING:
                    slide.texts.extend(t for _, t in _drawing_texts(doc, child, outline, used) if _useful(t))
        slide.texts.extend(t for i, t in enumerate(outline) if i not in used and _useful(t))
        notes = _container(doc, persist, notes_ref, _NOTES) if notes_ref is not None else None
        if notes is not None:
            for child in _children(doc, notes):
                if child.type == _DRAWING:
                    texts = _drawing_texts(doc, child, [], set())
                    slide.notes.extend(t for kind, t in texts if kind == _NOTES_TEXT and _useful(t))
        slides.append(slide)
    return slides


def _scan(doc: bytes) -> list[Slide]:
    """Yapı okunamazsa yedek yol: akıştaki bütün yazılar sırayla, ana slayt (şablon) yazıları hariç."""
    texts: list[str] = []

    def walk(start: int, end: int, depth: int) -> None:
        pos = start
        while pos + 8 <= end:
            try:
                rec = _record_at(doc, pos, end)
            except LegacyPptError:
                return
            if rec.type in (_TEXT_CHARS, _TEXT_BYTES):
                text = _text(doc, rec)
                if _useful(text):
                    texts.append(text)
            elif rec.version == 0x0F and rec.type != _MAIN_MASTER and depth < _MAX_DEPTH:
                if not (rec.type == _SLIDE_LIST and rec.instance == 1):
                    walk(rec.body, rec.end, depth + 1)
            pos = rec.end

    walk(0, len(doc), 0)
    return [Slide(texts=texts)] if texts else []


def is_encrypted(doc: bytes, current_user: bytes | None) -> bool:
    """"PowerPoint Document" akışına göre sunu parolalı mı (son kaydedişin UserEditAtom'unda şifreleme oturumu var
    mı). Yapı okunamazsa False döner."""
    try:
        _persist_directory(doc, current_user)
    except EncryptedPpt:
        return True
    except (LegacyPptError, struct.error, IndexError, ValueError):
        return False
    return False


def read_slides(data: bytes) -> list[Slide]:
    """Slaytları sunudaki sırayla okur. Parolalıysa [EncryptedPpt], okunamazsa [LegacyPptError] atar."""
    import olefile

    try:
        ole = olefile.OleFileIO(io.BytesIO(data))
        try:
            if not ole.exists("PowerPoint Document") or ole.get_size("PowerPoint Document") > _MAX_STREAM:
                raise LegacyPptError("PowerPoint Document akışı yok")
            doc = ole.openstream("PowerPoint Document").read()
            current_user = ole.openstream("Current User").read() if ole.exists("Current User") else None
        finally:
            ole.close()
    except LegacyPptError:
        raise
    except (OSError, struct.error, IndexError, ValueError, TypeError, MemoryError) as e:
        raise LegacyPptError("sunu açılamadı") from e
    try:
        slides = _slides(doc, current_user)
    except EncryptedPpt:
        raise
    except (LegacyPptError, struct.error, IndexError, ValueError):
        slides = []
    if any(s.texts or s.notes for s in slides):
        return slides
    return _scan(doc)
