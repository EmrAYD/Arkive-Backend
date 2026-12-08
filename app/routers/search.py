"""Arama: dosya ve klasör adlarında, dosyaların içinde.

İçerik araması PostgreSQL'de tam metin aramasıyla (tsvector + GIN dizini) yapılır: her kelime için o kelimeyle başlayan
bir sözcük aranır ("rapor" -> "raporları"). Testlerdeki SQLite'ta aynı kural kelime listesinde LIKE ile uygulanır.
Sonuçta gösterilen parçanın yeri yalnızca listelenecek dosyalarda, metnin kendisinde aranır.
"""
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import case, func, literal, literal_column, select
from sqlalchemy.orm import Session

from app import text_index
from app.auth import get_current_user
from app.db import get_db
from app.models import File, FileText, Folder, User
from app.schemas import FileOut, FolderOut, SearchHitOut

router = APIRouter(prefix="/search", tags=["search"])

_SNIPPET_BEFORE = 60
_SNIPPET_LENGTH = 200


def _paths(folders: list[Folder]):
    by_id = {f.id: f for f in folders}

    def path_of(folder_id: uuid.UUID | None) -> list[str]:
        names: list[str] = []
        seen: set[uuid.UUID] = set()
        while folder_id is not None and folder_id in by_id and folder_id not in seen:
            seen.add(folder_id)
            folder = by_id[folder_id]
            names.append(folder.name)
            folder_id = folder.parent_id
        return names[::-1]

    return path_of


def _name_match(name: str, words: list[str]) -> tuple[int, list[list[int]]] | None:
    folded = text_index.fold(name)
    if not all(w in folded for w in words):
        return None
    return (0 if folded.startswith(words[0]) else 1), text_index.ranges(name, words)


_SEARCH_VECTOR = literal_column("file_texts.search_vector")
_SIMPLE = literal_column("'simple'::regconfig")


def _content_match(postgres: bool, words: list[str]) -> list:
    """Her kelimeyle başlayan bir sözcüğü olan dosyalar."""
    if postgres:
        return [_SEARCH_VECTOR.op("@@")(func.to_tsquery(_SIMPLE, text_index.tsquery(words)))]
    padded = literal(" ") + FileText.words + literal(" ")
    return [padded.like(f"% {w}%") for w in words]


def _snippet_start(anchor: str):
    """Parçanın başladığı yer (1'den başlar): kelimenin metinde bir sözcüğün başında ilk geçtiği yerin biraz öncesi.

    Metin sadeleştirilmeden, kelimenin her yazılışını bulan düzenli ifadeyle aranır ([text_index.pattern]).
    """
    pattern = text_index.pattern(anchor)
    at_word = func.regexp_instr(FileText.content, literal("\\m" + pattern))
    pos = case((at_word > 0, at_word), else_=func.regexp_instr(FileText.content, literal(pattern)))
    return case((pos > _SNIPPET_BEFORE, pos - _SNIPPET_BEFORE), else_=1)


def _python_snippets(db: Session, ids: list[uuid.UUID], anchor: str):
    """SQLite'ta (testlerde) parçalar Python'da kesilir."""
    query = (
        select(File, FileText.content)
        .join(FileText, FileText.file_id == File.id)
        .where(File.id.in_(ids))
        .order_by(File.created_at.desc())
    )
    for file, content in db.execute(query):
        pos = text_index.first_position(content, anchor) + 1
        first = pos - _SNIPPET_BEFORE if pos > _SNIPPET_BEFORE else 1
        yield file, first, content[first - 1 : first - 1 + _SNIPPET_LENGTH], len(content)


def _content_hits(db: Session, user: User, words: list[str], limit: int):
    """İçinde bütün kelimeler geçen dosyalar (en yeni önce) ve her biri için kelimenin geçtiği yerden bir parça.

    Önce dizinden eşleşen dosyalar bulunur; parçanın yeri yalnızca listelenecek dosyalarda aranır.
    """
    postgres = db.get_bind().dialect.name == "postgresql"
    ids = db.scalars(
        select(File.id)
        .join(FileText, FileText.file_id == File.id)
        .where(
            File.user_id == user.id,
            File.status == "ready",
            File.deleted_at.is_(None),
            FileText.status == text_index.INDEXED,
            *_content_match(postgres, words),
        )
        .order_by(File.created_at.desc())
        .limit(limit)
    ).all()
    if not ids:
        return
    anchor = max(words, key=len)
    if postgres:
        positions = (
            select(FileText.file_id.label("file_id"), _snippet_start(anchor).label("start"))
            .where(FileText.file_id.in_(ids))
            .cte("positions")
            .prefix_with("MATERIALIZED", dialect="postgresql")
        )
        rows = db.execute(
            select(
                File, positions.c.start, func.substr(FileText.content, positions.c.start, _SNIPPET_LENGTH),
                func.length(FileText.content),
            )
            .join(positions, positions.c.file_id == File.id)
            .join(FileText, FileText.file_id == File.id)
            .order_by(File.created_at.desc())
        ).all()
    else:
        rows = list(_python_snippets(db, ids, anchor))
    for file, first, snippet, length in rows:
        text = " ".join(snippet.split())
        prefix = "…" if first > 1 else ""
        suffix = "…" if first - 1 + len(snippet) < length else ""
        text = prefix + text + suffix
        yield file, text, text_index.ranges(text, words, word_start=True)


@router.get("", response_model=list[SearchHitOut])
def search(
    q: str = Query(max_length=200, description="Aranan kelimeler; büyük/küçük harf ve Türkçe harfler fark etmez"),
    mode: Literal["all", "name", "content"] = Query(default="all"),
    limit: int = Query(default=50, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[SearchHitOut]:
    """Dosya ve klasörlerin adlarında, dosyaların içinde arar. Önce adı eşleşenler, sonra yalnızca içeriği eşleşenler."""
    words = text_index.terms(q)
    if sum(len(w) for w in words) < 2:
        return []
    folders = db.scalars(select(Folder).where(Folder.user_id == user.id, Folder.deleted_at.is_(None))).all()
    path_of = _paths(folders)
    hits: list[SearchHitOut] = []
    by_file: dict[uuid.UUID, SearchHitOut] = {}

    if mode in ("all", "name"):
        named: list[tuple[int, str, SearchHitOut]] = []
        for folder in folders:
            match = _name_match(folder.name, words)
            if match:
                hit = SearchHitOut(
                    type="folder", folder=FolderOut.model_validate(folder), path=path_of(folder.parent_id),
                    name_ranges=match[1],
                )
                named.append((match[0], folder.name.lower(), hit))
        files = db.scalars(
            select(File).where(File.user_id == user.id, File.status == "ready", File.deleted_at.is_(None))
        ).all()
        for file in files:
            match = _name_match(file.name, words)
            if match:
                hit = SearchHitOut(
                    type="file", file=FileOut.model_validate(file), path=path_of(file.folder_id), name_ranges=match[1],
                )
                named.append((match[0] + 2, file.name.lower(), hit))
                by_file[file.id] = hit
        named.sort(key=lambda t: (t[0], t[1]))
        hits = [h for _, _, h in named[:limit]]
        by_file = {h.file.id: h for h in hits if h.file is not None}

    if mode in ("all", "content"):
        for file, snippet, snippet_ranges in _content_hits(db, user, words, limit):
            if file.id in by_file:
                by_file[file.id].snippet = snippet
                by_file[file.id].snippet_ranges = snippet_ranges
                continue
            hits.append(
                SearchHitOut(
                    type="file", file=FileOut.model_validate(file), path=path_of(file.folder_id),
                    snippet=snippet, snippet_ranges=snippet_ranges,
                )
            )
    return hits
