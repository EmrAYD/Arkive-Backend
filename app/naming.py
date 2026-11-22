"""Dosya adı çakışmalarını çözer: aynı yerde aynı ad varsa ada sayı eklenir."""
import re
import uuid

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import i18n
from app.models import File

_MAX_LEN = 255
_NUMBERED = re.compile(r"^(.*) \((\d+)\)$")


def split_extension(name: str) -> tuple[str, str]:
    """"rapor.pdf" adını ("rapor", ".pdf") olarak ayırır."""
    dot = name.rfind(".")
    if dot <= 0:
        return name, ""
    return name[:dot], name[dot:]


def _compose(stem: str, suffix: str, ext: str) -> str:
    """Eki ve uzantıyı koruyarak adı uzunluk sınırına sığdırır."""
    room = _MAX_LEN - len(suffix) - len(ext)
    return stem[: max(room, 1)] + suffix + ext


def _taken_names(
    db: Session, user_id: uuid.UUID, folder_id: uuid.UUID | None, exclude_id: uuid.UUID | None
) -> set[str]:
    """Hedefte kullanılan dosya adları; çöptekiler ve başarısız yüklemeler sayılmaz."""
    query = select(func.lower(File.name)).where(
        File.user_id == user_id,
        File.deleted_at.is_(None),
        File.status.in_(("uploading", "ready")),
    )
    query = query.where(File.folder_id.is_(None) if folder_id is None else File.folder_id == folder_id)
    if exclude_id is not None:
        query = query.where(File.id != exclude_id)
    return set(db.scalars(query))


def unique_file_name(
    db: Session,
    user_id: uuid.UUID,
    folder_id: uuid.UUID | None,
    name: str,
    exclude_id: uuid.UUID | None = None,
    restored: bool = False,
) -> str:
    """Hedefte çakışmayan bir ad döner. [restored] True ise sayı yerine "(geri yüklendi)" eklenir."""
    taken = _taken_names(db, user_id, folder_id, exclude_id)
    if name.lower() not in taken:
        return name

    stem, ext = split_extension(name)
    if not restored:
        match = _NUMBERED.match(stem)
        if match:
            stem = match.group(1)

    n = 1
    while True:
        if restored:
            suffix = i18n.restored_suffix(n)
        else:
            suffix = f" ({n})"
        candidate = _compose(stem, suffix, ext)
        if candidate.lower() not in taken:
            return candidate
        n += 1
