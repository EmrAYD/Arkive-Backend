"""Yapay zeka özetlerinin kaydı: ER diyagramındaki AI-Results satırı ve özetin PDF dosyası.

Özet kaydı `ai_results` tablosundadır (kaynak dosya + durum + özeti üreten model + sonuç dosyası). Aynı içerikli
(files.content_hash) dosyalar bu kaydı paylaşır, böylece yeniden yüklenen aynı dosya tekrar özetlenmez. Özetin metni
veritabanında tutulmaz: `files` tablosuna "<ad> - özet.pdf" dosyası olarak yazılır ve gerektiğinde oradan okunur
([summary_text]). Dosya (şablonu uygulamadaki ayardan gelir, bkz. summary_pdf.py): "AI Sonuçlarım" sayfasının en üstünde durur (klasörsüz); kullanıcı isterse
sayfadaki klasörlere taşır. Normal bir dosya gibi indirilir, yeniden adlandırılır, silinir; kotadan düşer.
"""
import base64
import binascii
import io
import logging
import re
import uuid

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from app.models import AIResult, File, User
from app import summary_pdf
from app.naming import split_extension, unique_file_name
from app.storage import Storage, StorageError

log = logging.getLogger(__name__)

_MAX_NAME = 255

# Telefonda üretilen özetlerin model adı bu ekle biter ("cümle puanlama (telefonda)"); özetin telefonda mı bulutta mı
# üretildiği ([source_of]) buradan anlaşılır.
LOCAL_SUFFIX = "(telefonda)"
LOCAL_DEFAULT_MODEL = "cümle puanlama"
_MODEL_MAX = 200


def local_model_name(model: str | None) -> str:
    """Telefonda üretilen özetin kaydedilecek model adı: her zaman [LOCAL_SUFFIX] ile biter."""
    name = " ".join((model or "").split()) or LOCAL_DEFAULT_MODEL
    if not name.endswith(LOCAL_SUFFIX):
        name = f"{name} {LOCAL_SUFFIX}"
    return name[-_MODEL_MAX:]


def source_of(model: str | None) -> str:
    """'local' (telefonda üretildi) ya da 'cloud' (sunucuda)."""
    return "local" if (model or "").endswith(LOCAL_SUFFIX) else "cloud"


def display_model(model: str | None) -> str | None:
    """API'de gösterilen model adı: [LOCAL_SUFFIX] olmadan (kaynak zaten 'source' alanında yazılı)."""
    if model and model.endswith(LOCAL_SUFFIX):
        return model[: -len(LOCAL_SUFFIX)].rstrip() or None
    return model


# Özet dosyasının metne çevrilirken atılan satırları: başlık, kaynak dosya satırı ve sayfa numaraları (sunucunun ve
# telefonun ürettiği PDF'lerde aynıdır; özet Türkçe ya da İngilizce olabilir) ile düz metin yedeğinin ilk satırı.
_HEADER_LINES = tuple(labels.title for labels in summary_pdf.LABELS.values())
_HEADER_PREFIXES = tuple(labels.source_prefix for labels in summary_pdf.LABELS.values())
_PAGE_NUMBER = re.compile(r"^(?:Sayfa|Page) \d+$")
_BLOCK_START = re.compile(r"^(?:[-•●▪◦]\s|\d{1,2}[.)]\s|Özet:|Önemli noktalar|Summary:|Key points|#)")


def _clean_summary_text(raw: str) -> str:
    """PDF'ten çıkan metni özete çevirir: başlık/sayfa satırları atılır, PDF'in böldüğü satırlar paragrafta birleşir."""
    lines: list[str] = []
    for line in raw.splitlines():
        line = line.strip()
        if (
            not line
            or line in _HEADER_LINES
            or line.startswith(_HEADER_PREFIXES)
            or line.endswith(tuple("- " + title for title in _HEADER_LINES))
            or _PAGE_NUMBER.match(line)
        ):
            if lines and lines[-1] != "":
                lines.append("")
            continue
        if lines and lines[-1] and not _BLOCK_START.match(line) and not lines[-1].endswith((".", ":", "!", "?")):
            lines[-1] += " " + line
        else:
            lines.append(line)
    return "\n".join(lines).strip()


# Özetin metni, PDF dosyasının içinde görünmeyen bir alana (belge kataloğunda bu anahtara) aynen yazılır. Sayfalardan
# geri okunan metin biçimini kaybeder ("Özet:" etiketi başlık olur, madde işaretleri ayrı çizilir); bu alan kaybetmez.
_SUMMARY_KEY = "ArkiveSummary"


def _with_summary(pdf: bytes, summary: str) -> bytes:
    """PDF'e özetin metnini görünmez bir alan olarak ekler. Eklenemezse PDF olduğu gibi döner (metin o zaman
    sayfalardan okunur)."""
    try:
        import pymupdf

        with pymupdf.open(stream=pdf, filetype="pdf") as doc:
            doc.xref_set_key(doc.pdf_catalog(), _SUMMARY_KEY, pymupdf.get_pdf_str(summary))
            return doc.tobytes()
    except Exception:  # noqa: BLE001
        log.warning("Özet metni PDF'e eklenemedi.", exc_info=True)
        return pdf


def _txt_document(source_name: str, summary: str, language: str = "tr") -> str:
    return f"{source_name} - {summary_pdf.labels_for(language).title}\n\n{summary.strip()}\n"


def summary_text(db: Session, storage: Storage | None, row: AIResult) -> str:
    """Kayıtlı özetin metni: sonuç dosyasından okunur (PDF'in içindeki özet alanı; yoksa sayfaların metni, ya da düz
    metin yedeği). Okunamazsa boş metin."""
    if storage is None or row.result_file_id is None:
        return ""
    file = db.get(File, row.result_file_id)
    if file is None:
        return ""
    try:
        data = storage.read_object(file.storage_key, MAX_CLIENT_PDF_BYTES * 4)
    except (StorageError, ValueError):
        log.warning("Özet dosyası okunamadı: %s", file.id, exc_info=True)
        return ""
    if (file.mime_type or "").startswith("text/"):
        text = data.decode("utf-8", errors="replace")
        _, sep, body = text.partition("\n\n")  # ilk satır başlıktır ([_txt_document])
        return (body if sep else text).strip()
    try:
        import pymupdf

        with pymupdf.open(stream=data, filetype="pdf") as doc:
            kind, value = doc.xref_get_key(doc.pdf_catalog(), _SUMMARY_KEY)
            if kind == "string" and value.strip():
                return value
            return _clean_summary_text("\n".join(page.get_text() for page in doc))
    except Exception:  # noqa: BLE001  (bozuk PDF: PyMuPDF çeşitli hatalar atabilir)
        log.warning("Özet dosyası metne çevrilemedi: %s", file.id, exc_info=True)
        return ""


def _file_name(source_name: str, extension: str, language: str = "tr") -> str:
    """Sonuç dosyasının adı: "notlar - özet.pdf" (İngilizce özette "notes - summary.pdf")."""
    stem, _ = split_extension(source_name)
    suffix = f" - {summary_pdf.labels_for(language).file_suffix}.{extension}"
    return stem[: max(_MAX_NAME - len(suffix), 1)] + suffix


MAX_CLIENT_PDF_BYTES = 5 * 1024 * 1024


def client_pdf(pdf_base64: str | None) -> bytes | None:
    """Telefonun gönderdiği özet PDF'i geçerliyse baytları, değilse None (o zaman sunucu kendisi üretir).

    Geçerlilik: base64 çözülür, boyut sınırı aşılmaz, "%PDF-" ile başlar ve en az bir sayfası okunabilir."""
    if not pdf_base64:
        return None
    try:
        data = base64.b64decode(pdf_base64, validate=True)
        if not data.startswith(b"%PDF-") or len(data) > MAX_CLIENT_PDF_BYTES:
            return None
        import pymupdf

        with pymupdf.open(stream=data, filetype="pdf") as doc:
            encrypted = doc.needs_pass or bool((doc.metadata or {}).get("encryption"))
            return data if not encrypted and doc.page_count >= 1 else None
    except (binascii.Error, ValueError):
        return None
    except Exception:  # noqa: BLE001  (bozuk PDF: PyMuPDF çeşitli hatalar atabilir)
        log.warning("Telefonun gönderdiği özet PDF'i okunamadı; sunucu kendisi üretecek.", exc_info=True)
        return None


def _document(
    source_name: str, summary: str, template: str | None, pdf: bytes | None = None, language: str = "tr"
) -> tuple[bytes, str, str]:
    """Özet dosyasının (içerik, uzantı, mime türü). [pdf]: telefonun ürettiği hazır PDF (görünümü olduğu gibi kullanılır).
    PDF'e özetin metni de görünmez bir alan olarak eklenir ([summary_text] oradan okur). PDF üretilemezse özet yine de
    kaybolmasın diye düz metne düşülür."""
    if pdf is not None:
        return _with_summary(pdf, summary), "pdf", "application/pdf"
    try:
        rendered = summary_pdf.render(source_name, summary, template, language=language)
    except Exception:  # noqa: BLE001  (yazı tipi/kütüphane sorunu özetin kendisini engellememeli)
        log.warning("Özet PDF'i üretilemedi, düz metne düşüldü: %s", source_name, exc_info=True)
        return _txt_document(source_name, summary, language).encode("utf-8"), "txt", "text/plain"
    return _with_summary(rendered, summary), "pdf", "application/pdf"


def save_summary_file(
    db: Session, user: User, storage: Storage, source: File, summary: str, template: str | None = None,
    pdf: bytes | None = None, language: str = "tr",
) -> File | None:
    """Özeti "AI Sonuçlarım" sayfasının en üstüne PDF dosyası olarak yazar ([template]: şablon kimliği, bkz. summary_pdf;
    [language]: özetin dili, PDF'in başlıkları ve dosyanın adı bu dilde olur).

    Depolama hatasında None döner (log'a yazılır); özetin metni yalnızca bu dosyada durduğu için çağıran kaydı
    tamamlamaz.
    """
    try:
        data, extension, mime_type = _document(source.name, summary, template, pdf, language)
        file_id = uuid.uuid4()
        key = f"{user.id}/{file_id}"
        storage.put_object(key, data, mime_type)
        file = File(
            id=file_id,
            user_id=user.id,
            folder_id=None,
            name=unique_file_name(db, user.id, None, _file_name(source.name, extension, language)),
            size=len(data),
            mime_type=mime_type,
            status="ready",
            storage_key=key,
            is_ai_result=True,
        )
        db.add(file)
        db.flush()
        db.execute(update(User).where(User.id == user.id).values(used_storage=User.used_storage + file.size))
        db.commit()
        return file
    except (StorageError, IntegrityError):
        db.rollback()
        log.warning("Özet dosyası oluşturulamadı: %s", source.id, exc_info=True)
        return None


def begin(db: Session, source: File) -> AIResult:
    """Bulutta özetleme başlarken `processing` kaydı açar. Aynı dosyanın yarım kalmış (processing/failed) kaydı varsa
    yenisi açılmaz, o yeniden kullanılır; böylece başarısız denemeler kayıt yığmaz."""
    row = db.scalar(
        select(AIResult)
        .where(AIResult.file_id == source.id, AIResult.status.in_(("processing", "failed")))
        .order_by(AIResult.date.desc())
    )
    if row is None:
        row = AIResult(file_id=source.id, status="processing")
        db.add(row)
    else:
        row.status = "processing"
        row.model = None
    db.commit()
    return row


def fail(db: Session, row: AIResult) -> None:
    row.status = "failed"
    db.commit()


def fail_unfinished(db: Session) -> int:
    """Sunucu açılırken: önceki süreçte yarım kalan ("processing") özetleri "başarısız" yapar. Özetleme işleri bellekte
    tutulduğu için ([app.summary_jobs]) süreç yeniden başlayınca bunları bitirecek iş kalmamıştır; dosyalar yeniden
    özetlenebilir. Kaç kayıt değiştiğini döndürür."""
    changed = db.execute(
        update(AIResult).where(AIResult.status == "processing").values(status="failed")
    ).rowcount
    db.commit()
    return changed or 0


def finish(
    db: Session,
    source: File,
    *,
    model: str | None,
    result_file: File,
    row: AIResult | None = None,
) -> AIResult:
    """Üretilen özeti `ai_results` satırına `done` olarak yazar ([row] yoksa yeni satır açılır). [model]: özeti üreten
    model; özetin metni [result_file]'dadır."""
    if row is None:
        row = AIResult(file_id=source.id)
        db.add(row)
    row.status = "done"
    row.content_hash = source.content_hash
    row.result_file_id = result_file.id
    row.model = (model or "")[:_MODEL_MAX] or None
    db.commit()
    return row


def count_summaries(db: Session, user: User) -> int:
    """Kullanıcının tamamlanmış özet sayısı (plan sınırı için; bkz. app.plans.SUMMARY_LIMIT_BY_PLAN)."""
    owner = aliased(File)
    return db.scalar(
        select(func.count(AIResult.id))
        .join(owner, owner.id == func.coalesce(AIResult.file_id, AIResult.result_file_id))
        .where(owner.user_id == user.id, AIResult.status == "done")
    ) or 0


def find_summary(db: Session, user: User, content_hash: str | None) -> AIResult | None:
    """Kullanıcının bu içeriğe sahip bir dosyası için tamamlanmış özet (varsa en eskisi)."""
    if not content_hash:
        return None
    owner = aliased(File)
    return db.scalar(
        select(AIResult)
        .join(owner, owner.id == func.coalesce(AIResult.file_id, AIResult.result_file_id))
        .where(owner.user_id == user.id, AIResult.content_hash == content_hash, AIResult.status == "done")
        .order_by(AIResult.date, AIResult.id)
        .limit(1)
    )
