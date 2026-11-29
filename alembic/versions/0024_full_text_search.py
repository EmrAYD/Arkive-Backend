"""İçerik araması PostgreSQL tam metin aramasına (tsvector + GIN) geçer; Excel ve PowerPoint yeniden dizinlenir

file_texts.words: dosyanın kelime listesi (backend yazar). PostgreSQL'de search_vector bu listeden üretilir
(GENERATED ... STORED) ve GIN dizinine konur. Eski trigram dizini kaldırılır.

Daha önce dizinlenmiş dosyaların kelime listesi boştur; arka plandaki dizinleyici bunları kayıtlı metinden doldurur
(dosyalar yeniden indirilmez). Excel ve PowerPoint dosyalarının (eski .xls ve .ppt dahil) ve "desteklenmiyor" diye
kaydedilen dosyaların kayıtları silinir; bunlar yeni okuyucularla baştan dizinlenir.

Revision ID: 0024
Revises: 0023
Create Date: 2026-11-29
"""
from alembic import op
import sqlalchemy as sa

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None

_OFFICE_EXTENSIONS = (
    "xls", "xlsx", "xlsm", "xlt", "xltx", "xltm", "ppt", "pptx", "pptm", "pps", "ppsx", "ppsm", "pot", "potx", "potm",
)


def upgrade() -> None:
    op.add_column("file_texts", sa.Column("words", sa.Text(), nullable=False, server_default=""))
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP INDEX IF EXISTS ix_file_texts_folded_trgm")
        op.execute(
            "ALTER TABLE file_texts ADD COLUMN search_vector tsvector "
            "GENERATED ALWAYS AS (to_tsvector('simple'::regconfig, words)) STORED"
        )
        op.execute("CREATE INDEX ix_file_texts_search ON file_texts USING gin (search_vector)")
    office = " OR ".join(f"lower(name) LIKE '%.{ext}'" for ext in _OFFICE_EXTENSIONS)
    op.execute(f"DELETE FROM file_texts WHERE status = 'unsupported' OR file_id IN (SELECT id FROM files WHERE {office})")


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP INDEX IF EXISTS ix_file_texts_search")
        op.execute("ALTER TABLE file_texts DROP COLUMN IF EXISTS search_vector")
        op.execute("CREATE INDEX IF NOT EXISTS ix_file_texts_folded_trgm ON file_texts USING gin (folded gin_trgm_ops)")
    op.drop_column("file_texts", "words")
