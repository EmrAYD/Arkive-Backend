import asyncio
import functools
import logging
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.config import settings
from app.db import get_db
from app.models import AIResult, File, User
from app.naming import unique_file_name
from app.plans import (
    PLUS_REQUIRED_MESSAGE,
    cloud_summary_allowed,
    current_plan,
    max_file_size,
    summary_limit,
    summary_limit_message,
)
from app import ai_results, i18n, speech, summarize, summary_jobs, text_index, visual_index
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

def _get_owned_file(
    db: Session, user: User, file_id: uuid.UUID, include_trashed: bool = False
) -> File:
    """Dosyayı döner; başkasınınki için 404."""
    query = select(File).where(File.id == file_id, File.user_id == user.id)
    if not include_trashed:
        query = query.where(File.deleted_at.is_(None))
    file = db.scalar(query)
    if file is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Dosya bulunamadı")
    return file


def _pending_upload_bytes(db: Session, user_id: uuid.UUID) -> int:
    """Tamamlanmamış yüklemelerin toplam boyutu; kota denetimine eklenir."""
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
    """Yüklemeyi başlatır: kayıt açar ve depolamaya yükleme adresi döner."""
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
        get_owned_folder(db, user, body.folder_id)

    file_id = uuid.uuid4()
    file = File(
        id=file_id,
        user_id=user.id,
        folder_id=body.folder_id,
        name=unique_file_name(db, user.id, body.folder_id, body.name),
        size=body.size,
        mime_type=body.mime_type,
        status="uploading",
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
    background: BackgroundTasks,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
) -> File:
    """Yüklemeyi tamamlar. Dosya depolamada doğru boyuttaysa hazır olur."""
    file = _get_owned_file(db, user, file_id)

    if file.status == "ready":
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

    changed = db.execute(
        update(File).where(File.id == file.id, File.status == "uploading").values(status="ready")
    ).rowcount
    if changed == 1:
        db.execute(
            update(User).where(User.id == user.id).values(used_storage=User.used_storage + file.size)
        )
    db.commit()
    _hash_if_summarizable(db, file, storage)
    background.add_task(text_index.index_in_background, db.get_bind(), file.id, storage)
    # Görsel tarama arka plan döngüsünde yapılır; yeni dosya için beklemeden başlasın.
    visual_index.waker.wake()
    db.refresh(file)
    return file


def _hash_if_summarizable(db: Session, file: File, storage: Storage) -> None:
    """Özetlenebilir dosyanın içerik özetini çıkarır; aynı içerik yeniden yüklenince özet hemen gelsin."""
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
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[File]:
    """Hazır dosyalar: bir klasördekiler ya da tüm favoriler."""
    query = select(File).where(
        File.user_id == user.id, File.status == "ready", File.deleted_at.is_(None)
    )
    if favorite:
        query = query.where(File.favorite.is_(True))
    elif folder_id is not None:
        get_owned_folder(db, user, folder_id)
        query = query.where(File.folder_id == folder_id)
    else:
        query = query.where(File.folder_id.is_(None))
    return list(db.scalars(query.order_by(func.lower(File.name))))


@router.patch("/{file_id}", response_model=FileOut)
def update_file(
    file_id: uuid.UUID,
    body: FileUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> File:
    """Dosyanın adını, favori durumunu ya da klasörünü değiştirir. Depolamadaki nesneye dokunulmaz."""
    file = _get_owned_file(db, user, file_id)
    if file.status != "ready":
        raise HTTPException(status.HTTP_409_CONFLICT, "Dosya henüz hazır değil")
    sent = body.model_fields_set

    if "folder_id" in sent and body.folder_id is not None:
        get_owned_folder(db, user, body.folder_id)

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
    """Dosyayı çöp kutusuna atar. Yarım kalmış yüklemeler doğrudan silinir."""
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
    """Tek dosyanın bilgisi."""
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
    """Dosyayı indirmek için kısa süreli adres döner."""
    file = _get_owned_file(db, user, file_id, include_trashed=True)
    if file.status != "ready":
        raise HTTPException(status.HTTP_409_CONFLICT, "Dosya henüz hazır değil")
    return DownloadUrlResponse(
        url=storage.presign_get(file.storage_key, file.name, settings.download_url_expires_seconds),
        expires_in=settings.download_url_expires_seconds,
    )


def _summary_out(row: AIResult) -> SummaryOut:
    text = row.result or ""
    return SummaryOut(summary=text, truncated=ai_results.is_truncated(text), created_at=row.date)


def _summarizable_file(db: Session, user: User, file_id: uuid.UUID) -> File:
    """Özetlenebilir kendi dosyası; değilse uygun hata."""
    file = _get_owned_file(db, user, file_id)
    if file.status != "ready":
        raise HTTPException(status.HTTP_409_CONFLICT, "Dosya henüz hazır değil")
    kind = summarize.kind_of(file.name, file.mime_type)
    if kind is None:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, summarize.UNSUPPORTED_MESSAGE)
    if file.size > summarize.max_file_bytes(kind):
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "Dosya özetlenemeyecek kadar büyük.")
    return file


def _cached_summary(
    db: Session, user: User, file: File, storage: Storage, *, need_llm: bool = False
) -> tuple[AIResult | None, bytes | None]:
    """Kayıtlı özeti ya da özetlenecek içeriği döner."""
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
    """Dosyayı okur ve içerik özetini kaydeder."""
    limit = summarize.max_file_bytes(summarize.kind_of(file.name, file.mime_type))
    try:
        data = storage.read_object(file.storage_key, limit)
    except ValueError:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "Dosya özetlenemeyecek kadar büyük.")
    if file.content_hash is None:
        file.content_hash = summarize.content_hash(data)
        db.commit()
    return data


@router.get("/{file_id}/summary", response_model=SummaryOut)
def get_summary(
    file_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> SummaryOut:
    """Dosyanın kayıtlı özeti; yoksa 404."""
    file = _get_owned_file(db, user, file_id, include_trashed=True)
    row = ai_results.find_summary(db, user, file.content_hash)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Bu dosyanın özeti yok")
    return _summary_out(row)


@router.delete("/{file_id}/summary", status_code=status.HTTP_204_NO_CONTENT)
def delete_summary(
    file_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Dosyanın ve aynı içerikli kopyalarının özetini siler."""
    file = _get_owned_file(db, user, file_id, include_trashed=True)
    if not ai_results.delete_summary(db, user, file.content_hash):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Bu dosyanın özeti yok")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _plan_error(code: str, message: str) -> HTTPException:
    """Planın izin vermediği özetleme için 402 hatası."""
    return HTTPException(status.HTTP_402_PAYMENT_REQUIRED, {"code": code, "message": message})


def _summary_http_error(e: summarize.SummaryError) -> HTTPException:
    """Özetleme hatasını HTTP hatasına çevirir."""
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
    """Dosyayı sunucuda özetler ve kaydeder. Özet zaten varsa kayıtlı olan döner."""
    requested_at = time.monotonic()
    job_or_out = await run_in_threadpool(_start_cloud_summary, file_id, body, user, db, storage, requested_at)
    if isinstance(job_or_out, SummaryOut):
        return job_or_out
    job = job_or_out
    while not job.done.is_set():
        if await request.is_disconnected():
            raise HTTPException(499, "İstemci ayrıldı; özetleme sunucuda sürüyor.")
        await asyncio.to_thread(job.done.wait, 0.5)
    return job.outcome()


def _start_cloud_summary(
    file_id: uuid.UUID,
    body: SummarizeIn | None,
    user: User,
    db: Session,
    storage: Storage,
    requested_at: float,
) -> SummaryOut | summary_jobs.Job:
    """Kayıtlı özeti, süren işi ya da yeni başlatılan işi döner. Hatalar iş başlamadan döner."""
    file = _summarizable_file(db, user, file_id)
    plan_name, _ = current_plan(db, user)
    if not cloud_summary_allowed(plan_name):
        raise _plan_error("plus_required", PLUS_REQUIRED_MESSAGE)
    joined = summary_jobs.running(user.id, file.content_hash)
    if joined is not None:  # uzun işlerde uygulama isteği yeniler; dosya her seferinde yeniden okunmasın
        return joined
    existing, data = _cached_summary(db, user, file, storage, need_llm=True)
    if existing is not None:
        return _summary_out(existing)
    running = summary_jobs.running(user.id, file.content_hash)
    if running is not None:
        return running
    if body is not None and body.join_only:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            {"code": "no_running_summary", "message": "Bu dosya için süren bir özetleme yok."},
        )
    if summary_jobs.cancel_requested(user.id, file.id, since=requested_at):
        raise HTTPException(499, "Özetleme iptal edildi.")
    try:
        data = summarize.unlock(data, file.name, file.mime_type, body.password if body else None)
    except summarize.SummaryError as e:
        raise _summary_http_error(e)
    ai_row = ai_results.begin(db, file)
    work = functools.partial(
        _run_cloud_summary,
        db.get_bind(), user.id, file.id, ai_row.id, data, _summary_language(body.language if body else None),
    )
    return summary_jobs.start((user.id, file.content_hash), work)


def _summary_language(requested: str | None) -> str:
    """Özetin dili: istemcinin istediği, yoksa isteğin dili."""
    return i18n.normalize(requested) or i18n.current()


def _run_cloud_summary(
    bind,
    user_id: uuid.UUID,
    file_id: uuid.UUID,
    row_id: uuid.UUID,
    data: bytes,
    language: str,
    cancel: threading.Event,
) -> SummaryOut:
    """Özetleme işini ayrı iş parçacığında, kendi veritabanı oturumuyla çalıştırır."""
    with Session(bind=bind, autoflush=False, expire_on_commit=False) as db:
        user = db.get(User, user_id)
        file = db.get(File, file_id)
        ai_row = db.get(AIResult, row_id)
        if user is None or file is None or ai_row is None:
            if ai_row is not None:
                ai_results.fail(db, ai_row)
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Dosya bulunamadı")
        try:
            with summarize.cancellable(cancel), summarize.summary_language(language):
                if summarize.kind_of(file.name, file.mime_type) == "audio":
                    extracted = speech.extract(db, file, data)
                else:
                    extracted = summarize.extract(data, file.name, file.mime_type)
                text = summarize.summarize(extracted)
        except summarize.SummaryError as e:
            ai_results.fail(db, ai_row)
            raise _summary_http_error(e)
        except summarize.Cancelled:
            ai_results.fail(db, ai_row)
            raise HTTPException(499, "Özetleme iptal edildi.")
        if extracted.truncated:
            text += summarize.truncated_note(language)
        return _summary_out(ai_results.finish(db, file, text, ai_row))


@router.post("/{file_id}/summary/cancel", status_code=status.HTTP_204_NO_CONTENT)
def cancel_summary(
    file_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Süren bulut özetini durdurur; dosya sonra yeniden özetlenebilir."""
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
    """Telefonda çıkan özeti kaydeder. Ücretsiz planda sınır doluysa 402 döner."""
    file = _summarizable_file(db, user, file_id)
    existing, _ = _cached_summary(db, user, file, storage)
    if existing is not None:
        return _summary_out(existing)
    plan_name, _ = current_plan(db, user)
    limit = summary_limit(plan_name)
    if limit is not None and ai_results.count_summaries(db, user) >= limit:
        raise _plan_error("summary_limit", summary_limit_message(limit))
    ai_row = ai_results.begin(db, file)
    return _summary_out(ai_results.finish(db, file, body.summary, ai_row))
