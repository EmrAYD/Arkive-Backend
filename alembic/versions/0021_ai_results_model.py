"""ai_results.result (JSON) yerine ai_results.model: kayıtta yalnızca özeti üreten model tutulur

Eskiden `result` JSON'unda özetin metni, kaynağı (local/cloud), modeli ve kısaltılıp kısaltılmadığı dururdu. Artık:
- özetin metni yalnızca sonuç dosyasındadır (result_file_id, "<ad> - özet.pdf"); gerektiğinde oradan okunur,
- kaynak modelin adından çıkar (telefonda üretilenlerin adı "(telefonda)" ile biter),
- "kısaltıldı" bilgisi özetin sonundaki nottan çıkar.
Yükseltmede eski kayıtların model adı JSON'dan taşınır (telefonda üretilenlere "(telefonda)" eki eklenir). Sonuç
dosyası hiç yazılamamış eski "done" kayıtların (depolama hatası) metni başka hiçbir yerde olmadığından bu kayıtlar
"failed" yapılır: dosya yeniden özetlenebilir.

Geri alınırsa `result` sütunu yeniden eklenir ve model ile kaynak geri yazılır; özetin metni ise veritabanına geri
gelmez (boş kalır), çünkü metin artık yalnızca sonuç dosyasındadır.

Revision ID: 0021
Revises: 0020
Create Date: 2026-11-03
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
_LOCAL_SUFFIX = "(telefonda)"

_ai = sa.table(
    "ai_results",
    sa.column("id", sa.Uuid()),
    sa.column("result", _JSON),
    sa.column("model", sa.String(200)),
    sa.column("status", sa.String(16)),
    sa.column("result_file_id", sa.Uuid()),
)


def upgrade() -> None:
    with op.batch_alter_table("ai_results") as batch:
        batch.add_column(sa.Column("model", sa.String(length=200), nullable=True))
    bind = op.get_bind()
    rows = bind.execute(sa.select(_ai.c.id, _ai.c.result, _ai.c.status, _ai.c.result_file_id)).mappings().all()
    for row in rows:
        data = row["result"] or {}
        model = " ".join(str(data.get("model") or "").split())
        if data.get("source") == "local":
            model = model or "cümle puanlama"
            if not model.endswith(_LOCAL_SUFFIX):
                model = f"{model} {_LOCAL_SUFFIX}"
        values = {"model": model[-200:] or None}
        if row["status"] == "done" and row["result_file_id"] is None:
            values["status"] = "failed"
        if values.get("status", row["status"]) != "done":
            values["model"] = None  # model yalnızca tamamlanmış özette yazılıdır
        bind.execute(sa.update(_ai).where(_ai.c.id == row["id"]).values(**values))
    with op.batch_alter_table("ai_results") as batch:
        batch.drop_column("result")


def downgrade() -> None:
    with op.batch_alter_table("ai_results") as batch:
        batch.add_column(sa.Column("result", _JSON, nullable=True))
    bind = op.get_bind()
    for row in bind.execute(sa.select(_ai.c.id, _ai.c.model, _ai.c.status)).mappings().all():
        if row["status"] == "pending" or row["status"] == "processing":
            continue  # eskiden de boştu
        if row["status"] == "failed":
            result = {"kind": "summary", "error": "Özet oluşturulamadı."}
            bind.execute(sa.update(_ai).where(_ai.c.id == row["id"]).values(result=result))
            continue
        model = row["model"]
        source = "local" if (model or "").endswith(_LOCAL_SUFFIX) else "cloud"
        if source == "local":
            model = model[: -len(_LOCAL_SUFFIX)].rstrip() or None
        result = {"kind": "summary", "summary": "", "source": source, "model": model, "truncated": False}
        bind.execute(sa.update(_ai).where(_ai.c.id == row["id"]).values(result=result))
    with op.batch_alter_table("ai_results") as batch:
        batch.drop_column("model")
