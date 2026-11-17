"""ai_results.folder_id kaldırılır

Sonucun hangi klasörde durduğu, sonuç dosyasının (ai_results.result_file_id -> files.folder_id) kendi klasörüdür. Ayrı
tutulan folder_id sonuç dosyası taşınınca güncellenmiyordu (bayat kalıyordu) ve hiçbir yerde okunmuyordu.

Geri alınırsa sütun yeniden eklenir ve sonuç dosyalarının klasöründen doldurulur.

Revision ID: 0020
Revises: 0019
Create Date: 2026-11-02
"""
from alembic import op
import sqlalchemy as sa

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def _folder_fk_name() -> str | None:
    for fk in sa.inspect(op.get_bind()).get_foreign_keys("ai_results"):
        if fk["constrained_columns"] == ["folder_id"]:
            return fk["name"]
    return None


def upgrade() -> None:
    fk = _folder_fk_name()
    with op.batch_alter_table("ai_results") as batch:
        if fk:
            batch.drop_constraint(fk, type_="foreignkey")
        batch.drop_index("ix_ai_results_folder_id")
        batch.drop_column("folder_id")


def downgrade() -> None:
    with op.batch_alter_table("ai_results") as batch:
        batch.add_column(sa.Column("folder_id", sa.Uuid(), nullable=True))
        batch.create_foreign_key(
            "ai_results_folder_id_fkey", "folders", ["folder_id"], ["id"], ondelete="CASCADE"
        )
        batch.create_index("ix_ai_results_folder_id", ["folder_id"])
    op.execute(
        "UPDATE ai_results SET folder_id = "
        "(SELECT files.folder_id FROM files WHERE files.id = ai_results.result_file_id)"
    )
