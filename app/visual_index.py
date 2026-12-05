"""Görsel arama: dosyalardaki görselleri vektöre çevirir ve file_vectors tablosuna yazar.

Resim dosyaları, resimli PDF sayfaları, Office (eski .doc / .xls / .ppt dahil), ODF ve EPUB belgelerindeki resimler ve
video kareleri EmbeddingGemma 2 ile 768 boyutlu vektörlere çevrilir. Model metni de aynı uzaya çevirdiği için "köpek"
gibi bir sorgunun vektörü, köpek görünen parçaların vektörlerine yakın düşer. Model büyük olduğu için bu iş isteğe
bağlıdır (VISUAL_INDEX_ENABLED) ve arka planda, dosya dosya yapılır. Her dosya bir kez işlenir; vektöre çevrilecek bir
şey bulunmazsa durumu tek bir satırla kaydedilir.
"""
import io
import logging
import re
import threading
import zipfile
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

_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".heic", ".heif", ".avif"}
_VIDEO_EXTENSIONS = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".3gp", ".wmv", ".mpg", ".mpeg"}
_DOCUMENT_EXTENSIONS = {
    ".docx", ".docm", ".dotx", ".dotm", ".pptx", ".pptm", ".ppsx", ".ppsm", ".potx", ".potm", ".xlsx", ".xlsm",
    ".xltx", ".xltm", ".odt", ".ott", ".odp", ".otp", ".ods", ".ots", ".epub",
    ".doc", ".dot", ".xls", ".xlt", ".ppt", ".pps", ".pot",
}
_MEMBER_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
_THUMBNAIL_DIRS = ("docprops/", "thumbnails/")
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
    """Dosyanın görsel türü (image, pdf, document, video); görsel aranamayacak bir dosyaysa None."""
    dot = name.rfind(".")
    ext = name[dot:].lower() if dot > 0 else ""
    if ext in _IMAGE_EXTENSIONS:
        return "image"
    if ext == ".pdf":
        return "pdf"
    if ext in _DOCUMENT_EXTENSIONS:
        return "document"
    if ext in _VIDEO_EXTENSIONS:
        return "video"
    mime = (mime_type or "").lower()
    if mime.startswith("image/") and "svg" not in mime:
        return "image"
    if mime == "application/pdf":
        return "pdf"
    if mime.startswith(_DOCUMENT_MIMES):
        return "document"
    if mime.startswith("video/"):
        return "video"
    return None


_heif_registered = False


def _register_heif() -> None:
    """HEIC / HEIF fotoğrafları için pillow-heif'i bir kez kaydeder; kurulu değilse bu türler okunamaz."""
    global _heif_registered
    if _heif_registered:
        return
    _heif_registered = True
    try:
        import pillow_heif
    except ImportError:
        return
    pillow_heif.register_heif_opener()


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


def open_image(data: bytes, skip_small: bool = False):
    """Resmi açar, döndürme bilgisine göre çevirir, RGB yapar ve küçültür. [skip_small] ise küçük resimde None döner."""
    from PIL import Image, ImageOps

    _register_heif()
    with Image.open(io.BytesIO(data)) as source:
        width, height = source.size
        if skip_small and (min(width, height) < MIN_SIDE or width * height < MIN_PIXELS):
            return None
        source.seek(0)
        image = _rgb(ImageOps.exif_transpose(source))
    return shrink(image)


def _image_parts(data: bytes) -> Iterator[Part]:
    yield Part(IMAGE, None, open_image(data))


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


_EXTRACTORS = {"image": _image_parts, "pdf": _pdf_parts, "document": _document_parts, "video": _video_parts}


def extract_parts(data: bytes, kind: str) -> Iterator[Part]:
    """Dosyanın vektöre çevrilecek parçaları."""
    return _EXTRACTORS[kind](data)


def _check(vector) -> list[float]:
    values = [float(x) for x in vector]
    if len(values) != VECTOR_DIMENSIONS:
        raise ValueError(f"Vektör boyutu {len(values)}, {VECTOR_DIMENSIONS} olmalı")
    return values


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
                    self._name, device=self._device, config_kwargs={"audio_config": None}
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
