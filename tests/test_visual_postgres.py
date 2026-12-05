"""Görsel arama vektörleri gerçek PostgreSQL'de: pgvector eklentisi, vector(768) sütunu, HNSW dizini ve benzerlik sırası.

Diğer testler SQLite'ta çalışır. Bu dosya pgvector kurulu boş bir PostgreSQL veritabanı ister; verilmezse atlanır.
Veritabanındaki her şey silinir:

    $env:TEST_DATABASE_URL = "postgresql+psycopg://postgres:SIFRE@localhost:5432/arkive_test"
    .venv\\Scripts\\python -m pytest tests/test_visual_postgres.py
"""
import io
import os
import uuid
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from app import visual_index
from app.config import settings
from app.models import VECTOR_DIMENSIONS, File, FileVector, User
from conftest import FakeStorage

pytestmark = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL verilmedi")

ROOT = Path(__file__).parent.parent


def _config():
    from alembic.config import Config

    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    return config


@pytest.fixture(scope="module")
def pg_factory():
    from alembic import command

    url = os.environ["TEST_DATABASE_URL"]
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    previous = settings.database_url
    settings.database_url = url
    try:
        command.upgrade(_config(), "head")
    finally:
        settings.database_url = previous
    yield sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    engine.dispose()


@pytest.fixture()
def db(pg_factory):
    with pg_factory() as session:
        session.execute(text("TRUNCATE users CASCADE"))
        session.commit()
        yield session


class ColorEmbedder:
    """Resmin ortalama rengini ilk üç boyuta yazan birim vektör."""

    def images(self, images):
        out = []
        for image in images:
            r, g, b = (sum(c) / len(c) for c in zip(*image.get_flattened_data()))
            vector = [r, g, b] + [0.0] * (VECTOR_DIMENSIONS - 3)
            norm = sum(x * x for x in vector) ** 0.5 or 1.0
            out.append([x / norm for x in vector])
        return out

    def query(self, text):
        raise NotImplementedError


def _png(color) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (200, 200), color).save(buf, "PNG")
    return buf.getvalue()


def _add(db, user, storage, name, data):
    key = str(uuid.uuid4())
    storage.contents[key] = data
    f = File(user_id=user.id, name=name, size=len(data), storage_key=key, status="ready")
    db.add(f)
    db.commit()
    return f


def test_migration_creates_vector_column_and_hnsw_index(db):
    column_type = db.execute(
        text(
            "SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
            "WHERE attrelid = 'file_vectors'::regclass AND attname = 'embedding'"
        )
    ).scalar_one()
    assert column_type == f"vector({VECTOR_DIMENSIONS})"
    index = db.execute(text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_file_vectors_embedding'")).scalar_one()
    assert "USING hnsw" in index and "vector_cosine_ops" in index


def test_unsupported_files_are_rechecked_after_0026(db):
    from alembic import command

    user = User(firebase_uid="pg-eski", email="eski@example.com")
    db.add(user)
    db.commit()
    storage = FakeStorage()
    old = _add(db, user, storage, "eski.ppt", b"ppt")
    text_only = _add(db, user, storage, "yazi.pdf", b"pdf")
    previous = settings.database_url
    settings.database_url = os.environ["TEST_DATABASE_URL"]
    try:
        command.downgrade(_config(), "0025")
        db.add_all(
            [
                FileVector(file_id=old.id, kind="unsupported", position=None, embedding=None),
                FileVector(file_id=text_only.id, kind="empty", position=None, embedding=None),
            ]
        )
        db.commit()
        command.upgrade(_config(), "0026")
        assert db.scalars(select(FileVector.kind)).all() == ["empty"]
    finally:
        command.upgrade(_config(), "head")
        settings.database_url = previous


def test_files_with_new_image_types_are_rechecked_after_0027(db):
    from alembic import command

    user = User(firebase_uid="pg-yeni", email="yeni@example.com")
    db.add(user)
    db.commit()
    storage = FakeStorage()
    rows = {
        "cizim.svg": "unsupported",
        "foto.jxl": "failed",
        "yazi.pdf": "empty",
        "hareketli.GIF": "image",
        "foto.jpg": "image",
        "rapor.docx": "embedded",
        "taranmis.tiff": "image",
        "ham.NEF": "image",
        "kocaman.pdf": "too_large",
    }
    files = {name: _add(db, user, storage, name, b"x") for name in rows}
    previous = settings.database_url
    settings.database_url = os.environ["TEST_DATABASE_URL"]
    try:
        command.downgrade(_config(), "0026")
        db.add_all(FileVector(file_id=files[n].id, kind=k, position=None, embedding=None) for n, k in rows.items())
        db.commit()
        command.upgrade(_config(), "head")
    finally:
        settings.database_url = previous
    left = db.execute(select(File.name, FileVector.kind).join(File, File.id == FileVector.file_id)).all()
    assert sorted(left) == [("foto.jpg", "image"), ("kocaman.pdf", "too_large")]


def test_models_match_migrations():
    from alembic import command

    previous = settings.database_url
    settings.database_url = os.environ["TEST_DATABASE_URL"]
    try:
        command.check(_config())
    finally:
        settings.database_url = previous


def test_vectors_are_stored_and_ranked_by_cosine_distance(db):
    user = User(firebase_uid="pg-gorsel", email="pg@example.com")
    db.add(user)
    db.commit()
    storage = FakeStorage()
    red = _add(db, user, storage, "kirmizi.png", _png((220, 10, 10)))
    green = _add(db, user, storage, "yesil.png", _png((10, 220, 10)))
    note = _add(db, user, storage, "not.txt", b"yazi")
    for f in (red, green, note):
        visual_index.index_file(db, f, storage, ColorEmbedder())
    stored = db.scalars(select(FileVector).where(FileVector.file_id == red.id)).one()
    assert len(stored.embedding) == VECTOR_DIMENSIONS
    assert db.scalars(select(FileVector.kind).where(FileVector.file_id == note.id)).one() == "unsupported"

    query = [0.0, 1.0, 0.1] + [0.0] * (VECTOR_DIMENSIONS - 3)
    ranked = db.execute(
        select(FileVector.file_id)
        .where(FileVector.embedding.is_not(None))
        .order_by(FileVector.embedding.cosine_distance(query))
        .limit(2)
    ).scalars().all()
    assert ranked == [green.id, red.id]


def test_nearest_neighbour_query_uses_the_hnsw_index(db):
    db.execute(text("SET enable_seqscan = off"))
    vector = "[" + ",".join(["0.1"] * VECTOR_DIMENSIONS) + "]"
    plan = "\n".join(
        db.execute(
            text(f"EXPLAIN SELECT id FROM file_vectors ORDER BY embedding <=> '{vector}' LIMIT 5")
        ).scalars()
    )
    assert "ix_file_vectors_embedding" in plan
