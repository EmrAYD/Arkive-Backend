"""Asistan: dosyalar hakkındaki sorulara (son yüklenenler, PDF'ler, resimler, özetlenmiş belgeler...) cevap veren sorgu.

Uygulama soruyu kendisi çözümler ve buraya yapılandırılmış bir sorgu gönderir; burada dosyalar türüne, özet durumuna,
tarihine, adına ve içeriğine göre süzülüp sıralanır. Türler uygulamadaki sınıflandırmayla (FileKind) aynıdır: önce
MIME türüne, MIME türü yoksa ya da genelse (application/octet-stream) uzantıya bakılır.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import text_index
from app.models import File, FileText, Folder, User
from app.routers.search import _content_match

Kind = Literal["image", "video", "audio", "pdf", "text", "word", "excel", "presentation", "document", "archive", "other"]
Sort = Literal["newest", "oldest", "largest", "smallest", "name"]

DOCUMENT_KINDS = frozenset({"pdf", "text", "word", "excel", "presentation", "document"})
""""belge" denince bunların hepsi istenir."""

_ARCHIVE_MARKERS = ("zip", "rar", "7z", "tar", "gzip", "compressed")
_DOCUMENT_MIMES = frozenset({
    "application/rtf", "text/rtf", "application/x-rtf", "text/richtext",
    "application/vnd.oasis.opendocument.text", "application/vnd.oasis.opendocument.text-template",
    "application/vnd.oasis.opendocument.graphics", "application/vnd.oasis.opendocument.graphics-template",
    "application/epub+zip", "multipart/related", "application/x-mimearchive",
})
_EXTENSIONS = {
    "image": {"jpg", "jpeg", "jfif", "png", "gif", "webp", "bmp", "heic", "heif", "tif", "tiff", "svg", "avif", "jxl",
              "dng"},
    "video": {"mp4", "mov", "mkv", "avi", "webm", "3gp", "m4v", "wmv"},
    "audio": {"mp3", "wav", "m4a", "aac", "ogg", "opus", "flac", "amr", "wma"},
    "pdf": {"pdf"},
    "document": {"rtf", "odt", "ott", "odg", "otg", "epub", "mht", "mhtml"},
    "text": {"txt", "md", "csv", "log", "json", "xml", "html", "htm"},
    "word": {"doc", "docx", "dot", "dotx"},
    "excel": {"xls", "xlsx", "xlsm", "ods"},
    "presentation": {"ppt", "pptx", "pps", "ppsx", "odp"},
    "archive": {"zip", "rar", "7z", "tar", "gz", "tgz", "bz2", "xz"},
}


def file_kind(name: str, mime_type: str | None) -> str:
    """Dosyanın türü; uygulamadaki FileKind ile aynı kurallar."""
    mime = (mime_type or "").lower()
    if mime and mime != "application/octet-stream":
        if mime.startswith("image/"):
            return "image"
        if mime.startswith("video/"):
            return "video"
        if mime.startswith("audio/"):
            return "audio"
        if mime == "application/pdf":
            return "pdf"
        if mime in _DOCUMENT_MIMES:
            return "document"
        if mime.startswith("text/"):
            return "text"
        if "word" in mime:
            return "word"
        if "excel" in mime or "spreadsheet" in mime:
            return "excel"
        if "powerpoint" in mime or "presentation" in mime:
            return "presentation"
        if "opendocument" in mime:
            return "document"
        if any(m in mime for m in _ARCHIVE_MARKERS):
            return "archive"
        return "other"
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    for kind, exts in _EXTENSIONS.items():
        if ext in exts:
            return kind
    return "other"


def wanted_kinds(kinds: list[str]) -> set[str]:
    """İstenen türler; "document" bütün belge türlerini kapsar. Boşsa her tür."""
    out: set[str] = set()
    for kind in kinds:
        out |= DOCUMENT_KINDS if kind == "document" else {kind}
    return out


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


@dataclass
class FileQuery:
    kinds: list[str] = field(default_factory=list)
    has_summary: bool | None = None
    favorite: bool | None = None
    since: datetime | None = None
    until: datetime | None = None
    text: str | None = None
    sort: str = "newest"
    limit: int = 10


@dataclass
class FileMatches:
    total: int
    total_size: int
    files: list[File]


def _content_ids(db: Session, user: User, words: list[str]) -> set[uuid.UUID]:
    """İçinde bütün kelimeler geçen dosyalar (aramadaki içerik eşleşmesiyle aynı: kelime başından)."""
    postgres = db.get_bind().dialect.name == "postgresql"
    return set(db.scalars(
        select(File.id)
        .join(FileText, FileText.file_id == File.id)
        .where(
            File.user_id == user.id,
            File.deleted_at.is_(None),
            FileText.status == text_index.INDEXED,
            *_content_match(postgres, words),
        )
    ))


_SORTS = {
    "newest": (lambda f: _utc(f.created_at), True),
    "oldest": (lambda f: _utc(f.created_at), False),
    "largest": (lambda f: f.size, True),
    "smallest": (lambda f: f.size, False),
    "name": (lambda f: f.name.lower(), False),
}


def filtered_files(db: Session, user: User, q: FileQuery) -> list[File]:
    """Sorgunun süzgeçlerine uyan bütün hazır dosyalar (çöptekiler hariç), sırasız. Sıralama ve sınır uygulanmaz."""
    query = select(File).where(File.user_id == user.id, File.status == "ready", File.deleted_at.is_(None))
    if q.has_summary is not None:
        query = query.where(File.has_summary if q.has_summary else ~File.has_summary)
    if q.favorite is not None:
        query = query.where(File.favorite.is_(q.favorite))
    files = list(db.scalars(query))

    kinds = wanted_kinds(q.kinds)
    words = text_index.terms(q.text) if q.text else []
    in_content = _content_ids(db, user, words) if words else set()
    since = _utc(q.since) if q.since else None
    until = _utc(q.until) if q.until else None

    def matches(f: File) -> bool:
        if kinds and file_kind(f.name, f.mime_type) not in kinds:
            return False
        created = _utc(f.created_at)
        if since is not None and created < since:
            return False
        if until is not None and created >= until:
            return False
        if words:
            folded = text_index.fold(f.name)
            if not all(w in folded for w in words) and f.id not in in_content:
                return False
        return True

    return [f for f in files if matches(f)]


def find_files(db: Session, user: User, q: FileQuery) -> FileMatches:
    """Sorguya uyan hazır dosyalar (çöptekiler hariç): sayısı, toplam boyutu ve sıralanmış ilk [q.limit] tanesi."""
    matched = filtered_files(db, user, q)
    key, reverse = _SORTS.get(q.sort, _SORTS["newest"])
    matched.sort(key=lambda f: f.name.lower())  # eşitlerde ada göre
    matched.sort(key=key, reverse=reverse)
    return FileMatches(len(matched), sum(f.size for f in matched), matched[: q.limit])


def folder_paths(db: Session, user: User):
    """Klasör kimliğinden, kökten başlayan klasör adları listesine çeviren işlev."""
    folders = {f.id: f for f in db.scalars(select(Folder).where(Folder.user_id == user.id))}

    def path_of(folder_id: uuid.UUID | None) -> list[str]:
        names: list[str] = []
        seen: set[uuid.UUID] = set()
        while folder_id is not None and folder_id in folders and folder_id not in seen:
            seen.add(folder_id)
            names.append(folders[folder_id].name)
            folder_id = folders[folder_id].parent_id
        return names[::-1]

    return path_of
