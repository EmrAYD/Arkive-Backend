import asyncio
import functools
import logging
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.config import settings
from app.db import get_db
from app.models import AIResult, File, FolderLocation, User
from app.naming import unique_file_name
from app.plans import (
    PLUS_REQUIRED_MESSAGE,
    cloud_summary_allowed,
    current_plan,
    max_file_size,
    summary_limit,
    summary_limit_message,
)
from app import ai_results, i18n, summarize, summary_jobs
from app import trash as trash_logic
from app.routers.folders import get_owned_folder
from app.schemas import (
    DownloadUrlResponse,
    FileInitRequest,
    FileInitResponse,
    FileOut,
    FileUpdate,
    SummarizeIn,
    SummaryIn,
    SummaryOut,
)
from app.storage import Storage, StorageError, get_optional_storage, get_storage

router = APIRouter(prefix="/files", tags=["files"])
log = logging.getLogger(__name__)

# Dosyalar yalnızca "home" konumundaki klasörlere (ya da klasörsüz) yüklenir; "ai_results" sayfası
# yapay zekânın ürettiği sonuçlara ayrılmıştır.
_UPLOAD_LOCATION = "home"


def _get_owned_file(
    db: Session, user: User, file_id: uuid.UUID, include_trashed: bool = False
) -> File:
    """Dosya yalnızca sahibine görünür; başkasınınki için 404 (varlığı bile sızdırılmaz)."""
    # Çöpteki dosya (deleted_at dolu) normal akışta yok sayılır; çöp kutusu işlemleri app/trash.py'dedir.
    # include_trashed: yalnızca okuma uçları (bilgi, indirme adresi) çöpteki dosyayı da açar; çöp kutusunda ön izleme için.
    query = select(File).where(File.id == file_id, File.user_id == user.id)
    if not include_trashed:
        query = query.where(File.deleted_at.is_(None))
    file = db.scalar(query)
    if file is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Dosya bulunamadı")
    return file


def _pending_upload_bytes(db: Session, user_id: uuid.UUID) -> int:
    """Başlatılmış ama henüz tamamlanmamış (ve süresi dolmamış) yüklemelerin toplam boyutu.

    Kota denetimine eklenir; yoksa bir kullanıcı çok sayıda yüklemeyi aynı anda başlatıp
    henüz kullanım sayacına yansımadıkları için sınırı aşabilirdi.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=settings.upload_url_expires_seconds + 60)
    return db.scalar(
        select(func.coalesce(func.sum(File.size), 0)).where(
            File.user_id == user_id, File.status == "uploading", File.created_at > cutoff
        )
    )


@router.post("/init", response_model=FileInitResponse, status_code=status.HTTP_201_CREATED)
def init_upload(
    body: FileInitRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> FileInitResponse:
    """1. adım: yüklemeyi başlatır. Kuralları denetler, kaydı 'uploading' durumunda açar ve
    dosyanın doğrudan RustFS'e yükleneceği süreli, imzalı adresi döner."""
    plan_name, storage_limit = current_plan(db, user)

    if body.size > max_file_size(plan_name):
        raise HTTPException(
            413,
            f"Dosya çok büyük. {plan_name} planında dosya başına en fazla "
            f"{max_file_size(plan_name) // 1024**2} MB yüklenebilir.",
        )

    if user.used_storage + _pending_upload_bytes(db, user.id) + body.size > storage_limit:
        raise HTTPException(
            413, "Depolama alanınız yetersiz."
        )

    if body.folder_id is not None:
        folder = get_owned_folder(db, user, body.folder_id)
        if folder.location != _UPLOAD_LOCATION:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Bu klasöre dosya yüklenemez (AI sonuçları klasörlerine yükleme yapılamaz)",
            )

    file_id = uuid.uuid4()
    file = File(
        id=file_id,
        user_id=user.id,
        folder_id=body.folder_id,
        # Hedefte aynı adlı dosya varsa "ad (1)", "ad (2)"… olur (app/naming.py); istemci adı yanıttan okur.
        name=unique_file_name(db, user.id, body.folder_id, body.name),
        size=body.size,
        mime_type=body.mime_type,
        status="uploading",
        # Nesne adı kullanıcının verdiği dosya adından bağımsızdır: özel karakter, çakışma ve
        # başkasının dosyasının üzerine yazma sorunu olmaz. Dosyanın görünen adı veritabanında durur.
        storage_key=f"{user.id}/{file_id}",
    )
    db.add(file)
    db.commit()

    url = storage.presign_put(
        file.storage_key, body.mime_type, body.size, settings.upload_url_expires_seconds
    )
    return FileInitResponse(
        file=FileOut.model_validate(file),
        upload_url=url,
        upload_headers={"Content-Type": body.mime_type},
        expires_in=settings.upload_url_expires_seconds,
    )


@router.post("/{file_id}/complete", response_model=FileOut)
def complete_upload(
    file_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> File:
    """2. adım: istemci yüklemeyi bitirdiğini bildirir. Backend istemciye güvenmez, nesneyi RustFS'te
    kendisi kontrol eder; ancak orada ve bildirilen boyutta ise dosya 'ready' olur ve kullanım sayacı artar."""
    file = _get_owned_file(db, user, file_id)

    if file.status == "ready":  # tekrar çağrı: sayacı ikinci kez artırmadan aynı sonucu dön
        return file
    if file.status != "uploading":
        raise HTTPException(status.HTTP_409_CONFLICT, "Bu yükleme tamamlanamaz")

    actual = storage.object_size(file.storage_key)
    if actual is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Dosya henüz depolamaya ulaşmamış")
    if actual != file.size:
        storage.delete(file.storage_key)
        file.status = "failed"
        db.commit()
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Yüklenen dosyanın boyutu bildirilenle uyuşmuyor"
        )

    # "Yalnızca hâlâ uploading ise ready yap": aynı anda gelen iki tamamlama isteğinden yalnızca biri
    # satırı değiştirebilir (rowcount == 1), kullanım sayacı da yalnızca onun tarafından artırılır.
    changed = db.execute(
        update(File).where(File.id == file.id, File.status == "uploading").values(status="ready")
    ).rowcount
    if changed == 1:
        db.execute(
            update(User).where(User.id == user.id).values(used_storage=User.used_storage + file.size)
        )
    db.commit()
    _hash_if_summarizable(db, file, storage)
    db.refresh(file)  # has_summary, içerik özeti belli olduktan sonra yeniden hesaplanır
    return file


def _hash_if_summarizable(db: Session, file: File, storage: Storage) -> None:
    """Özetlenebilir türdeki dosyanın içerik özetini çıkarır: aynı içerikle yeniden yüklenen dosya, daha önce
    özetlenmiş kopyasının özetini hemen paylaşsın (AI düğmesi dolu gelsin). Başarısız olması yüklemeyi bozmaz."""
    if file.content_hash is not None or summarize.kind_of(file.name, file.mime_type) is None:
        return
    if file.size > settings.summary_max_file_bytes:
        return
    try:
        _read_and_hash(db, file, storage)
    except (HTTPException, StorageError):
        log.warning("İçerik özeti çıkarılamadı: %s", file.id)


@router.get("", response_model=list[FileOut])
def list_files(
    folder_id: uuid.UUID | None = Query(
        default=None, description="Boşsa klasörsüz (en üst seviyedeki) dosyalar listelenir"
    ),
    favorite: bool = Query(
        default=False,
        description="true ise klasörden bağımsız olarak TÜM favori dosyalar listelenir (folder_id yok sayılır)",
    ),
    location: FolderLocation = Query(
        default=FolderLocation.home,
        description="Yalnızca klasörsüz (folder_id yok) listelemede anlamlı: home = ana sayfanın en üstü, "
        "ai_results = AI Sonuçlarım sayfasının en üstü (yapay zekanın ürettiği dosyalar)",
    ),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[File]:
    """Hazır (yüklemesi tamamlanmış) dosyalar: bir seviyedekiler ya da tüm favoriler."""
    query = select(File).where(
        File.user_id == user.id, File.status == "ready", File.deleted_at.is_(None)
    )
    if favorite:
        query = query.where(File.favorite.is_(True))
    elif folder_id is not None:
        get_owned_folder(db, user, folder_id)  # yoksa / başkasınınsa 404
        query = query.where(File.folder_id == folder_id)
    else:
        query = query.where(
            File.folder_id.is_(None), File.is_ai_result.is_(location == FolderLocation.ai_results)
        )
    return list(db.scalars(query.order_by(func.lower(File.name))))


@router.patch("/{file_id}", response_model=FileOut)
def update_file(
    file_id: uuid.UUID,
    body: FileUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> File:
    """Dosyanın görünen adını, favori durumunu ve/veya klasörünü (taşıma) günceller.

    Yalnızca veritabanındaki kayıt değişir; RustFS'teki nesnenin adı (`<user_id>/<file_id>`)
    değişmez, bu yüzden yeniden adlandırma ve taşıma anlıktır ve dosya içeriğine dokunmaz.
    """
    file = _get_owned_file(db, user, file_id)
    if file.status != "ready":
        raise HTTPException(status.HTTP_409_CONFLICT, "Dosya henüz hazır değil")
    sent = body.model_fields_set

    # Önce doğrula, sonra değiştir: hata verirsek kayıtta yarım değişiklik kalmasın.
    if "folder_id" in sent and body.folder_id is not None:
        folder = get_owned_folder(db, user, body.folder_id)  # yoksa / başkasınınsa 404
        # Normal dosyalar ana sayfa klasörlerine, yapay zeka sonuç dosyaları AI Sonuçlarım klasörlerine taşınır.
        wanted_location = "ai_results" if file.is_ai_result else _UPLOAD_LOCATION
        if folder.location != wanted_location:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Yapay zeka sonuçları yalnızca AI Sonuçlarım klasörlerine taşınabilir"
                if file.is_ai_result
                else "Dosya bu klasöre taşınamaz (AI sonuçları klasörlerine dosya konulamaz)",
            )

    # Yeni konumda aynı adlı başka dosya varsa ad otomatik "ad (1)", "ad (2)"… olur (hem yeniden adlandırmada
    # hem taşımada); dosyanın kendisi karşılaştırmadan hariç tutulur.
    if "name" in sent or "folder_id" in sent:
        target_folder = body.folder_id if "folder_id" in sent else file.folder_id
        wanted = body.name if "name" in sent else file.name
        file.name = unique_file_name(db, user.id, target_folder, wanted, exclude_id=file.id)
    if "folder_id" in sent:
        file.folder_id = body.folder_id
    if "favorite" in sent:
        file.favorite = body.favorite
    db.commit()
    db.refresh(file)
    return file


@router.delete("/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_file(
    file_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    storage: Storage | None = Depends(get_optional_storage),
) -> Response:
    """Hazır dosyayı ÇÖP KUTUSUNA atar (kalıcı silme: `/trash`). Dosya içeriği ve kullanım sayacı, çöpten
    kalıcı silinene (ya da bekleme süresi dolana) kadar olduğu gibi kalır.

    Yarım kalmış ('uploading'/'failed') kayıtlar çöpe değil doğrudan KALICI silinir: istemci iptal/hata
    durumunda kendi açtığı kaydı bu yolla temizler, bunların geri yüklenecek bir içeriği yoktur.
    """
    file = _get_owned_file(db, user, file_id)
    if file.status == "ready":
        trash_logic.trash_file(db, file)
    else:
        trash_logic.hard_delete(db, user, storage, [file.id], [])
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{file_id}", response_model=FileOut)
def get_file(
    file_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> File:
    """Tek dosyanın bilgisi (ön izleme ekranı dosyayı yalnızca id'siyle açar)."""
    file = _get_owned_file(db, user, file_id, include_trashed=True)
    if file.status != "ready":
        raise HTTPException(status.HTTP_409_CONFLICT, "Dosya henüz hazır değil")
    return file


@router.get("/{file_id}/download", response_model=DownloadUrlResponse)
def download_url(
    file_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> DownloadUrlResponse:
    """Dosyayı indirmek için kısa süreli, imzalı adres döner."""
    file = _get_owned_file(db, user, file_id, include_trashed=True)
    if file.status != "ready":
        raise HTTPException(status.HTTP_409_CONFLICT, "Dosya henüz hazır değil")
    return DownloadUrlResponse(
        url=storage.presign_get(file.storage_key, file.name, settings.download_url_expires_seconds),
        expires_in=settings.download_url_expires_seconds,
    )


def _summary_out(db: Session, storage: Storage | None, row: AIResult, text: str | None = None) -> SummaryOut:
    """Özet yanıtı. [text]: az önce üretilen özetin metni; verilmezse sonuç dosyasından okunur (veritabanında yalnızca
    model tutulur). Özetin telefonda mı bulutta mı üretildiği modelin adından, kısaltılıp kısaltılmadığı metinden çıkar."""
    summary = text if text is not None else ai_results.summary_text(db, storage, row)
    return SummaryOut(
        summary=summary,
        source=ai_results.source_of(row.model),
        model=ai_results.display_model(row.model),
        truncated=any(note.strip() in summary for note in summarize.truncated_notes()),
        result_file_id=row.result_file_id,
        created_at=row.date,
    )


def _summarizable_file(db: Session, user: User, file_id: uuid.UUID) -> File:
    """Özetlenebilir (hazır, desteklenen türde, çöpte olmayan) kendi dosyası; değilse uygun hata."""
    file = _get_owned_file(db, user, file_id)
    if file.status != "ready":
        raise HTTPException(status.HTTP_409_CONFLICT, "Dosya henüz hazır değil")
    if file.is_ai_result:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Yapay zeka sonuçları yeniden özetlenemez.")
    if summarize.kind_of(file.name, file.mime_type) is None:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, summarize.UNSUPPORTED_MESSAGE)
    if file.size > settings.summary_max_file_bytes:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "Dosya özetlenemeyecek kadar büyük.")
    return file


def _cached_summary(
    db: Session, user: User, file: File, storage: Storage, *, need_llm: bool = False
) -> tuple[AIResult | None, bytes | None]:
    """(kayıtlı özet, dosya içeriği): dosyanın ya da aynı içerikli bir kopyasının özeti varsa (özet, None); yoksa
    (None, özetlenecek içerik). İçerik özeti ilk kez burada hesaplanıyorsa kopyasının özeti de ancak şimdi aranabilir.
    [need_llm]: bulut yapay zeka yapılandırılmamışsa dosyayı boşuna okumadan 503 verir."""
    existing = ai_results.find_summary(db, user, file.content_hash)
    if existing is not None:
        return existing, None
    if need_llm and not (settings.llm_base_url and settings.llm_model):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Bulut yapay zeka yapılandırılmamış.")
    hash_was_known = file.content_hash is not None
    data = _read_and_hash(db, file, storage)
    if hash_was_known:
        return None, data
    return ai_results.find_summary(db, user, file.content_hash), data


def _read_and_hash(db: Session, file: File, storage: Storage) -> bytes:
    """Dosyanın içeriğini okur ve (henüz yoksa) içerik özetini kaydeder."""
    try:
        data = storage.read_object(file.storage_key, settings.summary_max_file_bytes)
    except ValueError:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "Dosya özetlenemeyecek kadar büyük.")
    if file.content_hash is None:
        file.content_hash = summarize.content_hash(data)
        db.commit()
    return data


def _store_summary(
    db: Session,
    user: User,
    file: File,
    text: str,
    model: str | None,
    storage: Storage,
    ai_row: AIResult,
    template: str | None = None,
    pdf: bytes | None = None,
    language: str = "tr",
) -> AIResult:
    """Özeti "AI Sonuçlarım" sayfasına PDF dosyası olarak koyar ve `ai_results` kaydını tamamlar. [pdf]: telefonun
    ürettiği hazır PDF (yoksa sunucu üretir). Özetin metni yalnızca bu dosyada durur: dosya yazılamazsa kayıt "başarısız"
    olur ve 503 döner (özet kaybolmasın diye istemci yeniden dener)."""
    result_file = ai_results.save_summary_file(db, user, storage, file, text, template, pdf, language=language)
    if result_file is None:
        ai_results.fail(db, ai_row)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Özet kaydedilemedi (depolama hatası). Tekrar deneyin.")
    return ai_results.finish(db, file, model=model, result_file=result_file, row=ai_row)


@router.get("/{file_id}/summary", response_model=SummaryOut)
def get_summary(
    file_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> SummaryOut:
    """Dosyanın kayıtlı özeti (yoksa 404). Aynı içerikli bir kopyanın özeti de bu dosyanın özetidir. Metin, özetin
    sonuç dosyasından okunur."""
    file = _get_owned_file(db, user, file_id, include_trashed=True)
    row = ai_results.find_summary(db, user, file.content_hash)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Bu dosyanın özeti yok")
    return _summary_out(db, storage, row)


def _plan_error(code: str, message: str) -> HTTPException:
    """Planın izin vermediği özetleme: 402, `detail` {code, message}. Uygulama bunu görünce Plus tanıtımını açar.
    [code]: plus_required (bulut özeti Plus'a özel) / summary_limit (ücretsiz plandaki özet sınırı doldu)."""
    return HTTPException(status.HTTP_402_PAYMENT_REQUIRED, {"code": code, "message": message})


def _summary_http_error(e: summarize.SummaryError) -> HTTPException:
    """Özetleme hatasını HTTP hatasına çevirir. Kodlu hatalarda (parola gerekli/yanlış) `detail` {code, message} olur."""
    if e.code:
        return HTTPException(e.status_code, {"code": e.code, "message": e.message})
    return HTTPException(e.status_code, e.message)


@router.post("/{file_id}/summary", response_model=SummaryOut)
async def summarize_file(
    file_id: uuid.UUID,
    request: Request,
    body: SummarizeIn | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> SummaryOut:
    """Dosyayı sunucudaki yapay zekayla özetler ve özeti kaydeder. Dosyanın (ya da aynı içerikli bir kopyasının)
    özeti zaten varsa yeniden üretilmez, kayıtlı özet döner: aynı dosya ikinci kez özetlenemez.

    Uygulama bunu dosya telefonda özetlenemeyecek kadar büyük/uzun olduğunda ya da ayar "Bulut" olduğunda çağırır.
    Dosya sunucuya yeniden yüklenmez; backend onu doğrudan depolamadan okur.

    Bulut özeti Plus planına özeldir: ücretsiz plandaki kullanıcıya 402 döner (`detail.code`: plus_required).

    Parolalı PDF/Word (DOCX, DOC) için gövdede `password` verilir; parola dosyayı bellekte açmak için kullanılır, saklanmaz.
    Parola gerekiyorsa ve yoksa ya da yanlışsa 423 döner (`detail.code`: password_required / password_invalid).

    Özetleme istemcinin bağlantısından bağımsız bir iş olarak çalışır ([app.summary_jobs]): uygulama arka plana alınır
    ya da kapatılırsa (bağlantı koparsa) iş sürer ve sonuç kaydedilir. Aynı dosya için yeniden gelen istek yeni iş
    başlatmaz, süren işe katılıp sonucunu bekler; uygulama yeniden bağlanınca böyle sonuca ulaşır (`join_only`: yalnızca
    katıl, süren iş ya da kayıtlı özet yoksa 404). Özetlemeyi yalnızca `POST /files/{id}/summary/cancel` durdurur.
    """
    requested_at = time.monotonic()
    job_or_out = await run_in_threadpool(_start_cloud_summary, file_id, body, user, db, storage, requested_at)
    if isinstance(job_or_out, SummaryOut):
        return job_or_out
    job = job_or_out
    while not job.done.is_set():
        if await request.is_disconnected():
            # İstemci gitti (uygulama arka planda/kapalı): iş sürer, yanıtı okuyan olmadığı için beklemeyi bırakırız.
            raise HTTPException(499, "İstemci ayrıldı; özetleme sunucuda sürüyor.")
        await asyncio.to_thread(job.done.wait, 0.5)  # iş biter bitmez döner; en geç yarım saniyede bağlantı yoklanır
    return job.outcome()


def _start_cloud_summary(
    file_id: uuid.UUID,
    body: SummarizeIn | None,
    user: User,
    db: Session,
    storage: Storage,
    requested_at: float,
) -> SummaryOut | summary_jobs.Job:
    """Özet isteğini hazırlar: kayıtlı özet varsa onu, aynı içerik için süren bir iş varsa onu, yoksa yeni başlatılan
    işi döndürür. Plan, parola ve dosya hataları burada (iş başlamadan) HTTP hatası olarak döner."""
    file = _summarizable_file(db, user, file_id)
    plan_name, _ = current_plan(db, user)
    if not cloud_summary_allowed(plan_name):
        raise _plan_error("plus_required", PLUS_REQUIRED_MESSAGE)
    existing, data = _cached_summary(db, user, file, storage, need_llm=True)
    if existing is not None:
        return _summary_out(db, storage, existing)
    running = summary_jobs.running(user.id, file.content_hash)
    if running is not None:
        return running  # uygulama yeniden bağlandı (ya da aynı içerikli kopya): süren işin sonucu beklenir
    if body is not None and body.join_only:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            {"code": "no_running_summary", "message": "Bu dosya için süren bir özetleme yok."},
        )
    if summary_jobs.cancel_requested(user.id, file.id, since=requested_at):
        raise HTTPException(499, "Özetleme iptal edildi.")  # "Durdur", iş başlamadan geldi
    # Parolalı dosya özetleme kaydı açılmadan çözülür: parola eksik/yanlışsa "başarısız" satırı oluşmaz.
    try:
        data = summarize.unlock(data, file.name, file.mime_type, body.password if body else None)
    except summarize.SummaryError as e:
        raise _summary_http_error(e)
    ai_row = ai_results.begin(db, file)  # ai_results: durum "processing"
    work = functools.partial(
        _run_cloud_summary,
        db.get_bind(), storage, user.id, file.id, ai_row.id, data, body.template if body else None,
        _summary_language(body.language if body else None),
    )
    return summary_jobs.start((user.id, file.content_hash), work)


def _summary_language(requested: str | None) -> str:
    """Özetin dili: istemcinin istediği ("tr" / "en"), yoksa isteğin dili (Accept-Language), o da yoksa Türkçe."""
    return i18n.normalize(requested) or i18n.current()


def _run_cloud_summary(
    bind,
    storage: Storage,
    user_id: uuid.UUID,
    file_id: uuid.UUID,
    row_id: uuid.UUID,
    data: bytes,
    template: str | None,
    language: str,
    cancel: threading.Event,
) -> SummaryOut:
    """Özetleme işinin kendisi (ayrı iş parçacığında, kendi veritabanı oturumuyla: isteğin oturumu istek bitince
    kapanır). Sonuç kaydedilir; iptal edilir ya da başarısız olursa kayıt "başarısız" olur."""
    with Session(bind=bind, autoflush=False, expire_on_commit=False) as db:
        user = db.get(User, user_id)
        file = db.get(File, file_id)
        ai_row = db.get(AIResult, row_id)
        if user is None or file is None or ai_row is None:
            if ai_row is not None:
                ai_results.fail(db, ai_row)
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Dosya bulunamadı")
        try:
            extracted = summarize.extract(data, file.name, file.mime_type)
            with summarize.cancellable(cancel), summarize.summary_language(language):
                text = summarize.summarize(extracted)
        except summarize.SummaryError as e:
            ai_results.fail(db, ai_row)
            raise _summary_http_error(e)
        except summarize.Cancelled:
            ai_results.fail(db, ai_row)
            raise HTTPException(499, "Özetleme iptal edildi.")
        if extracted.truncated:
            text += summarize.truncated_note(language)
        row = _store_summary(db, user, file, text, settings.llm_model, storage, ai_row, template=template, language=language)
        return _summary_out(db, storage, row, text)


@router.post("/{file_id}/summary/cancel", status_code=status.HTTP_204_NO_CONTENT)
def cancel_summary(
    file_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Dosyanın süren bulut özetlemesini durdurur ("Durdur"). Süren çağrı kesilir, model sunucusu üretimi bırakır ve
    kayıt "başarısız" olur; dosya sonra yeniden özetlenebilir. Süren iş yoksa (bitmiş ya da hiç başlamamış) bir şey
    değişmez; iş henüz başlamadıysa (dosya okunuyorsa) başlamaz."""
    file = _get_owned_file(db, user, file_id, include_trashed=True)
    summary_jobs.request_cancel(user.id, file.id, file.content_hash)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/{file_id}/summary", response_model=SummaryOut)
def save_local_summary(
    file_id: uuid.UUID,
    body: SummaryIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> SummaryOut:
    """Telefonda üretilen özeti kaydeder (özet sunucuya gitmeden önce telefonda yapılmıştır). Dosyanın zaten özeti
    varsa mevcut özet korunur ve o döner.

    Ücretsiz planda en çok 3 dosyanın özeti olabilir; sınır doluysa yeni özet kaydedilmez, 402 döner
    (`detail.code`: summary_limit)."""
    file = _summarizable_file(db, user, file_id)
    existing, _ = _cached_summary(db, user, file, storage)
    if existing is not None:
        return _summary_out(db, storage, existing)
    plan_name, _ = current_plan(db, user)
    limit = summary_limit(plan_name)
    if limit is not None and ai_results.count_summaries(db, user) >= limit:
        raise _plan_error("summary_limit", summary_limit_message(limit))
    ai_row = ai_results.begin(db, file)
    row = _store_summary(
        db, user, file, body.summary, ai_results.local_model_name(body.model), storage, ai_row,
        template=body.template, pdf=ai_results.client_pdf(body.pdf_base64),
        language=_summary_language(body.language),
    )
    return _summary_out(db, storage, row, body.summary)
