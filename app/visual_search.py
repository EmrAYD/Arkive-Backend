"""Görsel arama: "köpek olan fotoğraflar" gibi sorular için file_vectors'taki görsel parçalardan sorguya en yakın olanlar.

1. Sorgu metni EmbeddingGemma 2 ile vektöre çevrilir (görsel indekslemeyle aynı model, aynı uzay).
2. pgvector ile en yakın parçalar bulunur; her dosyanın en benzer parçası alınır (resim, PDF sayfası, belgedeki resim,
   video karesi).
3. İsteğe bağlı doğrulama: ilk adayların görseli Gemma 4'e (LLM_BASE_URL, görsel okuyabilen model) gösterilip
   "bu görselde ... var mı?" diye sorulur; HAYIR denenler çıkarılır. Benzerlik puanı tek başına yanlış adayları da
   getirebildiği için doğrulama sonuçları daha güvenilir yapar.

Her şey bu bilgisayarda çalışır; görseller ve sorgu dışarı gönderilmez.
"""
from __future__ import annotations

import io
import logging
import math
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app import assistant, summarize, text_index, visual_index
from app.config import settings
from app.models import File, FileVector, User
from app.storage import Storage, StorageError

log = logging.getLogger(__name__)

VERIFY_SYSTEM = "Görsellere bakıp yalnızca EVET ya da HAYIR diye cevap veren bir denetçisin."


class VisualSearchUnavailable(Exception):
    """Görsel arama kapalı ya da model yüklenemedi; [message] kullanıcıya gösterilir."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass
class VisualHit:
    """Bir dosyanın sorguya en benzer parçası. [score] kosinüs benzerliği; [verified] True ise model görselde gördü,
    None ise bakılmadı ya da bakılamadı."""

    file: File
    kind: str
    position: int | None
    score: float
    verified: bool | None = None


@dataclass
class VisualResult:
    hits: list[VisualHit]
    checked: int
    """Modelin baktığı aday sayısı (doğrulama yapılmadıysa 0)."""
    rejected: int
    """Modelin "yok" dediği aday sayısı."""
    pending: int
    """Süzgeçlere uyan ama görselleri henüz taranmamış dosya sayısı."""


def warm_up() -> None:
    """Modeli baştan yükler; yoksa ilk görsel arama (bütün dosyalar taranmışsa model hiç yüklenmemiş olur) model
    yüklenene kadar bekler."""
    embedder = visual_index.get_embedder()
    if embedder is None:
        return
    try:
        embedder.query("köpek")
    except visual_index.EmbedderUnavailable as e:
        log.warning("Görsel arama modeli yüklenemedi: %s", e)


def _nearest(db: Session, user: User, vector: list[float], limit: int) -> list[tuple[uuid.UUID, str, int | None, float]]:
    """Kullanıcının (çöpte olmayan, hazır) dosyalarındaki en benzer [limit] parça: dosya, tür, konum, benzerlik."""
    base = (
        select(FileVector.file_id, FileVector.kind, FileVector.position)
        .join(File, File.id == FileVector.file_id)
        .where(
            File.user_id == user.id,
            File.status == "ready",
            File.deleted_at.is_(None),
            FileVector.embedding.is_not(None),
        )
    )
    if db.get_bind().dialect.name == "postgresql":
        # HNSW dizini varsayılan olarak 40 aday döndürür; kullanıcı süzgeciyle birlikte yeterli olsun diye artırılır.
        db.execute(text(f"SET LOCAL hnsw.ef_search = {min(max(limit, 40), 1000)}"))
        distance = FileVector.embedding.cosine_distance(vector)
        rows = db.execute(base.add_columns(distance.label("distance")).order_by(distance).limit(limit))
        return [(r.file_id, r.kind, r.position, 1.0 - float(r.distance)) for r in rows]
    # SQLite (testler): vektörler JSON; birim vektör oldukları için benzerlik iç çarpımdır.
    norm = math.sqrt(sum(x * x for x in vector)) or 1.0
    scored = []
    for r in db.execute(base.add_columns(FileVector.embedding)):
        other = r.embedding
        if not other:  # JSON sütununda boş vektör SQL NULL değil, JSON null olarak saklanır
            continue
        other_norm = math.sqrt(sum(x * x for x in other)) or 1.0
        score = sum(a * b for a, b in zip(vector, other)) / (norm * other_norm)
        scored.append((r.file_id, r.kind, r.position, score))
    scored.sort(key=lambda row: -row[3])
    return scored[:limit]


def _pending(db: Session, ids: list[uuid.UUID]) -> list[uuid.UUID]:
    """[ids] içinden görselleri henüz taranmamış (file_vectors'ta hiç satırı olmayan) dosyalar."""
    seen: set[uuid.UUID] = set()
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        seen.update(db.scalars(select(FileVector.file_id).where(FileVector.file_id.in_(chunk)).distinct()))
    return [i for i in ids if i not in seen]


WAIT_POLL_SECONDS = 1.0
WAIT_RECENT = timedelta(minutes=10)
"""Yalnızca bu kadar yeni dosyalar beklenir; daha eski taranmamış dosya (ör. depolamaya ulaşılamadığı için) her
aramayı bekletmesin."""


def _wait_for_scan(db: Session, pending: list[uuid.UUID], files: dict[uuid.UUID, File]) -> list[uuid.UUID]:
    """Yeni yüklenmiş birkaç dosya henüz taranmadıysa tarama döngüsünü uyandırıp en çok VISUAL_SEARCH_WAIT_SECONDS
    bekler; hala taranmamış olanları döner. Çok sayıda dosya bekliyorsa (ilk tarama sürüyor), dosyalar yeni değilse
    ya da döngü çalışmıyorsa beklenmez."""
    now = datetime.now(timezone.utc)
    recent = [i for i in pending if now - assistant._utc(files[i].created_at) <= WAIT_RECENT]
    if (
        not recent
        or len(pending) > settings.visual_search_wait_files
        or settings.visual_search_wait_seconds <= 0
        or not visual_index.waker.running
    ):
        return pending
    visual_index.waker.wake()
    deadline = time.monotonic() + settings.visual_search_wait_seconds
    while recent and time.monotonic() < deadline:
        time.sleep(WAIT_POLL_SECONDS)
        db.commit()  # yeni okuma: tarama başka oturumda yazıyor
        recent = _pending(db, recent)
    return _pending(db, pending)


def verification_available(storage: Storage | None) -> bool:
    """Doğrulama yapılabilir mi: ayar açık, görsel okuyabilen model ve depolama yapılandırılmış."""
    return bool(
        settings.visual_verify_enabled
        and settings.llm_vision
        and settings.llm_base_url
        and settings.llm_model
        and storage is not None
    )


def part_image(data: bytes, name: str, mime_type: str | None, kind: str, position: int | None):
    """Dosyanın [kind] / [position] parçasının resmi (indekslemedeki gibi çıkarılır); bulunamazsa None."""
    source = visual_index.kind_of(name, mime_type)
    if source is None:
        return None
    try:
        for part in visual_index.extract_parts(data, source):
            if part.kind == kind and part.position == position:
                return part.image
    except Exception as e:  # noqa: BLE001 - bozuk dosya doğrulanamaz, arama sürer
        log.info("Doğrulama için görsel çıkarılamadı: %s", type(e).__name__)
    return None


def _jpeg(image) -> bytes:
    out = io.BytesIO()
    visual_index.shrink(image).convert("RGB").save(out, format="JPEG", quality=85)
    return out.getvalue()


def parse_answer(answer: str) -> bool | None:
    """Modelin cevabı: EVET / YES -> True, HAYIR / NO -> False, başka bir şey -> None."""
    words = text_index.fold(answer).replace("*", " ").split()
    if not words:
        return None
    first = words[0].strip(".,!:;\"'")
    if first in ("evet", "yes", "var"):
        return True
    if first in ("hayir", "no", "yok"):
        return False
    return None


def ask_model(image, label: str) -> bool | None:
    """Gemma 4'e görseli gösterip [label]'ın görselde olup olmadığını sorar; cevap alınamazsa None."""
    question = (
        f"Bu görselde “{label}” görünüyor mu, ya da görsel “{label}” ile ilgili mi? "
        "Yalnızca EVET ya da HAYIR yaz."
    )
    content = [summarize._image_part(_jpeg(image)), {"type": "text", "text": question}]
    try:
        return parse_answer(summarize._chat(VERIFY_SYSTEM, content, max_tokens=8))
    except summarize.SummaryError as e:
        log.info("Görsel doğrulanamadı: %s", e.message)
        return None


def _verify(storage: Storage, hits: list[VisualHit], label: str) -> None:
    """[hits]'in görsellerini modele sorar ve [VisualHit.verified]'ı doldurur."""
    jobs = [(h, h.file.name, h.file.mime_type, h.file.storage_key) for h in hits]

    def check(job) -> bool | None:
        hit, name, mime_type, key = job
        try:
            data = storage.read_object(key, settings.visual_max_file_bytes)
        except (StorageError, ValueError):
            return None
        image = part_image(data, name, mime_type, hit.kind, hit.position)
        return None if image is None else ask_model(image, label)

    for hit, verdict in zip(hits, summarize._parallel(check, jobs)):
        hit.verified = verdict


def search(
    db: Session,
    user: User,
    query: str,
    filters: assistant.FileQuery,
    limit: int,
    storage: Storage | None = None,
    verify: bool = True,
) -> VisualResult:
    """[query]'ye görsel olarak en yakın dosyalar; [filters] (tür, tarih, özet, favori) ayrıca uygulanır.

    Doğrulama yapılırsa ilk VISUAL_VERIFY_COUNT aday modele sorulur; "yok" denenler çıkarılır, bakılamayanlar
    doğrulanmamış olarak kalır. Doğrulama yoksa benzerliği VISUAL_SEARCH_MIN_SCORE'dan yüksek ilk [limit] dosya döner.
    """
    embedder = visual_index.get_embedder()
    if embedder is None:
        raise VisualSearchUnavailable("Görsel arama kapalı.")

    allowed = {f.id: f for f in assistant.filtered_files(db, user, filters)}
    # Yeni yüklenen dosya henüz taranmadıysa önce onun taranması beklenir (sorgu vektörü de ondan sonra hesaplanır;
    # model tarama ile aynı anda tek iş yapar).
    pending = len(_wait_for_scan(db, _pending(db, list(allowed)), allowed))
    try:
        vector = embedder.query(query)
    except visual_index.EmbedderUnavailable as e:
        log.warning("Görsel arama modeli yüklenemedi: %s", e)
        raise VisualSearchUnavailable("Görsel arama modeli yüklenemedi; biraz sonra tekrar deneyin.") from e

    best: dict[uuid.UUID, VisualHit] = {}
    for file_id, kind, position, score in _nearest(db, user, vector, settings.visual_search_candidates):
        if file_id in allowed and file_id not in best and score >= settings.visual_search_min_score:
            best[file_id] = VisualHit(allowed[file_id], kind, position, score)
    ranked = sorted(best.values(), key=lambda h: -h.score)

    if not (verify and verification_available(storage)) or not ranked:
        return VisualResult(ranked[:limit], checked=0, rejected=0, pending=pending)

    checked = ranked[: max(settings.visual_verify_count, 1)]
    _verify(storage, checked, query)
    accepted = [h for h in checked if h.verified is True] + [h for h in checked if h.verified is None]
    rejected = sum(1 for h in checked if h.verified is False)
    return VisualResult(accepted[:limit], checked=len(checked), rejected=rejected, pending=pending)
