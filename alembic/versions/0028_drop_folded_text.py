"""file_texts.folded kaldırılır

Metnin sadeleştirilmiş kopyası önce trigram aramasında, tam metin aramasından (0024) sonra yalnızca sonuçtaki parçanın
yerini bulmakta kullanılıyordu. Parçanın yeri artık sorgu sırasında, yalnızca listelenecek dosyalarda ve metnin kendisinde
aranıyor; böylece çıkarılan metin veritabanında iki kez tutulmuyor. Kelime listesi (words) ve tam metin dizini değişmez.

PostgreSQL silinen sütunun yerini hemen geri vermez; satırlar yeniden yazıldıkça boşalır. Hemen boşaltmak için:
VACUUM FULL file_texts;

Geri alınırsa sütun eklenip her dosyanın metninden yeniden doldurulur (uygulamanın sadeleştirme kuralıyla).

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-06
"""
import sqlalchemy as sa
from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column("file_texts", "folded")


def downgrade() -> None:
    from app.text_index import fold

    op.add_column("file_texts", sa.Column("folded", sa.Text(), nullable=False, server_default=""))
    bind = op.get_bind()
    ids = bind.execute(sa.text("SELECT file_id FROM file_texts WHERE content <> ''")).scalars().all()
    for file_id in ids:
        content = bind.execute(sa.text("SELECT content FROM file_texts WHERE file_id = :id"), {"id": file_id}).scalar()
        bind.execute(
            sa.text("UPDATE file_texts SET folded = :folded WHERE file_id = :id"), {"folded": fold(content), "id": file_id}
        )
