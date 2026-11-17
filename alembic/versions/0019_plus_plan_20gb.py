"""Plus planının toplam depolama sınırı 20 GB olur (önceden 100 GB)

Yalnızca subscription_plans tablosundaki Plus satırının storage_limit değeri değişir; tablo ve sütunlar aynı kalır.
Dosya başına sınır (Plus için 2 GB) veritabanında değil, app/plans.py içindeki MAX_FILE_SIZE_BY_PLAN'dadır.

Revision ID: 0019
Revises: 0018
Create Date: 2026-11-02
"""
from alembic import op
import sqlalchemy as sa

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

GB = 1024**3

_plans = sa.table(
    "subscription_plans",
    sa.column("name", sa.String),
    sa.column("storage_limit", sa.BigInteger),
)


def _set_plus_limit(limit: int) -> None:
    op.execute(_plans.update().where(_plans.c.name == "Plus").values(storage_limit=limit))


def upgrade() -> None:
    _set_plus_limit(20 * GB)


def downgrade() -> None:
    _set_plus_limit(100 * GB)
