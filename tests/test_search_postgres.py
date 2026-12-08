"""Tam metin araması gerçek PostgreSQL'de: migration'lar, tsvector sütunu, GIN dizini ve sorgular.

Diğer testler SQLite'ta çalışır ve PostgreSQL'e özgü sorguları denemez. Bu dosya boş bir PostgreSQL veritabanı ister;
verilmezse atlanır. Veritabanındaki her şey silinir:

    $env:TEST_DATABASE_URL = "postgresql+psycopg://postgres:SIFRE@localhost:5432/arkive_test"
    .venv\\Scripts\\python -m pytest tests/test_search_postgres.py
"""
import gzip
import os
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from app import text_index
from app.auth import get_token_claims
from app.config import settings
from app.db import get_db
from app.main import app
from app.models import File, FileText, User
from app.storage import get_optional_storage, get_storage
from conftest import FakeStorage

pytestmark = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL verilmedi")

ROOT = Path(__file__).parent.parent
DATA = Path(__file__).parent / "data"


@pytest.fixture(scope="module")
def pg_factory():
    from alembic import command
    from alembic.config import Config

    url = os.environ["TEST_DATABASE_URL"]
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    previous = settings.database_url
    settings.database_url = url
    try:
        command.upgrade(config, "head")
    finally:
        settings.database_url = previous
    yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    engine.dispose()


@pytest.fixture()
def pg(pg_factory):
    with pg_factory() as db:
        db.execute(text("TRUNCATE users CASCADE"))
        db.commit()

    def override_get_db():
        db = pg_factory()
        try:
            yield db
        finally:
            db.close()

    fake = FakeStorage()
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_storage] = lambda: fake
    app.dependency_overrides[get_optional_storage] = lambda: fake
    app.dependency_overrides[get_token_claims] = lambda: {"uid": "pg-kullanici"}
    yield TestClient(app), fake
    app.dependency_overrides.clear()


def _upload(pg, name, data: bytes, mime="application/octet-stream"):
    client, storage = pg
    r = client.post("/files/init", json={"name": name, "size": len(data), "mime_type": mime})
    assert r.status_code == 201, r.text
    meta = r.json()
    key = meta["upload_url"].removeprefix("https://fake-storage.test/put/")
    storage.objects[key] = len(data)
    storage.contents[key] = data
    assert pg[0].post(f"/files/{meta['file']['id']}/complete").status_code == 200
    return meta["file"]


def _search(pg, q, mode="content"):
    r = pg[0].get("/search", params={"q": q, "mode": mode})
    assert r.status_code == 200, r.text
    return r.json()


def _names(hits):
    return [h["file"]["name"] for h in hits]


def test_migration_creates_a_generated_tsvector_with_a_gin_index(pg, pg_factory):
    with pg_factory() as db:
        generated = db.scalar(text(
            "SELECT attgenerated FROM pg_attribute "
            "WHERE attrelid = 'file_texts'::regclass AND attname = 'search_vector'"
        ))
        index = db.scalar(text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_file_texts_search'"))
        trigram = db.scalar(text("SELECT count(*) FROM pg_indexes WHERE indexname = 'ix_file_texts_folded_trgm'"))
    assert generated == "s"
    assert "USING gin (search_vector)" in index
    assert trigram == 0


def test_full_text_search_matches_word_starts_on_postgres(pg):
    _upload(pg, "rapor.txt", "Yıllık RAPORLARI ve bütçeyi bukucuk küçük kalemlerle inceledik.".encode(), "text/plain")
    _upload(pg, "diger.txt", "Bambaşka bir metin.".encode(), "text/plain")
    assert _names(_search(pg, "rapor")) == ["rapor.txt"]
    assert _names(_search(pg, "yillik butce")) == ["rapor.txt"]
    assert _search(pg, "apor") == []
    assert _search(pg, "rapor bambaska") == []
    hit = _search(pg, "kucuk")[0]
    a, b = hit["snippet_ranges"][0]
    assert hit["snippet"][a:b] == "küçük"
    assert _names(_search(pg, "metin", "all")) == ["diger.txt"]


def test_excel_and_powerpoint_on_postgres(pg):
    _upload(pg, "sayim.xls", (DATA / "tablo.xls").read_bytes(), "application/vnd.ms-excel")
    _upload(pg, "ders.ppt", gzip.decompress((DATA / "sunu.ppt.gz").read_bytes()), "application/vnd.ms-powerpoint")
    assert _names(_search(pg, "kirmizi")) == ["sayim.xls"]
    assert _names(_search(pg, "2026")) == ["sayim.xls"]
    assert _names(_search(pg, "yigin")) == ["ders.ppt"]


def test_search_uses_the_gin_index(pg, pg_factory):
    with pg_factory() as db:
        db.execute(text("SET enable_seqscan = off"))
        plan = "\n".join(db.scalars(text(
            "EXPLAIN SELECT file_id FROM file_texts WHERE search_vector @@ to_tsquery('simple'::regconfig, 'rapor:*')"
        )))
    assert "ix_file_texts_search" in plan


def test_huge_documents_fit_in_the_tsvector(pg, pg_factory):
    words = " ".join(f"kelime{i}x{uuid.uuid4().hex[:6]}" for i in range(120_000))
    _upload(pg, "sozluk.txt", ("aranacak " + words).encode(), "text/plain")
    with pg_factory() as db:
        size = db.scalar(text("SELECT pg_column_size(search_vector) FROM file_texts"))
    assert size < 1024 * 1024
    assert _names(_search(pg, "aranacak")) == ["sozluk.txt"]


def test_rows_from_before_the_migration_are_filled_in(pg, pg_factory):
    f = _upload(pg, "eski.txt", "Kütüphane kartı".encode(), "text/plain")
    with pg_factory() as db:
        db.execute(text("UPDATE file_texts SET words = ''"))
        db.commit()
    assert _search(pg, "kutuphane") == []
    with pg_factory() as db:
        assert text_index.backfill(db, None, 20) == 1
        assert db.get(FileText, uuid.UUID(f["id"])).words == "kutuphane karti"
        user = db.scalar(select(User))
        assert db.scalar(select(File.name).where(File.user_id == user.id)) == "eski.txt"
    assert _names(_search(pg, "kutuphane")) == ["eski.txt"]


def test_folded_text_is_no_longer_stored(pg, pg_factory):
    with pg_factory() as db:
        columns = db.scalars(text(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'file_texts'"
        )).all()
    assert "folded" not in columns and {"content", "words", "search_vector"} <= set(columns)


def test_snippet_is_found_in_the_original_text_on_postgres(pg):
    filler = "Giriş bölümü. " * 20
    body = filler + "ŞEHİRLERARASI yolculuk; İSTANBUL'dan IĞDIR'a café ve naïve notlar, Arapor ve RAPORLAR. " + filler
    _upload(pg, "yol.txt", body.encode(), "text/plain")
    for query, shown in (("sehirlerarasi", "ŞEHİRLERARASI"), ("istanbul", "İSTANBUL"), ("igdir", "IĞDIR"),
                         ("cafe", "café"), ("naive", "naïve"), ("raporlar", "RAPORLAR")):
        [hit] = _search(pg, query)
        a, b = hit["snippet_ranges"][0]
        assert hit["snippet"][a:b] == shown, query
        assert hit["snippet"].startswith("…") and hit["snippet"].endswith("…")


def test_snippets_are_the_same_on_postgres_and_in_python(pg):
    """PostgreSQL'deki düzenli ifade ile Python'daki sadeleştirme aynı yeri bulur."""
    texts = {
        "a.txt": "Önsöz. " * 30 + "Yıllık bütçe RAPORU hazırlandı; ikinci raporda ek tablo var.",
        "b.txt": "Kısa not: Arapor ve rapor.",
        "c.txt": "x" * 500 + " ışık IŞIK Işık",
    }
    for name, body in texts.items():
        _upload(pg, name, body.encode(), "text/plain")
    for query, word in (("rapor", "rapor"), ("isik", "isik")):
        for hit in _search(pg, query):
            body = texts[hit["file"]["name"]]
            pos = text_index.first_position(body, word) + 1
            first = pos - 60 if pos > 60 else 1
            expected = " ".join(body[first - 1 : first - 1 + 200].split())
            assert hit["snippet"].strip("…") == expected, (query, hit["file"]["name"])


def test_every_spelling_of_a_letter_matches_on_postgres(pg_factory):
    """Sadeleştirme tablosundaki her harf ve rakam için düzenli ifade, o harfe dönen bütün yazılışları bulur."""
    table = text_index._variant_table()
    with pg_factory() as db:
        for plain, chars in table.items():
            if not plain.isalnum():
                continue
            args = {"t": " ".join(chars), "p": text_index.pattern(plain)}
            found = db.scalar(text("SELECT regexp_count(:t, :p)"), args)
            assert found == len(chars), plain
        assert db.scalar(text("SELECT regexp_count('ısık isık', :p)"), {"p": text_index.pattern("isik")}) == 2


def test_dropping_folded_can_be_undone(pg, pg_factory):
    from alembic import command
    from alembic.config import Config

    _upload(pg, "geri.txt", "İSTANBUL Şehri".encode(), "text/plain")
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    previous = settings.database_url
    settings.database_url = os.environ["TEST_DATABASE_URL"]
    try:
        command.downgrade(config, "0027")
        with pg_factory() as db:
            assert db.scalar(text("SELECT folded FROM file_texts")) == "istanbul sehri"
        command.upgrade(config, "head")
    finally:
        settings.database_url = previous
    with pg_factory() as db:
        assert db.scalar(text("SELECT count(*) FROM information_schema.columns WHERE column_name = 'folded'")) == 0
