"""Yapay zeka özetlerinin kaydı (ai_results tablosu). Özet dosyaya değil içeriğe bağlıdır; aynı içerikli dosyalar tek özeti
paylaşır.
"""
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session, aliased

from app import summarize
from app.models import AIResult, File, User


def begin(db: Session, source: File) -> AIResult:
    """Bulut özeti başlarken "processing" kaydı açar; yarım kalmış kayıt varsa onu kullanır."""
    row = db.scalar(
        select(AIResult)
        .where(AIResult.file_id == source.id, AIResult.status.in_(("processing", "failed")))
        .order_by(AIResult.date.desc())
    )
    if row is None:
        row = AIResult(file_id=source.id, status="processing")
        db.add(row)
    else:
        row.status = "processing"
        row.result = None
    db.commit()
    return row


def fail(db: Session, row: AIResult) -> None:
    row.status = "failed"
    db.commit()


def fail_unfinished(db: Session) -> int:
    """Sunucu açılırken yarım kalmış özetleri "başarısız" yapar ve kaç kayıt değiştiğini döner."""
    changed = db.execute(
        update(AIResult).where(AIResult.status == "processing").values(status="failed")
    ).rowcount
    db.commit()
    return changed or 0


def finish(db: Session, source: File, text: str, row: AIResult | None = None) -> AIResult:
    """Özeti "done" olarak kaydeder."""
    if row is None:
        row = AIResult(file_id=source.id)
        db.add(row)
    row.status = "done"
    row.result = text
    row.content_hash = source.content_hash
    row.date = datetime.now(timezone.utc)
    db.commit()
    return row


def _owned(user: User):
    """Kullanıcının tamamlanmış özetleri."""
    owner = aliased(File)
    return (
        select(AIResult)
        .join(owner, owner.id == AIResult.file_id)
        .where(owner.user_id == user.id, AIResult.status == "done")
    )


def count_summaries(db: Session, user: User) -> int:
    """Kullanıcının tamamlanmış özet sayısı."""
    return db.scalar(select(func.count()).select_from(_owned(user).subquery())) or 0


def find_summary(db: Session, user: User, content_hash: str | None) -> AIResult | None:
    """Bu içerik için tamamlanmış özet; yoksa None."""
    if not content_hash:
        return None
    return db.scalar(
        _owned(user).where(AIResult.content_hash == content_hash).order_by(AIResult.date, AIResult.id).limit(1)
    )


def delete_summary(db: Session, user: User, content_hash: str | None) -> bool:
    """Bu içeriğin özetini siler. Silindiyse True."""
    if not content_hash:
        return False
    owner = aliased(File)
    ids = list(
        db.scalars(
            select(AIResult.id)
            .join(owner, owner.id == AIResult.file_id)
            .where(owner.user_id == user.id, AIResult.content_hash == content_hash)
        )
    )
    if not ids:
        return False
    db.execute(delete(AIResult).where(AIResult.id.in_(ids)))
    db.commit()
    return True


def is_truncated(text: str | None) -> bool:
    """Özet dosyanın yalnızca ilk bölümünden mi çıkarıldı."""
    return bool(text) and any(note.strip() in text for note in summarize.truncated_notes())


@dataclass
class SummaryItem:
    """AI Sonuçlarım'daki bir özet ve kaynak dosyası."""

    row: AIResult
    file: File


def list_summaries(db: Session, user: User) -> list[SummaryItem]:
    """Kullanıcının özetleri, en yenisi önce. Kaynak dosyası çöpteyse aynı içerikli başka bir dosya kullanılır; yoksa özet
    listede görünmez.
    """
    rows = list(db.scalars(_owned(user).order_by(AIResult.date.desc(), AIResult.id)))
    if not rows:
        return []
    hashes = {row.content_hash for row in rows if row.content_hash}
    files = list(
        db.scalars(
            select(File)
            .where(
                File.user_id == user.id,
                File.status == "ready",
                File.deleted_at.is_(None),
                (File.id.in_([row.file_id for row in rows])) | (File.content_hash.in_(hashes)),
            )
            .order_by(File.created_at, File.id)
        )
    )
    by_id = {f.id: f for f in files}
    by_hash: dict[str, File] = {}
    for f in files:
        if f.content_hash:
            by_hash.setdefault(f.content_hash, f)
    items: list[SummaryItem] = []
    for row in rows:
        file = by_id.get(row.file_id) or by_hash.get(row.content_hash or "")
        if file is not None:
            items.append(SummaryItem(row=row, file=file))
    return items


def settle_deleted_sources(db: Session, user: User, doomed: set[uuid.UUID]) -> None:
    """Kalıcı silinecek dosyaların özetlerini düzenler. Aynı içerikli başka dosya varsa özet ona geçer, yoksa silinir.
    """
    if not doomed:
        return
    rows = list(
        db.scalars(select(AIResult).where(AIResult.file_id.in_(list(doomed)), AIResult.status == "done"))
    )
    for row in rows:
        if not row.content_hash:
            continue
        survivor = db.scalar(
            select(File.id)
            .where(
                File.user_id == user.id,
                File.content_hash == row.content_hash,
                File.id.not_in(list(doomed)),
            )
            .order_by(File.deleted_at.is_not(None), File.created_at)
            .limit(1)
        )
        if survivor is not None:
            row.file_id = survivor
    db.flush()
