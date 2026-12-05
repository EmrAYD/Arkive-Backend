"""file_vectors: görsel arama için dosya parçalarının vektörleri (pgvector)

Her satır bir parçadır: resim dosyası, resimli PDF sayfası, Office/EPUB belgesindeki resim ya da video karesi.
Vektörler EmbeddingGemma 2 ile üretilir (768 boyut). Dosyada vektöre çevrilecek bir şey yoksa ya da dosya okunamadıysa
vektörü boş tek bir satır durumu tutar. PostgreSQL'de pgvector eklentisi açılır ve vektörler kosinüs uzaklığı için HNSW
dizinine konur; eklentinin sunucuya kurulmuş olması gerekir (README > Görsel arama).

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-04
"""
from alembic import op
import sqlalchemy as sa
from pgvector.sqlalchemy import Vector

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None

_DIMENSIONS = 768


def upgrade() -> None:
    postgres = op.get_bind().dialect.name == "postgresql"
    if postgres:
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.create_table(
        "file_vectors",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("file_id", sa.Uuid(), sa.ForeignKey("files.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("position", sa.Integer(), nullable=True),
        sa.Column("embedding", Vector(_DIMENSIONS) if postgres else sa.JSON(), nullable=True),
        sa.CheckConstraint(
            "kind IN ('image', 'page', 'embedded', 'frame', 'empty', 'too_large', 'encrypted', 'unsupported', 'failed')",
            name="ck_file_vectors_kind",
        ),
    )
    op.create_index("ix_file_vectors_file_id", "file_vectors", ["file_id"])
    if postgres:
        op.execute("CREATE INDEX ix_file_vectors_embedding ON file_vectors USING hnsw (embedding vector_cosine_ops)")
    else:
        op.create_index("ix_file_vectors_embedding", "file_vectors", ["embedding"])


def downgrade() -> None:
    op.drop_index("ix_file_vectors_embedding", table_name="file_vectors")
    op.drop_index("ix_file_vectors_file_id", table_name="file_vectors")
    op.drop_table("file_vectors")
