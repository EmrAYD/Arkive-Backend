"""Özet artık dosya değil, ai_results.result'taki tek paragraflık metin: ai_results ER diyagramındaki haline döner

ai_results: ID, Status, Result, Date, FileID (+ Content-Hash). Kaldırılanlar:
- ai_results.result_file_id ve ai_results.model: özetin PDF dosyası ve özeti üreten model artık tutulmaz,
- files.is_ai_result: AI Sonuçlarım sayfası artık dosya değil, özetlerin listesidir.
ai_results.result: özetin metni (düz metin). ai_results.file_id yeniden zorunlu ve ON DELETE CASCADE (0008'deki gibi):
kaynak dosya kalıcı silinirken aynı içerikli başka bir dosya yoksa özet de silinir (varsa kayıt ona devredilir, app.trash).

Veriler:
- Eski özet PDF'leri (files.is_ai_result) ve AI Sonuçlarım klasörleri (folders.location = 'ai_results') çok eski bir
  tarihle çöpe atılır. Bu kayıtların dosyaları depolamada (RustFS) durduğu için migration onları silemez; sunucu
  açılırken çalışan çöp temizliği (app.trash.purge_expired) bekleme süresi çoktan dolmuş sayıp depolamadan, veritabanından
  ve kullanıcının kotasından siler. Kullanıcı çöp kutusunu açarsa da önce bu temizlik çalışır, bu yüzden orada görünmezler.
- Eski özet kayıtları silinir: metinleri yalnızca bu PDF'lerin içindeydi ve yeni biçimde (tek paragraf) değildi. Dosyalar
  yeniden özetlenebilir.

Geri alınırsa sütunlar eski haline gelir; özet kayıtları silinir (eski sürüm metni PDF dosyasında arar), silinen PDF'ler
ve klasörler geri gelmez.

Revision ID: 0022
Revises: 0021
Create Date: 2026-11-18
"""
from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None

# Çöp temizliğinin "bekleme süresi dolmuş" sayacağı kadar eski bir an (kullanıcıların bekleme süresi en çok 365 gün).
_LONG_AGO = datetime(2000, 1, 1, tzinfo=timezone.utc)

_files = sa.table(
    "files",
    sa.column("is_ai_result", sa.Boolean()),
    sa.column("deleted_at", sa.DateTime(timezone=True)),
)
_folders = sa.table(
    "folders",
    sa.column("location", sa.String(16)),
    sa.column("deleted_at", sa.DateTime(timezone=True)),
)


def _fk_name(column: str) -> str | None:
    for fk in sa.inspect(op.get_bind()).get_foreign_keys("ai_results"):
        if fk["constrained_columns"] == [column]:
            return fk["name"]
    return None


def upgrade() -> None:
    # 1. Eski özet PDF'leri ve AI Sonuçlarım klasörleri çöpe (bkz. üstteki açıklama).
    op.execute(sa.update(_files).where(_files.c.is_ai_result.is_(True)).values(deleted_at=_LONG_AGO))
    op.execute(sa.update(_folders).where(_folders.c.location == "ai_results").values(deleted_at=_LONG_AGO))

    # 2. Eski özet kayıtları.
    op.execute("DELETE FROM ai_results")

    # 3. ai_results: ER'deki sütunlar + content_hash.
    file_fk = _fk_name("file_id")
    result_file_fk = _fk_name("result_file_id")
    with op.batch_alter_table("ai_results") as batch:
        if result_file_fk:
            batch.drop_constraint(result_file_fk, type_="foreignkey")
        batch.drop_index("ix_ai_results_result_file_id")
        batch.drop_column("result_file_id")
        batch.drop_column("model")
        batch.add_column(sa.Column("result", sa.Text(), nullable=True))
        if file_fk:
            batch.drop_constraint(file_fk, type_="foreignkey")
        batch.alter_column("file_id", existing_type=sa.Uuid(), nullable=False)
        batch.create_foreign_key("fk_ai_results_file", "files", ["file_id"], ["id"], ondelete="CASCADE")

    # 4. files.is_ai_result
    with op.batch_alter_table("files") as batch:
        batch.drop_column("is_ai_result")


def downgrade() -> None:
    with op.batch_alter_table("files") as batch:
        batch.add_column(sa.Column("is_ai_result", sa.Boolean(), nullable=False, server_default=sa.false()))

    op.execute("DELETE FROM ai_results")
    file_fk = _fk_name("file_id")
    with op.batch_alter_table("ai_results") as batch:
        if file_fk:
            batch.drop_constraint(file_fk, type_="foreignkey")
        batch.alter_column("file_id", existing_type=sa.Uuid(), nullable=True)
        batch.create_foreign_key("fk_ai_results_file", "files", ["file_id"], ["id"], ondelete="SET NULL")
        batch.drop_column("result")
        batch.add_column(sa.Column("model", sa.String(length=200), nullable=True))
        batch.add_column(sa.Column("result_file_id", sa.Uuid(), nullable=True))
        batch.create_foreign_key(
            "fk_ai_results_result_file", "files", ["result_file_id"], ["id"], ondelete="CASCADE"
        )
        batch.create_index("ix_ai_results_result_file_id", ["result_file_id"])
