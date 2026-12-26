"""Görsel arama: dosyalardaki görselleri vektöre çevirir ve file_vectors tablosuna yazar.

Resim dosyaları, resimli PDF sayfaları, Office (eski .doc / .xls / .ppt dahil), ODF ve EPUB belgelerindeki resimler ve
video kareleri EmbeddingGemma 2 ile 768 boyutlu vektörlere çevrilir. Model metni de aynı uzaya çevirdiği için "köpek"
gibi bir sorgunun vektörü, köpek görünen parçaların vektörlerine yakın düşer. Model büyük olduğu için bu iş isteğe
bağlıdır (VISUAL_INDEX_ENABLED) ve arka planda, dosya dosya yapılır. Her dosya bir kez işlenir; vektöre çevrilecek bir
şey bulunmazsa durumu tek bir satırla kaydedilir.

Resimler Pillow ile açılır (JPEG, PNG, GIF, WebP, BMP, TIFF, AVIF, JPEG 2000, ICO, TGA, PSD ve diğerleri); HEIC / HEIF
için pillow-heif, JPEG XL için pillow-jxl-plugin, SVG / SVGZ için resvg-py, fotoğraf makinesi ham dosyaları (DNG, CR2,
NEF, ARW...) için rawpy kullanılır. EMF / WMF çizimlerini Pillow yalnızca Windows'ta çizebilir. Hareketli resimlerden
(GIF, APNG, WebP, AVIF) video gibi aralıklarla kare, çok sayfalı TIFF'lerden her sayfa alınır.
"""
import asyncio
import bisect
import contextlib
import io
import logging
import re
import threading
import zipfile
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy import delete, exists, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import legacy_images
from app.config import settings
from app.models import VECTOR_DIMENSIONS, File, FileVector
from app.storage import Storage, StorageError

log = logging.getLogger(__name__)

IMAGE = "image"
PAGE = "page"
EMBEDDED = "embedded"
FRAME = "frame"

EMPTY = "empty"
TOO_LARGE = "too_large"
ENCRYPTED = "encrypted"
UNSUPPORTED = "unsupported"
FAILED = "failed"

INDEXED = "indexed"
"""index_file'ın dönüşü: en az bir parça vektöre çevrildi."""

_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

MEMBER_MAX_BYTES = 50 * 1024 * 1024
"""Belgenin içindeki bundan büyük resimler atlanır."""

MIN_SIDE = 64
MIN_PIXELS = 128 * 128
"""Belgedeki bundan küçük resimler (simge, madde işareti, çizgi) atlanır."""

PAGE_PICTURE_SHARE = 0.05
"""PDF sayfası, üzerindeki resimler sayfanın en az bu kadarını kaplıyorsa vektöre çevrilir."""

MAX_RENDER_SCALE = 3.0

DEFAULT_FRAME_MS = 100
"""Hareketli resimde süresi yazılmamış (ya da 20 ms'den kısa) karelerin süresi; tarayıcılar da böyle oynatır."""

_SVG_EXTENSIONS = {".svg", ".svgz"}
_IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".apng", ".gif", ".webp", ".bmp", ".dib", ".tif", ".tiff", ".heic",
    ".heif", ".avif", ".jxl", ".jp2", ".j2k", ".j2c", ".jpc", ".jpf", ".jpx", ".ico", ".cur", ".icns", ".tga", ".pcx",
    ".ppm", ".pgm", ".pbm", ".pnm", ".psd", ".dds", ".qoi", ".xbm", ".xpm", ".sgi", ".ras", ".emf", ".wmf",
} | _SVG_EXTENSIONS
_RAW_EXTENSIONS = {
    ".dng", ".cr2", ".cr3", ".crw", ".nef", ".nrw", ".arw", ".srf", ".sr2", ".orf", ".rw2", ".raf", ".pef", ".srw",
    ".x3f", ".3fr", ".fff", ".erf", ".kdc", ".dcr", ".mrw", ".mos", ".mef", ".iiq", ".rwl", ".raw",
}
_RAW_MIMES = (
    "image/x-adobe-dng", "image/dng", "image/x-dcraw", "image/x-raw", "image/x-canon-", "image/x-nikon-",
    "image/x-sony-", "image/x-olympus-", "image/x-panasonic-", "image/x-fuji-", "image/x-pentax-", "image/x-samsung-",
    "image/x-sigma-", "image/x-hasselblad-", "image/x-kodak-", "image/x-minolta-", "image/x-leica-",
    "image/x-phaseone-", "image/x-epson-",
)
_VIDEO_EXTENSIONS = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".3gp", ".wmv", ".mpg", ".mpeg"}
_DOCUMENT_EXTENSIONS = {
    ".docx", ".docm", ".dotx", ".dotm", ".pptx", ".pptm", ".ppsx", ".ppsm", ".potx", ".potm", ".xlsx", ".xlsm",
    ".xltx", ".xltm", ".odt", ".ott", ".odp", ".otp", ".ods", ".ots", ".epub",
    ".doc", ".dot", ".xls", ".xlt", ".ppt", ".pps", ".pot",
}
_MEMBER_IMAGE_EXTENSIONS = _IMAGE_EXTENSIONS
_THUMBNAIL_DIRS = ("docprops/", "thumbnails/")
_OOXML_DIRS = ("word/", "ppt/", "xl/")
"""Office, belgeye konan SVG'nin yanında bir de PNG kopyasını saklar; bu klasörlerdeki SVG'ler o yüzden atlanır."""

_ANIMATED_FORMATS = {"GIF", "PNG", "WEBP", "AVIF"}
"""Birden çok karesi olunca hareketli resim sayılan biçimler. Birden çok resim taşıyan JPEG (MPO: derinlik, HDR
kazanç haritası) ve HEIC dosyalarında yalnızca ilk resim alınır."""
_PAGED_FORMATS = {"TIFF"}
_DOCUMENT_MIMES = (
    "application/vnd.openxmlformats-officedocument.",
    "application/vnd.ms-word",
    "application/vnd.ms-powerpoint",
    "application/vnd.ms-excel",
    "application/msword",
    "application/vnd.oasis.opendocument.",
    "application/epub+zip",
)
_NUMBER = re.compile(r"(\d+)")


class Encrypted(Exception):
    """Dosya parolalı; içi okunamaz."""


class Unsupported(Exception):
    """Bu görsel bu bilgisayarda çizilemiyor (ör. Windows dışında EMF / WMF)."""


class EmbedderUnavailable(Exception):
    """Görsel model yüklenemedi (paket kurulu değil ya da model indirilemedi); dosyalar sonra yeniden denenir."""


@dataclass(frozen=True)
class Part:
    """Vektöre çevrilecek bir parça: [kind] türü, [position] sayfa, sıra ya da saniye, [image] RGB resim."""

    kind: str
    position: int | None
    image: Any


class Embedder(Protocol):
    """Resimleri ve metinleri aynı uzaydaki birim vektörlere çeviren model."""

    def images(self, images: list[Any]) -> list[list[float]]: ...

    def query(self, text: str) -> list[float]: ...


def kind_of(name: str, mime_type: str | None) -> str | None:
    """Dosyanın görsel türü (image, raw, pdf, document, video); görsel aranamayacak bir dosyaysa None. raw, fotoğraf
    makinesinin ham dosyasıdır (DNG, CR2, NEF...)."""
    dot = name.rfind(".")
    ext = name[dot:].lower() if dot > 0 else ""
    if ext in _RAW_EXTENSIONS:
        return "raw"
    if ext in _IMAGE_EXTENSIONS:
        return "image"
    if ext == ".pdf":
        return "pdf"
    if ext in _DOCUMENT_EXTENSIONS:
        return "document"
    if ext in _VIDEO_EXTENSIONS:
        return "video"
    mime = (mime_type or "").lower()
    if mime.startswith(_RAW_MIMES):
        return "raw"
    if mime.startswith("image/"):
        return "image"
    if mime == "application/pdf":
        return "pdf"
    if mime.startswith(_DOCUMENT_MIMES):
        return "document"
    if mime.startswith("video/"):
        return "video"
    return None


_plugins_registered = False


def _register_plugins() -> None:
    """HEIC / HEIF (pillow-heif) ve JPEG XL (pillow-jxl-plugin) okuyucularını Pillow'a bir kez kaydeder; kurulu
    olmayanın türü okunamaz."""
    global _plugins_registered
    if _plugins_registered:
        return
    _plugins_registered = True
    try:
        import pillow_heif
    except ImportError:
        pass
    else:
        pillow_heif.register_heif_opener()
    with contextlib.suppress(ImportError):
        import pillow_jxl  # noqa: F401  (içe aktarılınca kaydolur)


def _small(width: float, height: float) -> bool:
    return min(width, height) < MIN_SIDE or width * height < MIN_PIXELS


def _rgb(image):
    """Resmi RGB yapar; saydam kısımlar beyaz olur."""
    from PIL import Image

    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image.convert("RGB")


def shrink(image):
    """Resmi uzun kenarı en çok VISUAL_IMAGE_MAX_SIDE olacak biçimde küçültür."""
    side = settings.visual_image_max_side
    if max(image.size) > side:
        image = image.copy()
        image.thumbnail((side, side))
    return image


_SVG_START = re.compile(
    r"(?:\s|<\?.*?\?>|<!--.*?-->|<!DOCTYPE[^\[>]*(?:\[.*?\])?\s*>)*<(?:[\w.-]+:)?svg[\s/>]", re.S | re.I
)
"""Belgenin başında yalnızca XML bildirimi, yorum ve DOCTYPE olabilir; ilk öğe svg olmalı."""
_SVG_ROOT = re.compile(r"<(?:[\w.-]+:)?svg\b([^>]*)>", re.S | re.I)
_ATTRIBUTE = re.compile(r"""([\w:.-]+)\s*=\s*(["'])(.*?)\2""", re.S)
_LENGTH = re.compile(r"\s*(\d+(?:\.\d*)?|\.\d+)(?:e([+-]?\d+))?\s*(px|pt|pc|mm|cm|in)?\s*", re.I)
_UNITS = {"": 1.0, "px": 1.0, "pt": 4 / 3, "pc": 16.0, "mm": 96 / 25.4, "cm": 96 / 2.54, "in": 96.0}
_EXTERNAL_LINK = re.compile(r"""(\bhref\s*=\s*)(["'])(?!\s*(?:data:|#))[^"']*\2""", re.I)
"""SVG'nin dışarıdaki dosyalara bağlantıları; çizilirken diskten bir şey okunmasın diye boşaltılır."""


def _gunzip(data: bytes) -> bytes | None:
    try:
        out = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(data, MEMBER_MAX_BYTES + 1)
    except zlib.error:
        return None
    return out if len(out) <= MEMBER_MAX_BYTES else None


def _svg_text(data: bytes) -> str | None:
    """Veri SVG (ya da gzip ile sıkıştırılmış SVGZ) ise metni, değilse None."""
    if data[:2] == b"\x1f\x8b":
        unpacked = _gunzip(data)
        if unpacked is None:
            return None
        data = unpacked
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        encoding = "utf-16"
    elif data[:1024].lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"<"):
        encoding = "utf-8-sig"
    else:
        return None
    if not _SVG_START.match(data[:65536].decode(encoding, errors="ignore")):
        return None
    return data.decode(encoding, errors="replace")


def _svg_length(value: str | None) -> float | None:
    match = _LENGTH.fullmatch(value or "")
    if not match:
        return None
    number = float(match.group(1)) * 10 ** int(match.group(2) or 0)
    return number * _UNITS[(match.group(3) or "").lower()]


def _svg_size(text: str) -> tuple[float, float] | None:
    """SVG'nin kendi boyutu (width / height, yoksa viewBox); yüzdeyle verilmişse ya da bulunamazsa None."""
    root = _SVG_ROOT.search(text[:65536])
    if root is None:
        return None
    attributes = {key.lower(): value for key, _, value in _ATTRIBUTE.findall(root.group(1))}
    width, height = _svg_length(attributes.get("width")), _svg_length(attributes.get("height"))
    if width and height:
        return width, height
    box = attributes.get("viewbox", "").replace(",", " ").split()
    try:
        box_width, box_height = float(box[2]), float(box[3])
    except (IndexError, ValueError):
        return None
    return (box_width, box_height) if box_width > 0 and box_height > 0 else None


def _png(data: bytes):
    from PIL import Image

    image = Image.open(io.BytesIO(data))
    image.load()
    return image


def _svg_image(text: str, skip_small: bool):
    """SVG'yi uzun kenarı VISUAL_IMAGE_MAX_SIDE olacak biçimde çizer (vektör olduğu için büyütmek bulanıklaştırmaz)."""
    try:
        import resvg_py
    except ImportError as e:
        raise Unsupported("resvg-py kurulu değil") from e
    text = _EXTERNAL_LINK.sub(r"\1\2\2", text)
    size = _svg_size(text)
    if skip_small and size is not None and _small(*size):
        return None
    if size is None:
        # Boyut yazılmamışsa en-boy oranı küçük bir deneme çizimiyle bulunur.
        size = _png(resvg_py.svg_to_bytes(svg_string=text, width=16, skip_system_fonts=True)).size
    side = settings.visual_image_max_side
    fit = {"width": side} if size[0] >= size[1] else {"height": side}
    return _rgb(_png(resvg_py.svg_to_bytes(svg_string=text, **fit)))


_EXIF_ORIENTATION = 0x0112
_RAW_FLIPS = {3: 3, 5: 8, 6: 6}
"""LibRaw'ın döndürme değerinin EXIF yön karşılığı (180°, saat yönünün tersine 90°, saat yönünde 90°)."""


def _orient(image, orientation: int):
    from PIL import Image

    turns = {3: Image.Transpose.ROTATE_180, 6: Image.Transpose.ROTATE_270, 8: Image.Transpose.ROTATE_90}
    method = turns.get(orientation)
    return image.transpose(method) if method is not None else image


def _raw_preview(raw, rawpy):
    """Ham dosyanın içindeki önizleme resmi; yoksa ya da küçükse None."""
    from PIL import Image, ImageOps

    try:
        thumb = raw.extract_thumb()
    except (rawpy.LibRawError, ValueError):
        return None
    if thumb.format == rawpy.ThumbFormat.JPEG:
        try:
            image = _png(thumb.data)
        except Exception:  # noqa: BLE001
            return None
        if image.getexif().get(_EXIF_ORIENTATION, 1) != 1:
            image = ImageOps.exif_transpose(image)
        else:
            image = _orient(image, _RAW_FLIPS.get(raw.sizes.flip, 1))
    elif thumb.format == rawpy.ThumbFormat.BITMAP:
        image = _orient(Image.fromarray(thumb.data), _RAW_FLIPS.get(raw.sizes.flip, 1))
    else:
        return None
    return image if max(image.size) * 2 >= settings.visual_image_max_side else None


def _raw_image(data: bytes):
    """Fotoğraf makinesi ham dosyası: içindeki büyük önizleme, yoksa yarım çözünürlükte işlenmiş hali. Ham dosya değilse
    ya da rawpy kurulu değilse None."""
    try:
        import rawpy
    except ImportError:
        return None
    from PIL import Image

    try:
        raw = rawpy.imread(io.BytesIO(data))
    except (rawpy.LibRawError, OSError, ValueError):
        return None
    with raw:
        image = _raw_preview(raw, rawpy)
        if image is None:
            try:
                image = Image.fromarray(raw.postprocess(half_size=True, use_camera_wb=True, output_bps=8))
            except (rawpy.LibRawError, ValueError) as e:
                log.debug("Ham dosya işlenemedi: %s", type(e).__name__)
                return None
    return image


def _metafile(source):
    """EMF / WMF çizimini uzun kenarı VISUAL_IMAGE_MAX_SIDE olacak çözünürlükte çizer. Pillow bunu yalnızca Windows'ta
    yapabilir; başka sistemlerde Unsupported atar."""
    if getattr(type(source), "_handler", None) is None:
        raise Unsupported("EMF / WMF yalnızca Windows'ta çizilebilir")
    width, height = source.size
    if min(width, height) <= 0:
        raise ValueError("Çizimin boyutu yok")
    scale = settings.visual_image_max_side / max(width, height)
    dpi = source.info.get("dpi", 72)
    x_dpi, y_dpi = dpi if isinstance(dpi, tuple) else (dpi, dpi)
    source.load(dpi=(x_dpi * scale, y_dpi * scale))
    return _rgb(source)


def open_image(data: bytes, skip_small: bool = False, raw_first: bool = False):
    """Resmi açar, döndürme bilgisine göre çevirir, RGB yapar ve küçültür. [skip_small] ise küçük resimde None döner.

    Pillow'un açtığı biçimlerin yanında SVG / SVGZ, EMF / WMF ve fotoğraf makinesi ham dosyaları da açılır. [raw_first]
    ise önce ham dosya olarak denenir: ham dosyaların çoğu TIFF gibi görünür ama TIFF olarak açılınca içlerindeki küçük
    önizleme okunur."""
    if raw_first:
        image = _raw_image(data)
        if image is not None:
            return shrink(_rgb(image))
    svg = _svg_text(data)
    if svg is not None:
        return _svg_image(svg, skip_small)
    from PIL import Image, ImageOps, UnidentifiedImageError

    _register_plugins()
    try:
        source = Image.open(io.BytesIO(data))
    except UnidentifiedImageError:
        image = None if raw_first else _raw_image(data)
        if image is None:
            raise
        return None if skip_small and _small(*image.size) else shrink(_rgb(image))
    with source:
        if skip_small and _small(*source.size):
            return None
        if source.format == "WMF":
            return shrink(_metafile(source))
        source.seek(0)
        image = _rgb(ImageOps.exif_transpose(source))
    return shrink(image)


def _animation_parts(source, count: int) -> list[Part]:
    """Hareketli resimden video gibi aralıklarla alınan kareler; konum karenin başladığı saniye."""
    starts: list[float] = []
    elapsed_ms = 0
    for index in range(count):
        source.seek(index)
        source.load()
        starts.append(elapsed_ms / 1000)
        ms = round(source.info.get("duration") or 0)
        elapsed_ms += ms if ms >= 20 else DEFAULT_FRAME_MS
    parts: list[Part] = []
    last = -1
    for second in frame_times(elapsed_ms / 1000):
        index = bisect.bisect_right(starts, second) - 1
        if index <= last:
            continue
        last = index
        source.seek(index)
        parts.append(Part(FRAME, int(starts[index]), shrink(_rgb(source))))
    return parts


def _page_parts(source, count: int) -> list[Part]:
    """Çok sayfalı TIFF'in (taranmış belge, faks) sayfaları; araya konmuş küçük önizlemeler atlanır."""
    from PIL import ImageOps

    parts: list[Part] = []
    for index in range(count):
        if len(parts) >= settings.visual_max_pages:
            break
        source.seek(index)
        if index > 0 and _small(*source.size):
            continue
        parts.append(Part(PAGE, index + 1, shrink(_rgb(ImageOps.exif_transpose(source)))))
    return parts


def _frame_parts(data: bytes) -> list[Part] | None:
    """Hareketli ya da çok sayfalı resmin parçaları; tek resimse ya da Pillow açamıyorsa None."""
    from PIL import Image

    _register_plugins()
    try:
        source = Image.open(io.BytesIO(data))
    except (OSError, ValueError, SyntaxError):
        return None
    with source:
        count = getattr(source, "n_frames", 1)
        if count > 1 and source.format in _ANIMATED_FORMATS:
            return _animation_parts(source, count)
        if count > 1 and source.format in _PAGED_FORMATS:
            return _page_parts(source, count)
    return None


def _image_parts(data: bytes) -> Iterator[Part]:
    parts = _frame_parts(data)
    if parts is not None:
        yield from parts
        return
    yield Part(IMAGE, None, open_image(data))


def _raw_parts(data: bytes) -> Iterator[Part]:
    yield Part(IMAGE, None, open_image(data, raw_first=True))


def _picture_share(page) -> float:
    """Sayfadaki resimlerin kapladığı alanın sayfaya oranı (üst üste binenler ayrı sayılır, en çok 1)."""
    page_area = page.rect.width * page.rect.height
    if page_area <= 0:
        return 0.0
    covered = 0.0
    for info in page.get_image_info():
        x0, y0, x1, y1 = info["bbox"]
        covered += max(x1 - x0, 0) * max(y1 - y0, 0)
    return min(covered / page_area, 1.0)


def _render(page):
    import pymupdf
    from PIL import Image

    scale = min(settings.visual_image_max_side / max(page.rect.width, page.rect.height, 1), MAX_RENDER_SCALE)
    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def _pdf_parts(data: bytes) -> Iterator[Part]:
    """Resim kaplı sayfalar (fotoğraflı ya da taranmış) çizilir; yalnızca yazı olan sayfalar atlanır."""
    import pymupdf

    doc = pymupdf.open(stream=data, filetype="pdf")
    try:
        if doc.needs_pass:
            raise Encrypted
        rendered = 0
        for index in range(doc.page_count):
            if rendered >= settings.visual_max_pages:
                break
            page = doc[index]
            if _picture_share(page) < PAGE_PICTURE_SHARE:
                continue
            yield Part(PAGE, index + 1, _render(page))
            rendered += 1
    finally:
        doc.close()


def _natural(name: str) -> list:
    return [int(t) if t.isdigit() else t for t in _NUMBER.split(name.lower())]


def _zip_images(data: bytes) -> Iterator[bytes]:
    """Zip tabanlı belgedeki (Office, ODF, EPUB) resimler, ad sırasıyla, her biri bir kez; önizleme resmi hariç."""
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        members = []
        for info in zf.infolist():
            name = info.filename.lower()
            dot = name.rfind(".")
            if dot < 0 or name[dot:] not in _MEMBER_IMAGE_EXTENSIONS or name.startswith(_THUMBNAIL_DIRS):
                continue
            if name[dot:] in _SVG_EXTENSIONS and name.startswith(_OOXML_DIRS):
                continue
            if info.file_size > MEMBER_MAX_BYTES:
                continue
            members.append(info)
        members.sort(key=lambda info: _natural(info.filename))
        seen: set[int] = set()
        for info in members:
            if info.CRC in seen:
                continue
            seen.add(info.CRC)
            yield zf.read(info)


def _ole_images(data: bytes) -> Iterator[bytes]:
    """OLE kapsayıcılı belgedeki resimler: eski Office (.doc, .xls, .ppt). Parolalı yeni Office dosyaları da OLE
    kapsayıcıdır (EncryptedPackage); onlar ve parolalı eski dosyalar Encrypted atar."""
    import olefile

    ole = olefile.OleFileIO(io.BytesIO(data))
    try:
        if ole.exists("EncryptedPackage"):
            raise Encrypted
    finally:
        ole.close()
    try:
        yield from legacy_images.images(data)
    except legacy_images.EncryptedLegacy:
        raise Encrypted from None


def _document_parts(data: bytes) -> Iterator[Part]:
    """Belgedeki resimler (küçük simgeler hariç), belgedeki sırayla. Biçim içerikten anlaşılır: zip ise yeni Office,
    ODF ya da EPUB, OLE ise eski Office; ikisi de değilse (ör. .doc adlı RTF) resim aranmaz."""
    if data[:8] == _OLE_MAGIC:
        blobs = _ole_images(data)
    elif zipfile.is_zipfile(io.BytesIO(data)):
        blobs = _zip_images(data)
    else:
        return
    position = 0
    for blob in blobs:
        if position >= settings.visual_max_images:
            break
        try:
            image = open_image(blob, skip_small=True)
        except Exception as e:  # noqa: BLE001
            log.debug("Belgedeki resim açılamadı: %s", type(e).__name__)
            continue
        if image is None:
            continue
        position += 1
        yield Part(EMBEDDED, position, image)


def frame_times(duration: float | None) -> list[float]:
    """Videodan alınacak karelerin saniyeleri: her aralığın ortası. Aralık en az VISUAL_VIDEO_INTERVAL_SECONDS;
    uzun videolarda kare sayısı VISUAL_VIDEO_MAX_FRAMES'i geçmesin diye büyür. Süre bilinmiyorsa en kısa aralıkla."""
    step = max(settings.visual_video_interval_seconds, 1)
    limit = max(settings.visual_video_max_frames, 1)
    if not duration or duration <= 0:
        return [step / 2 + i * step for i in range(limit)]
    if duration <= step:
        return [duration / 2]
    step = max(step, duration / limit)
    count = min(int(duration // step), limit)
    return [step / 2 + i * step for i in range(count)]


def _duration(container, stream) -> float | None:
    if stream.duration and stream.time_base:
        return float(stream.duration * stream.time_base)
    if container.duration:
        return container.duration / 1_000_000
    return None


def _video_frames(data: bytes, keyframes_only: bool) -> tuple[list[Part], int]:
    """İstenen saniyelerdeki (ya da hemen sonraki) kareler ve istenen kare sayısı."""
    import av

    parts: list[Part] = []
    with av.open(io.BytesIO(data)) as container:
        if not container.streams.video:
            return parts, 0
        stream = container.streams.video[0]
        stream.thread_type = "AUTO"
        if keyframes_only:
            stream.codec_context.skip_frame = "NONKEY"
        times = frame_times(_duration(container, stream))
        k = 0
        for frame in container.decode(stream):
            if k >= len(times):
                break
            t = frame.time
            if t is None or t + 1e-6 < times[k]:
                continue
            parts.append(Part(FRAME, int(t), shrink(_rgb(frame.to_image()))))
            while k < len(times) and times[k] <= t + 1e-6:
                k += 1
    return parts, len(times)


def _video_parts(data: bytes) -> Iterator[Part]:
    """Önce yalnızca anahtar kareler çözülür (hızlı); anahtar kareler seyrekse bütün kareler çözülür."""
    parts, wanted = _video_frames(data, keyframes_only=True)
    if wanted > 1 and len(parts) * 2 < min(wanted, settings.visual_video_max_frames):
        parts, _ = _video_frames(data, keyframes_only=False)
    yield from parts


_EXTRACTORS = {
    "image": _image_parts,
    "raw": _raw_parts,
    "pdf": _pdf_parts,
    "document": _document_parts,
    "video": _video_parts,
}


def extract_parts(data: bytes, kind: str) -> Iterator[Part]:
    """Dosyanın vektöre çevrilecek parçaları."""
    return _EXTRACTORS[kind](data)


def _check(vector) -> list[float]:
    values = [float(x) for x in vector]
    if len(values) != VECTOR_DIMENSIONS:
        raise ValueError(f"Vektör boyutu {len(values)}, {VECTOR_DIMENSIONS} olmalı")
    return values


def model_kwargs(device: str) -> dict:
    """İşlemcide model float32 yüklenir. Model dosyası bfloat16 olduğu için varsayılan bfloat16'dır; bfloat16'yı
    donanımda desteklemeyen işlemcilerde (ör. i7-13620H) her görsel onlarca saniye sürer."""
    if device != "cpu":
        return {}
    import torch

    return {"dtype": torch.float32}


class GemmaEmbedder:
    """EmbeddingGemma 2, sentence-transformers ile. Model ilk kullanımda yüklenir (ilk seferde Hugging Face'ten iner);
    ses kısmı yüklenmez. Aynı anda tek iş yapar."""

    QUERY_PROMPTS = ("SearchQuery", "Retrieval-query", "query")

    def __init__(self, model: str, device: str, batch_size: int):
        self._name = model
        self._device = device
        self._batch_size = max(batch_size, 1)
        self._model = None
        self._lock = threading.Lock()

    def _load(self):
        if self._model is None:
            try:
                from sentence_transformers import SentenceTransformer

                self._model = SentenceTransformer(
                    self._name, device=self._device, config_kwargs={"audio_config": None},
                    model_kwargs=model_kwargs(self._device),
                )
            except (ImportError, OSError) as e:
                raise EmbedderUnavailable(str(e)) from e
        return self._model

    def images(self, images: list[Any]) -> list[list[float]]:
        with self._lock:
            model = self._load()
            vectors = model.encode(
                [{"image": image} for image in images],
                batch_size=self._batch_size,
                normalize_embeddings=True,
                convert_to_numpy=True,
                show_progress_bar=False,
            )
        return [_check(v) for v in vectors]

    def query(self, text: str) -> list[float]:
        with self._lock:
            model = self._load()
            prompts = getattr(model, "prompts", None) or {}
            prompt = next((p for p in self.QUERY_PROMPTS if p in prompts), None)
            vector = model.encode(
                text, prompt_name=prompt, normalize_embeddings=True, convert_to_numpy=True, show_progress_bar=False
            )
        return _check(vector)


_embedder: Embedder | None = None
_embedder_lock = threading.Lock()


def get_embedder() -> Embedder | None:
    """Ayarlardaki görsel model; görsel arama kapalıysa None."""
    global _embedder
    if not settings.visual_index_enabled:
        return None
    with _embedder_lock:
        if _embedder is None:
            _embedder = GemmaEmbedder(settings.visual_model, settings.visual_device, settings.visual_batch_size)
        return _embedder


def _vectors(parts: Iterator[Part], embedder: Embedder) -> list[FileVector]:
    """Parçaları VISUAL_BATCH_SIZE'lık gruplar halinde vektöre çevirir; resimler bellekte birikmez."""
    rows: list[FileVector] = []
    batch: list[Part] = []

    def flush() -> None:
        vectors = embedder.images([p.image for p in batch])
        if len(vectors) != len(batch):
            raise ValueError("Model her resim için bir vektör döndürmedi")
        for part, vector in zip(batch, vectors):
            rows.append(FileVector(kind=part.kind, position=part.position, embedding=_check(vector)))
        batch.clear()

    for part in parts:
        batch.append(part)
        if len(batch) >= settings.visual_batch_size:
            flush()
    if batch:
        flush()
    return rows


def index_file(db: Session, file: File, storage: Storage | None, embedder: Embedder) -> str | None:
    """Dosyanın görsellerini vektöre çevirip kaydeder ve durumu döner. Depolamaya ulaşılamazsa None döner (sonra
    yeniden denenir). Model yüklenemezse EmbedderUnavailable fırlatır."""
    kind = kind_of(file.name, file.mime_type)
    status = UNSUPPORTED
    rows: list[FileVector] = []
    if kind is not None:
        if file.size > settings.visual_max_file_bytes:
            status = TOO_LARGE
        else:
            if storage is None:
                return None
            try:
                data = storage.read_object(file.storage_key, settings.visual_max_file_bytes)
            except StorageError:
                return None
            except ValueError:
                status = TOO_LARGE
            else:
                try:
                    rows = _vectors(extract_parts(data, kind), embedder)
                except Encrypted:
                    status = ENCRYPTED
                except Unsupported as e:
                    log.info("Görsel bu bilgisayarda açılamıyor (%s): %s", file.id, e)
                    status, rows = UNSUPPORTED, []
                except EmbedderUnavailable:
                    raise
                except Exception as e:  # noqa: BLE001
                    log.info("Görseller vektöre çevrilemedi (%s): %s", file.id, type(e).__name__)
                    status, rows = FAILED, []
                else:
                    status = INDEXED if rows else EMPTY
    if not rows:
        rows = [FileVector(kind=status, position=None, embedding=None)]
    db.execute(delete(FileVector).where(FileVector.file_id == file.id))
    for row in rows:
        row.file_id = file.id
        db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    return status


def backfill(db: Session, storage: Storage | None, embedder: Embedder | None, limit: int) -> int:
    """Henüz işlenmemiş (çöpte olmayan, hazır) dosyalardan en çok [limit] tanesini işler; kaç dosya işlendiğini döner.
    Model yüklenemezse durur; dosyalar sonraki turda yeniden denenir."""
    if storage is None or embedder is None:
        return 0
    pending = db.scalars(
        select(File)
        .where(
            File.status == "ready",
            File.deleted_at.is_(None),
            ~exists().where(FileVector.file_id == File.id),
        )
        .order_by(File.created_at.desc())
        .limit(limit)
    ).all()
    done = 0
    for file in pending:
        try:
            status = index_file(db, file, storage, embedder)
        except EmbedderUnavailable as e:
            db.rollback()
            log.warning("Görsel model yüklenemedi, görsel arama bekliyor: %s", e)
            break
        if status is not None:
            done += 1
    return done


class Waker:
    """Arka plandaki görsel tarama döngüsünü beklemeden çalıştırır.

    Döngü normalde VISUAL_INDEX_INTERVAL_SECONDS bekler; yeni dosya yüklenince ya da arama taranmamış dosya bulunca
    [wake] çağrılır ve döngü hemen yeni tura geçer (en yeni dosyalardan başlar). [wake] her iş parçacığından
    çağrılabilir. Döngü çalışmıyorsa (testler, görsel arama kapalı) hiçbir şey yapmaz.
    """

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._event: asyncio.Event | None = None

    def attach(self, loop: asyncio.AbstractEventLoop) -> None:
        """Döngü başlarken çağrılır."""
        self._loop = loop
        self._event = asyncio.Event()

    def detach(self) -> None:
        self._loop = None
        self._event = None

    @property
    def running(self) -> bool:
        return self._loop is not None and self._event is not None and not self._loop.is_closed()

    def wake(self) -> None:
        loop, event = self._loop, self._event
        if loop is None or event is None:
            return
        try:
            loop.call_soon_threadsafe(event.set)
        except RuntimeError:  # döngü kapanmış
            pass

    async def wait(self, timeout: float) -> bool:
        """En çok [timeout] saniye uyandırılmayı bekler; uyandırıldıysa True."""
        event = self._event
        if event is None:
            await asyncio.sleep(timeout)
            return False
        try:
            await asyncio.wait_for(event.wait(), timeout)
            return True
        except TimeoutError:
            return False
        finally:
            event.clear()


waker = Waker()
