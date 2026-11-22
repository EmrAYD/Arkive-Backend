"""Çöp kutusu: çöpe atma, geri yükleme, kalıcı silme ve süresi dolanları temizleme."""
import logging
import math
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import case, delete, func, or_, select, update
from sqlalchemy.orm import Session, aliased

from app import ai_results, i18n
from app.models import File, Folder, User
from app.naming import unique_file_name
from app.storage import Storage, StorageError

log = logging.getLogger(__name__)

_CHUNK = 500


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime) -> datetime:
    """Tarihi UTC'ye çevirir; SQLite saat dilimsiz döner."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def purge_at(deleted_at: datetime, retention_days: int) -> datetime:
    return as_utc(deleted_at) + timedelta(days=retention_days)


def days_left(deleted_at: datetime, retention_days: int, now: datetime | None = None) -> int:
    """Kalıcı silinmeye kalan gün."""
    remaining = purge_at(deleted_at, retention_days) - (now or utcnow())
    return max(0, math.ceil(remaining.total_seconds() / 86400))


def _tree(root_ids: list[uuid.UUID]):
    """Klasörlerin ve tüm alt klasörlerinin kimlikleri."""
    tree = select(Folder.id).where(Folder.id.in_(root_ids)).cte("tree", recursive=True)
    parent = tree.alias()
    return tree.union_all(select(Folder.id).where(Folder.parent_id == parent.c.id))


def _chunks(items: list, size: int = _CHUNK):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def trash_file(db: Session, file: File, ts: datetime | None = None) -> None:
    file.deleted_at = ts or utcnow()
    db.commit()


def trash_folder(db: Session, folder: Folder, ts: datetime | None = None) -> None:
    """Klasörü içindekilerle birlikte çöpe atar."""
    ts = ts or utcnow()
    tree = _tree([folder.id])
    db.execute(
        update(Folder)
        .where(Folder.id.in_(select(tree.c.id)), Folder.deleted_at.is_(None))
        .values(deleted_at=ts)
    )
    db.execute(
        update(File)
        .where(File.folder_id.in_(select(tree.c.id)), File.deleted_at.is_(None))
        .values(deleted_at=ts)
    )
    db.commit()


def root_trashed_files(db: Session, user: User) -> list[File]:
    """Doğrudan çöpe atılmış dosyalar."""
    query = (
        select(File)
        .outerjoin(Folder, File.folder_id == Folder.id)
        .where(
            File.user_id == user.id,
            File.deleted_at.is_not(None),
            File.status == "ready",
            or_(
                File.folder_id.is_(None),
                Folder.deleted_at.is_(None),
                Folder.deleted_at != File.deleted_at,
            ),
        )
        .order_by(File.deleted_at.desc(), func.lower(File.name))
    )
    return list(db.scalars(query))


def root_trashed_folders(db: Session, user: User) -> list[Folder]:
    parent = aliased(Folder)
    query = (
        select(Folder)
        .outerjoin(parent, Folder.parent_id == parent.id)
        .where(
            Folder.user_id == user.id,
            Folder.deleted_at.is_not(None),
            or_(
                Folder.parent_id.is_(None),
                parent.deleted_at.is_(None),
                parent.deleted_at != Folder.deleted_at,
            ),
        )
        .order_by(Folder.deleted_at.desc(), func.lower(Folder.name))
    )
    return list(db.scalars(query))


def get_trashed_folder(db: Session, user: User, folder_id: uuid.UUID) -> Folder:
    """Kullanıcının çöpteki klasörü; yoksa 404."""
    folder = db.scalar(
        select(Folder).where(
            Folder.id == folder_id, Folder.user_id == user.id, Folder.deleted_at.is_not(None)
        )
    )
    if folder is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Klasör çöp kutusunda bulunamadı")
    return folder


def trashed_children(db: Session, folder: Folder) -> tuple[list[Folder], list[File]]:
    """Çöpteki klasörün içindekiler: onunla birlikte atılmış alt klasörler ve dosyalar."""
    folders = list(
        db.scalars(
            select(Folder)
            .where(
                Folder.user_id == folder.user_id,
                Folder.parent_id == folder.id,
                Folder.deleted_at == folder.deleted_at,
            )
            .order_by(func.lower(Folder.name))
        )
    )
    files = list(
        db.scalars(
            select(File)
            .where(
                File.user_id == folder.user_id,
                File.folder_id == folder.id,
                File.status == "ready",
                File.deleted_at == folder.deleted_at,
            )
            .order_by(func.lower(File.name))
        )
    )
    return folders, files


def folder_contents(db: Session, folder: Folder) -> tuple[int, int]:
    """Klasörle birlikte atılmış dosyaların sayısı ve toplam boyutu."""
    tree = _tree([folder.id])
    count, size = db.execute(
        select(func.count(File.id), func.coalesce(func.sum(File.size), 0)).where(
            File.folder_id.in_(select(tree.c.id)),
            File.status == "ready",
            File.deleted_at == folder.deleted_at,
        )
    ).one()
    return count, size


def _unique_folder_name(
    db: Session, user_id: uuid.UUID, parent_id: uuid.UUID | None, location: str, name: str
) -> str:
    """Aynı adlı klasör varsa "Ad (geri yüklendi)" gibi yeni bir ad döner."""

    def taken(candidate: str) -> bool:
        query = select(func.count()).select_from(Folder).where(
            Folder.user_id == user_id,
            Folder.deleted_at.is_(None),
            func.lower(Folder.name) == candidate.lower(),
        )
        if parent_id is None:
            query = query.where(Folder.parent_id.is_(None), Folder.location == location)
        else:
            query = query.where(Folder.parent_id == parent_id)
        return db.scalar(query) > 0

    if not taken(name):
        return name
    n = 1
    while True:
        suffix = i18n.restored_suffix(n)
        candidate = name[: 255 - len(suffix)] + suffix
        if not taken(candidate):
            return candidate
        n += 1


def restore(db: Session, user: User, file_ids: list[uuid.UUID], folder_ids: list[uuid.UUID]) -> int:
    """Öğeleri geri yükler ve sayısını döner. Eski klasör yoksa öğe en üste gelir."""
    restored = 0

    folders = list(
        db.scalars(
            select(Folder).where(
                Folder.user_id == user.id,
                Folder.id.in_(folder_ids),
                Folder.deleted_at.is_not(None),
            )
        )
    ) if folder_ids else []
    for folder in folders:
        ts = folder.deleted_at
        parent_id = folder.parent_id
        if parent_id is not None:
            parent = db.get(Folder, parent_id)
            if parent is None or parent.deleted_at is not None:
                parent_id = None
        name = _unique_folder_name(db, user.id, parent_id, folder.location, folder.name)
        db.execute(
            update(Folder)
            .where(Folder.id == folder.id)
            .values(deleted_at=None, parent_id=parent_id, name=name)
        )
        tree = _tree([folder.id])
        db.execute(
            update(Folder)
            .where(Folder.id.in_(select(tree.c.id)), Folder.deleted_at == ts)
            .values(deleted_at=None)
        )
        db.execute(
            update(File)
            .where(File.folder_id.in_(select(tree.c.id)), File.deleted_at == ts)
            .values(deleted_at=None)
        )
        restored += 1
    db.commit()

    files = list(
        db.scalars(
            select(File).where(
                File.user_id == user.id, File.id.in_(file_ids), File.deleted_at.is_not(None)
            )
        )
    ) if file_ids else []
    for file in files:
        if file.folder_id is not None:
            parent = db.get(Folder, file.folder_id)
            if parent is None or parent.deleted_at is not None:
                file.folder_id = None
        file.name = unique_file_name(db, user.id, file.folder_id, file.name, restored=True)
        file.deleted_at = None
        db.flush()
        restored += 1
    db.commit()
    return restored


def hard_delete(
    db: Session,
    user: User,
    storage: Storage | None,
    file_ids: list[uuid.UUID],
    folder_ids: list[uuid.UUID],
) -> int:
    """Dosya ve klasörleri kalıcı olarak siler; depolamadaki nesneleri de siler ve kullanım sayacını düşürür."""
    files: dict[uuid.UUID, File] = {}
    for chunk in _chunks(file_ids):
        for f in db.scalars(select(File).where(File.user_id == user.id, File.id.in_(chunk))):
            files[f.id] = f
    folders: list[Folder] = []
    for chunk in _chunks(folder_ids):
        folders += list(
            db.scalars(select(Folder).where(Folder.user_id == user.id, Folder.id.in_(chunk)))
        )

    if folders:
        tree = _tree([f.id for f in folders])
        for f in db.scalars(select(File).where(File.folder_id.in_(select(tree.c.id)))):
            files[f.id] = f

    if files and storage is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Dosya depolama yapılandırılmamış")

    keys = [f.storage_key for f in files.values()]
    freed = sum(f.size for f in files.values() if f.status in ("ready", "deleted"))
    requested = len(folders) + sum(1 for fid in file_ids if fid in files)

    ai_results.settle_deleted_sources(db, user, set(files))
    for chunk in _chunks(list(files)):
        db.execute(delete(File).where(File.id.in_(chunk)))
    for chunk in _chunks([f.id for f in folders]):
        db.execute(delete(Folder).where(Folder.id.in_(chunk)))
    if freed:
        db.execute(
            update(User)
            .where(User.id == user.id)
            .values(
                used_storage=case((User.used_storage < freed, 0), else_=User.used_storage - freed)
            )
        )
    db.commit()

    for key in keys:
        try:
            storage.delete(key)
        except StorageError:
            log.exception("Nesne silinemedi, sahipsiz kaldı: %s", key)
    return requested


def empty_trash(db: Session, user: User, storage: Storage | None) -> int:
    """Çöp kutusunu boşaltır."""
    files = root_trashed_files(db, user)
    folders = root_trashed_folders(db, user)
    return hard_delete(db, user, storage, [f.id for f in files], [f.id for f in folders])


def purge_expired(
    db: Session, storage: Storage | None, user_id: uuid.UUID | None = None, now: datetime | None = None
) -> int:
    """Süresi dolan öğeleri kalıcı olarak siler ve sayısını döner."""
    now = now or utcnow()
    query = select(User)
    if user_id is not None:
        query = query.where(User.id == user_id)

    total = 0
    for user in list(db.scalars(query)):
        cutoff = now - timedelta(days=user.trash_retention_days)
        folder_ids = list(
            db.scalars(
                select(Folder.id).where(
                    Folder.user_id == user.id,
                    Folder.deleted_at.is_not(None),
                    Folder.deleted_at < cutoff,
                )
            )
        )
        file_ids = list(
            db.scalars(
                select(File.id).where(
                    File.user_id == user.id,
                    File.deleted_at.is_not(None),
                    File.deleted_at < cutoff,
                )
            )
        )
        if not (folder_ids or file_ids):
            continue
        try:
            total += hard_delete(db, user, storage, file_ids, folder_ids)
        except HTTPException:
            db.rollback()
            log.warning("Çöp temizliği atlandı (depolama yapılandırılmamış): %s", user.id)
    return total
