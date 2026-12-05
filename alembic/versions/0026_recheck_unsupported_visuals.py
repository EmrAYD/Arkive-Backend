"""file_vectors: "unsupported" durumundaki dosyalar görsel dizinlemeye yeniden alınır

Eski Office biçimleri (.doc, .xls, .ppt) artık destekleniyor. Bu dosyalar daha önce "unsupported" diye kaydedildiği için
bir daha denenmiyordu; durum satırları silinince arka plandaki dizinleyici onları yeniden işler. Hala desteklenmeyen
türler (ör. .txt) dosya okunmadan yeniden "unsupported" olur. Şema değişmez.

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-05
"""
from alembic import op

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DELETE FROM file_vectors WHERE kind = 'unsupported'")


def downgrade() -> None:
    pass
