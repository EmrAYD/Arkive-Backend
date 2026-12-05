"""file_vectors: yeni görsel türleri için ilgili dosyalar yeniden dizinlenir

Artık SVG, JPEG XL, ham fotoğraf (DNG, CR2, NEF...), EMF / WMF, ICO, TGA gibi türler ve belgelerdeki SVG / EMF / WMF
çizimleri de okunuyor; hareketli resimlerden (GIF, WebP) birden çok kare, çok sayfalı TIFF'lerden her sayfa alınıyor.
Bu yüzden şu satırlar silinir, arka plandaki dizinleyici bu dosyaları yeniden işler:

- "unsupported", "failed" ve "empty" durum satırları: bu dosyalar artık okunabilir ya da içlerinden yeni parça
  çıkabilir,
- GIF, WebP, TIFF, ham fotoğraf ve belge dosyalarının bütün satırları: daha fazla parça çıkabilir.

Diğer dosyaların (ör. JPEG fotoğraflar, PDF'ler) vektörleri olduğu gibi kalır. Şema değişmez.

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-05
"""
from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None

RECHECK_KINDS = ("unsupported", "failed", "empty")
RECHECK_EXTENSIONS = (
    ".gif", ".webp", ".tif", ".tiff",
    ".dng", ".cr2", ".cr3", ".crw", ".nef", ".nrw", ".arw", ".srf", ".sr2", ".orf", ".rw2", ".raf", ".pef", ".srw",
    ".x3f", ".3fr", ".fff", ".erf", ".kdc", ".dcr", ".mrw", ".mos", ".mef", ".iiq", ".rwl", ".raw",
    ".docx", ".docm", ".dotx", ".dotm", ".pptx", ".pptm", ".ppsx", ".ppsm", ".potx", ".potm", ".xlsx", ".xlsm",
    ".xltx", ".xltm", ".odt", ".ott", ".odp", ".otp", ".ods", ".ots", ".epub",
    ".doc", ".dot", ".xls", ".xlt", ".ppt", ".pps", ".pot",
)


def upgrade() -> None:
    kinds = ", ".join(f"'{kind}'" for kind in RECHECK_KINDS)
    names = " OR ".join(f"lower(name) LIKE '%{ext}'" for ext in RECHECK_EXTENSIONS)
    op.execute(f"DELETE FROM file_vectors WHERE kind IN ({kinds}) OR file_id IN (SELECT id FROM files WHERE {names})")


def downgrade() -> None:
    pass
