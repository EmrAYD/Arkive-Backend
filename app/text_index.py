"""İçerik araması: dosyalardan düz metin çıkarır ve file_texts tablosuna yazar.

Arama PostgreSQL'in tam metin aramasıyla (full text search) yapılır: her dosyanın kelime listesi `words` sütununa
yazılır, PostgreSQL bundan `search_vector` (tsvector) sütununu kendisi üretir ve GIN dizinine koyar. Sorgu, dizinden
aranan kelimelerle başlayan sözcükleri bulur; metnin tamamını taramaz.
"""
import html
import io
import logging
import re
import unicodedata
import uuid
import zipfile
from datetime import datetime, timezone

from sqlalchemy import exists, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import legacy_doc, summarize
from app.config import settings
from app.models import File, FileText
from app.storage import Storage, StorageError

log = logging.getLogger(__name__)

INDEXED = "indexed"
EMPTY = "empty"
ENCRYPTED = "encrypted"
UNSUPPORTED = "unsupported"
TOO_LARGE = "too_large"
FAILED = "failed"

_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP_MAX_BYTES = 100 * 1024 * 1024

_WORD = re.compile(r"[^\W_]+")

WORD_MAX_CHARS = 100
"""Bundan uzun "kelimeler" (ör. base64 yığınları) aramaya alınmaz."""

WORDS_MAX_BYTES = 400_000
"""Bir dosyanın kelime listesinin en büyük boyutu (UTF-8). PostgreSQL'de bir tsvector 1 MB'ı geçemez."""


class Encrypted(Exception):
    """Dosya parolalı; içeriği okunamaz."""


_EXT_KINDS = {
    "pdf": {".pdf"},
    "word": {".doc", ".docx", ".docm", ".dot", ".dotx", ".dotm"},
    "odf": {".odt", ".ods", ".odp", ".ott", ".ots", ".otp"},
    "pptx": {".pptx", ".pptm", ".ppsx", ".ppsm", ".potx", ".potm", ".ppt", ".pps", ".pot"},
    "xlsx": {".xlsx", ".xlsm", ".xltx", ".xltm", ".xls", ".xlt"},
    "rtf": {".rtf"},
    "epub": {".epub"},
    "html": {".html", ".htm", ".xhtml"},
    "text": {
        ".txt", ".text", ".md", ".markdown", ".csv", ".tsv", ".json", ".xml", ".yaml", ".yml", ".ini", ".cfg",
        ".conf", ".log", ".sql", ".py", ".kt", ".kts", ".java", ".js", ".ts", ".jsx", ".tsx", ".c", ".h", ".cpp",
        ".hpp", ".cs", ".go", ".rs", ".rb", ".php", ".swift", ".sh", ".bat", ".ps1", ".tex", ".srt", ".vtt",
        ".properties", ".toml", ".gradle", ".css", ".scss", ".dart", ".lua", ".r", ".m", ".vue", ".svg",
    },
}

_MIME_KINDS = (
    ("pdf", ("application/pdf",)),
    ("word", ("application/msword", "application/vnd.openxmlformats-officedocument.wordprocessingml",
              "application/vnd.ms-word")),
    ("odf", ("application/vnd.oasis.opendocument.text", "application/vnd.oasis.opendocument.spreadsheet",
             "application/vnd.oasis.opendocument.presentation")),
    ("pptx", ("application/vnd.openxmlformats-officedocument.presentationml", "application/vnd.ms-powerpoint")),
    ("xlsx", ("application/vnd.openxmlformats-officedocument.spreadsheetml", "application/vnd.ms-excel")),
    ("rtf", ("application/rtf", "text/rtf")),
    ("epub", ("application/epub+zip",)),
    ("html", ("text/html", "application/xhtml+xml")),
    ("text", ("text/", "application/json", "application/xml", "application/yaml", "application/x-yaml",
              "application/javascript", "application/sql", "application/x-sh", "application/toml",
              "application/x-subrip")),
)


def kind_of(name: str, mime_type: str | None) -> str | None:
    """Dosyanın metin türü; içeriği aranamayacak bir dosyaysa None. Önce uzantıya, sonra türe bakılır."""
    dot = name.rfind(".")
    ext = name[dot:].lower() if dot > 0 else ""
    for kind, exts in _EXT_KINDS.items():
        if ext in exts:
            return kind
    mime = (mime_type or "").lower()
    for kind, prefixes in _MIME_KINDS:
        if any(mime.startswith(p) for p in prefixes):
            return kind
    return None


class _Folder(dict):
    def __missing__(self, code: int) -> str:
        ch = chr(code)
        if ch in "İIı":
            out = "i"
        else:
            low = ch.lower()
            if len(low) != 1:
                low = ch
            parts = unicodedata.normalize("NFKD", low)
            if len(parts) == 1:
                out = parts
            elif not unicodedata.combining(parts[0]) and all(unicodedata.combining(c) for c in parts[1:]):
                out = parts[0]
            else:
                out = low
        self[code] = out
        return out


_FOLD = _Folder()


def fold(text: str) -> str:
    """Aramaya uygun hali: küçük harf, Türkçe harfler ve aksanlar sade. Her harf tek harfe döner, uzunluk değişmez."""
    return text.translate(_FOLD)


_VARIANT_LIMIT = 0x30000
"""Sadeleştirme tablosunun tersi bu kod noktasına kadar çıkarılır (Latin, Yunan, Kiril, tam genişlikli ve matematik
harfleri dahil)."""

_variants: dict[str, str] | None = None


def _variant_table() -> dict[str, str]:
    """Sade harf -> sadeleşince o harfe dönen bütün harfler (kendisi dahil); ör. "i" -> "iIİıÌÍ...". İlk aramada bir kez
    çıkarılır."""
    global _variants
    if _variants is None:
        table: dict[str, list[str]] = {}
        for code in range(_VARIANT_LIMIT):
            if 0xD800 <= code <= 0xDFFF:
                continue
            ch = chr(code)
            folded = ch.translate(_FOLD)
            if folded != ch:
                table.setdefault(folded, []).append(ch)
        _variants = {plain: plain + "".join(chars) for plain, chars in table.items()}
    return _variants


def _regex_char(ch: str, in_class: bool) -> str:
    special = "\\]-[^" if in_class else "\\.^$|?*+()[]{}"
    return "\\" + ch if ch in special else ch


def pattern(word: str) -> str:
    """Sade [word]'ün metindeki her yazılışını bulan PostgreSQL düzenli ifadesi; ör. "isik" -> "[iIİı...][sSşŞ...]...".

    Metin sadeleştirilmeden aranabilsin diye her harf, sadeleşince o harfe dönen bütün harflerle eşleşir. Sadeleştirme
    harf başına olduğundan bulunan yer metindeki gerçek yerdir.
    """
    out: list[str] = []
    for ch in word:
        chars = _variant_table().get(ch, ch)
        if len(chars) == 1:
            out.append(_regex_char(ch, in_class=False))
        else:
            out.append("[" + "".join(_regex_char(c, in_class=True) for c in chars) + "]")
    return "".join(out)


def first_position(content: str, word: str) -> int:
    """Sade [word]'ün metinde bir sözcüğün başında ilk geçtiği yer (0'dan başlar); öyle yoksa ilk geçtiği yer, hiç
    yoksa -1. PostgreSQL'deki aramanın ([pattern]) Python karşılığıdır."""
    folded = fold(content)
    first = folded.find(word)
    start = first
    while start >= 0:
        if start == 0 or not folded[start - 1].isalnum():
            return start
        start = folded.find(word, start + 1)
    return first


def terms(query: str) -> list[str]:
    """Aranan kelimeler (sade halleriyle), en çok 8 tane. Harf ve rakam dışındaki işaretler kelimeleri ayırır."""
    out: list[str] = []
    for t in _WORD.findall(fold(query)):
        if t not in out:
            out.append(t)
    return out[:8]


def words_of(folded: str) -> str:
    """Sade metindeki kelimeler, her biri bir kez ve ilk geçtiği sırayla, boşlukla ayrılmış.

    Tam metin dizini bu listeden kurulur; kelimenin kaç kez geçtiği dizine girmez. Liste [WORDS_MAX_BYTES]'ı aşarsa
    sonraki kelimeler alınmaz.
    """
    seen: set[str] = set()
    out: list[str] = []
    size = 0
    for word in _WORD.findall(folded):
        if word in seen or len(word) > WORD_MAX_CHARS:
            continue
        size += len(word.encode("utf-8")) + 1
        if size > WORDS_MAX_BYTES:
            break
        seen.add(word)
        out.append(word)
    return " ".join(out)


def tsquery(words: list[str]) -> str:
    """PostgreSQL sorgusu: her kelimeyle başlayan bir sözcük bulunmalı ("rapor" -> "raporlar")."""
    return " & ".join(f"'{w}':*" for w in words)


def ranges(text: str, words: list[str], word_start: bool = False) -> list[list[int]]:
    """[text] içinde kelimelerin geçtiği yerler: [başlangıç, bitiş) çiftleri, sıralı ve çakışmasız.

    [word_start] ise yalnızca bir sözcüğün başında geçenler sayılır (içerik araması böyle eşleştirir).
    """
    folded = fold(text)
    found: list[tuple[int, int]] = []
    for w in words:
        start = folded.find(w)
        while start >= 0 and w:
            if not word_start or start == 0 or not (folded[start - 1].isalnum()):
                found.append((start, start + len(w)))
            start = folded.find(w, start + len(w))
    found.sort()
    merged: list[list[int]] = []
    for a, b in found:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1254"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


_SCRIPT_STYLE = re.compile(r"<(script|style)\b.*?</\1\s*>", re.S | re.I)
_COMMENT = re.compile(r"<!--.*?-->", re.S)
_BLOCK = re.compile(r"</?(p|div|br|li|ul|ol|h[1-6]|tr|table|section|article|header|footer|blockquote|pre|title)\b[^>]*>",
                    re.I)
_CELL = re.compile(r"</?(td|th)\b[^>]*>", re.I)
_TAG = re.compile(r"<[^>]*>")


def _html_text(markup: str) -> str:
    markup = _COMMENT.sub(" ", _SCRIPT_STYLE.sub(" ", markup))
    markup = _CELL.sub("\t", _BLOCK.sub("\n", markup))
    return html.unescape(_TAG.sub("", markup))


_OFFICE_SKIP = re.compile(r"<(w:instrText|w:delText)\b[^>]*>.*?</\1>", re.S)
_OFFICE_PARA = re.compile(r"</(w:p|a:p|text:p|text:h)>")
_OFFICE_BREAK = re.compile(r"<(w:br|w:cr|a:br|text:line-break)\b[^>]*/>")
_OFFICE_TAB = re.compile(r"<(w:tab|text:tab)\b[^>]*/>")
_OFFICE_SPACE = re.compile(r"<text:s\b[^>]*/>")
_OFFICE_CELL = re.compile(r"</(table:table-cell|w:tc)>")


def _office_xml_text(xml: str) -> str:
    xml = _OFFICE_SKIP.sub("", xml)
    xml = _OFFICE_PARA.sub("\n", xml)
    xml = _OFFICE_BREAK.sub("\n", xml)
    xml = _OFFICE_TAB.sub("\t", xml)
    xml = _OFFICE_SPACE.sub(" ", xml)
    xml = _OFFICE_CELL.sub("\t", xml)
    return html.unescape(_TAG.sub("", xml))


class _Zip:
    """Zip içinden dosya okur; açılmış içeriğin toplamı sınırı aşarsa durur (zip bombası)."""

    def __init__(self, data: bytes):
        if data.startswith(_OLE_MAGIC):
            raise Encrypted()
        self.zf = zipfile.ZipFile(io.BytesIO(data))
        self.names = self.zf.namelist()
        self.left = _ZIP_MAX_BYTES

    def read(self, name: str) -> str:
        if name not in self.names or self.left <= 0:
            return ""
        with self.zf.open(name) as f:
            raw = f.read(self.left + 1)
        self.left -= len(raw)
        if self.left < 0:
            raise ValueError("zip içeriği çok büyük")
        return raw.decode("utf-8", errors="replace")


def _numbered(names: list[str], pattern: str) -> list[str]:
    rx = re.compile(pattern)
    hits = [(int(m.group(1)), n) for n in names if (m := rx.fullmatch(n))]
    return [n for _, n in sorted(hits)]


def _docx_text(data: bytes) -> str:
    z = _Zip(data)
    parts = ["word/document.xml"]
    parts += _numbered(z.names, r"word/header(\d+)\.xml") + _numbered(z.names, r"word/footer(\d+)\.xml")
    parts += ["word/footnotes.xml", "word/endnotes.xml", "word/comments.xml"]
    return "\n".join(_office_xml_text(z.read(p)) for p in parts)


def _pptx_text(data: bytes) -> str:
    z = _Zip(data)
    parts = _numbered(z.names, r"ppt/slides/slide(\d+)\.xml") + _numbered(z.names, r"ppt/notesSlides/notesSlide(\d+)\.xml")
    return "\n".join(_office_xml_text(z.read(p)) for p in parts)


_XLSX_STRING = re.compile(r"<(si|is)\b[^>]*>(.*?)</\1>", re.S)
_XLSX_SHEET_NAME = re.compile(r"<sheet\b[^>]*\bname=\"([^\"]*)\"")


def _xlsx_text(data: bytes) -> str:
    z = _Zip(data)
    lines = [html.unescape(n) for n in _XLSX_SHEET_NAME.findall(z.read("xl/workbook.xml"))]
    for m in _XLSX_STRING.finditer(z.read("xl/sharedStrings.xml")):
        lines.append(html.unescape(_TAG.sub("", m.group(2))))
    for sheet in _numbered(z.names, r"xl/worksheets/sheet(\d+)\.xml"):
        for m in _XLSX_STRING.finditer(z.read(sheet)):
            if m.group(1) == "is":
                lines.append(html.unescape(_TAG.sub("", m.group(2))))
    return "\n".join(lines)


def _odf_text(data: bytes) -> str:
    z = _Zip(data)
    if "encryption-data" in z.read("META-INF/manifest.xml"):
        raise Encrypted()
    return _office_xml_text(z.read("content.xml"))


_EPUB_ROOTFILE = re.compile(r"<rootfile\b[^>]*\bfull-path=\"([^\"]+)\"")
_EPUB_ITEM = re.compile(r"<item\b[^>]*>")
_EPUB_ATTR = re.compile(r"\b(id|href|media-type)=\"([^\"]*)\"")
_EPUB_SPINE = re.compile(r"<itemref\b[^>]*\bidref=\"([^\"]+)\"")


def _epub_text(data: bytes) -> str:
    z = _Zip(data)
    order: list[str] = []
    m = _EPUB_ROOTFILE.search(z.read("META-INF/container.xml"))
    if m:
        opf_path = m.group(1)
        base = opf_path.rsplit("/", 1)[0] + "/" if "/" in opf_path else ""
        opf = z.read(opf_path)
        items = {}
        for tag in _EPUB_ITEM.findall(opf):
            attrs = dict(_EPUB_ATTR.findall(tag))
            if "id" in attrs and "href" in attrs:
                items[attrs["id"]] = base + attrs["href"]
        order = [items[i] for i in _EPUB_SPINE.findall(opf) if i in items]
    if not order:
        order = sorted(n for n in z.names if n.lower().endswith((".xhtml", ".html", ".htm")))
    return "\n".join(_html_text(z.read(n)) for n in order)


_RTF_SKIP = {
    "fonttbl", "colortbl", "stylesheet", "info", "pict", "object", "fldinst", "themedata", "colorschememapping",
    "datastore", "latentstyles", "rsidtbl", "listtable", "listoverridetable", "generator", "xmlnstbl", "mmathPr",
    "pgdsctbl", "filetbl", "revtbl", "header", "footer", "headerl", "headerr", "footerl", "footerr", "bkmkstart",
    "bkmkend", "xe", "tc", "nonshppict", "blipuid", "userprops", "operator", "author", "title", "company",
}
_RTF_CHARS = {
    "par": "\n", "line": "\n", "sect": "\n", "page": "\n", "row": "\n", "tab": "\t", "cell": "\t",
    "emdash": "—", "endash": "–", "bullet": "•", "lquote": "‘", "rquote": "’", "ldblquote": "“",
    "rdblquote": "”", "~": " ",
}
_RTF_TOKEN = re.compile(r"\\([a-zA-Z]+)(-?\d+)? ?|\\'([0-9a-fA-F]{2})|\\([^a-zA-Z])|([{}])|([^\\{}\r\n]+)|[\r\n]")


def _rtf_text(data: bytes) -> str:
    src = data.decode("latin-1")
    m = re.search(r"\\ansicpg(\d+)", src)
    codepage = f"cp{m.group(1)}" if m else "cp1252"
    out: list[str] = []
    pending = bytearray()
    stack: list[tuple[bool, int]] = []
    skip, uc, to_drop = False, 1, 0

    def flush():
        if pending:
            try:
                out.append(pending.decode(codepage, errors="replace"))
            except LookupError:
                out.append(pending.decode("cp1252", errors="replace"))
            pending.clear()

    for tok in _RTF_TOKEN.finditer(src):
        word, arg, hexbyte, symbol, brace, plain = tok.groups()
        if hexbyte is not None:
            if to_drop:
                to_drop -= 1
            elif not skip:
                pending.append(int(hexbyte, 16))
            continue
        flush()
        if brace == "{":
            stack.append((skip, uc))
        elif brace == "}":
            skip, uc = stack.pop() if stack else (False, 1)
        elif word is not None:
            if word in _RTF_SKIP:
                skip = True
            elif word == "uc":
                uc = int(arg or 1)
            elif word == "u":
                if not skip:
                    code = int(arg or 0)
                    out.append(chr(code + 65536 if code < 0 else code))
                to_drop = uc
            elif not skip and word in _RTF_CHARS:
                out.append(_RTF_CHARS[word])
        elif symbol is not None:
            if symbol == "*":
                skip = True
            elif not skip and symbol in ("\\", "{", "}"):
                out.append(symbol)
            elif not skip and symbol in _RTF_CHARS:
                out.append(_RTF_CHARS[symbol])
        elif plain is not None and not skip:
            if to_drop:
                drop = min(to_drop, len(plain))
                plain = plain[drop:]
                to_drop -= drop
            out.append(plain)
    flush()
    return "".join(out)


def _pdf_text(data: bytes, limit: int) -> str:
    import pymupdf

    doc = pymupdf.open(stream=data, filetype="pdf")
    try:
        if doc.needs_pass:
            raise Encrypted()
        pages: list[str] = []
        total = 0
        for page in doc:
            text = page.get_text()
            pages.append(text)
            total += len(text)
            if total > limit:
                break
        return "\n".join(pages)
    finally:
        doc.close()


def _word_text(data: bytes) -> str:
    if data.startswith(_OLE_MAGIC):
        if not legacy_doc.is_word_document(data):
            raise Encrypted()
        if legacy_doc.encryption(data) is not None:
            raise Encrypted()
        return legacy_doc.extract_text(data)
    return _docx_text(data)


def _office_unlocked(data: bytes, kind: str) -> bytes:
    """Parolalı Excel ve PowerPoint dosyaları aranamaz; Excel'in parolasız korumalı kitapları açılır."""
    if not data.startswith(_OLE_MAGIC):
        return data
    try:
        return summarize.unlock_office(data, kind)
    except summarize.SummaryError as e:
        if e.status_code == 423:
            raise Encrypted() from e
        raise


def _excel_search_text(data: bytes, limit: int) -> str:
    """Excel'in hücreleri (sayılar ve tarihler dahil), özetteki gibi; .xlsx okunamazsa yalnızca yazıları."""
    data = _office_unlocked(data, "xlsx")
    try:
        return summarize.excel_text(data, limit)
    except summarize.SummaryError:
        if not data.startswith(b"PK"):
            raise
        return _xlsx_text(data)


def _powerpoint_search_text(data: bytes) -> str:
    """Slayt yazıları ve konuşmacı notları, özetteki gibi; .pptx okunamazsa XML'deki yazılar."""
    data = _office_unlocked(data, "pptx")
    try:
        return summarize.powerpoint_text(data, labels=False)
    except summarize.SummaryError:
        if not data.startswith(b"PK"):
            raise
        return _pptx_text(data)


def extract_text(data: bytes, kind: str) -> str:
    """Dosyanın düz metni. Parolalıysa [Encrypted], okunamazsa başka bir hata atar."""
    limit = settings.search_max_chars
    if kind == "text":
        return _decode(data[: limit * 4])
    if kind == "html":
        return _html_text(_decode(data))
    if kind == "pdf":
        return _pdf_text(data, limit)
    if kind == "word":
        return _word_text(data)
    if kind == "odf":
        return _odf_text(data)
    if kind == "pptx":
        return _powerpoint_search_text(data)
    if kind == "xlsx":
        return _excel_search_text(data, limit)
    if kind == "rtf":
        return _rtf_text(data)
    if kind == "epub":
        return _epub_text(data)
    raise ValueError(kind)


_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def normalize(text: str) -> str:
    """Boşlukları sadeleştirir ve veritabanına yazılamayan karakterleri atar."""
    text = _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    text = re.sub(r"[ \t\u00a0]+", " ", text)
    text = re.sub(r" ?\n ?", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def index_file(db: Session, file: File, storage: Storage | None) -> str | None:
    """Dosyanın metnini çıkarır ve kaydeder; durumu döner. Depolamaya ulaşılamazsa None döner, sonra yeniden denenir."""
    kind = kind_of(file.name, file.mime_type)
    status, content, truncated = UNSUPPORTED, "", False
    if kind is not None:
        if file.size > settings.search_max_file_bytes:
            status = TOO_LARGE
        else:
            if storage is None:
                return None
            try:
                data = storage.read_object(file.storage_key, settings.search_max_file_bytes)
            except StorageError:
                return None
            except ValueError:
                status = TOO_LARGE
            else:
                try:
                    text = normalize(extract_text(data, kind))
                except Encrypted:
                    status = ENCRYPTED
                except Exception as e:  # noqa: BLE001
                    log.info("Metin çıkarılamadı (%s): %s", file.id, type(e).__name__)
                    status = FAILED
                else:
                    truncated = len(text) > settings.search_max_chars
                    content = text[: settings.search_max_chars]
                    status = INDEXED if content else EMPTY
    row = db.get(FileText, file.id) or FileText(file_id=file.id)
    row.content = content
    row.words = words_of(fold(content))
    if status == INDEXED and not row.words:
        status = EMPTY
    row.status = status
    row.truncated = truncated
    row.indexed_at = datetime.now(timezone.utc)
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    return status


def store_text(db: Session, file_id: uuid.UUID, text: str, truncated: bool) -> None:
    """Başka yolla çıkarılmış metni (ses kaydının yazıya dökülmüş hali) dosyanın arama metni yapar."""
    text = normalize(text)
    content = text[: settings.search_max_chars]
    row = db.get(FileText, file_id) or FileText(file_id=file_id)
    row.content = content
    row.words = words_of(fold(content))
    row.status = INDEXED if row.words else EMPTY
    row.truncated = truncated or len(text) > settings.search_max_chars
    row.indexed_at = datetime.now(timezone.utc)
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()  # dosya bu sırada silindi; özet yine de çıkarılır


def index_in_background(bind, file_id: uuid.UUID, storage: Storage | None) -> None:
    """Yüklemesi biten dosyayı kendi veritabanı oturumuyla dizinler; hata olursa sonra yeniden denenir."""
    try:
        with Session(bind=bind, autoflush=False, expire_on_commit=False) as db:
            file = db.get(File, file_id)
            if file is not None and file.status == "ready":
                index_file(db, file, storage)
    except Exception:  # noqa: BLE001
        log.exception("Dosya aramaya eklenemedi: %s", file_id)


def fill_missing_words(db: Session, limit: int) -> int:
    """Kelime listesi olmayan dizinlenmiş dosyalara (tam metin aramasından önce dizinlenenler) listeyi yazar.

    Metin zaten kayıtlı olduğu için dosya yeniden indirilmez. Metninde aranacak kelime olmayan dosya "boş" sayılır.
    """
    rows = db.scalars(
        select(FileText).where(FileText.status == INDEXED, FileText.words == "", FileText.content != "").limit(limit)
    ).all()
    for row in rows:
        row.words = words_of(fold(row.content))
        if not row.words:
            row.status = EMPTY
    if rows:
        db.commit()
    return len(rows)


def backfill(db: Session, storage: Storage | None, limit: int) -> int:
    """Henüz dizinlenmemiş hazır dosyalardan en çok [limit] tanesini dizinler; kaç dosya işlendiğini döner.

    Önce eski kayıtların eksik kelime listeleri tamamlanır; bunlar da sayıya eklenir.
    """
    budget = limit * 10
    filled = fill_missing_words(db, budget)
    if filled >= budget or storage is None:
        return filled
    pending = db.scalars(
        select(File)
        .where(
            File.status == "ready",
            ~exists().where(FileText.file_id == File.id),
        )
        .order_by(File.created_at.desc())
        .limit(limit)
    ).all()
    done = filled
    for file in pending:
        if index_file(db, file, storage) is not None:
            done += 1
    return done
