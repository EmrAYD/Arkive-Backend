import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import ai_results, i18n, text_index, visual_index, visual_search
from app.config import settings
from app.db import SessionLocal
from app.routers import assistant, files, folders, me, search, summaries, trash
from app.storage import StorageError, get_optional_storage
from app.trash import purge_expired

log = logging.getLogger(__name__)


def run_trash_purge() -> int:
    """Süresi dolan çöp öğelerini kalıcı siler."""
    with SessionLocal() as db:
        return purge_expired(db, get_optional_storage())


async def _purge_loop() -> None:
    while True:
        try:
            purged = await asyncio.to_thread(run_trash_purge)
            if purged:
                log.info("Çöp kutusundan %d öğe kalıcı silindi", purged)
        except Exception:
            log.exception("Çöp temizliği başarısız")
        await asyncio.sleep(settings.trash_purge_interval_seconds)


def run_index_backfill() -> int:
    """Aramaya henüz eklenmemiş dosyalardan bir grubu dizinler."""
    with SessionLocal() as db:
        return text_index.backfill(db, get_optional_storage(), settings.search_index_batch)


async def _index_loop() -> None:
    while True:
        try:
            done = await asyncio.to_thread(run_index_backfill)
            if done:
                log.info("%d dosya aramaya eklendi", done)
                if done >= settings.search_index_batch:
                    await asyncio.sleep(1)
                    continue
        except Exception:
            log.exception("Dosyalar aramaya eklenemedi")
        await asyncio.sleep(settings.search_index_interval_seconds)


def run_visual_backfill() -> int:
    """Görselleri henüz vektöre çevrilmemiş dosyalardan bir grubu işler; görsel arama kapalıysa hiçbir şey yapmaz."""
    with SessionLocal() as db:
        return visual_index.backfill(
            db, get_optional_storage(), visual_index.get_embedder(), settings.visual_index_batch
        )


async def _visual_loop() -> None:
    visual_index.waker.attach(asyncio.get_running_loop())
    try:
        await asyncio.to_thread(visual_search.warm_up)
    except Exception:
        log.exception("Görsel arama modeli yüklenemedi")
    while True:
        try:
            done = await asyncio.to_thread(run_visual_backfill)
            if done:
                log.info("%d dosyanın görselleri aramaya eklendi", done)
                if done >= settings.visual_index_batch:
                    await asyncio.sleep(1)
                    continue
        except Exception:
            log.exception("Görseller aramaya eklenemedi")
        # Yeni yükleme ya da taranmamış dosya bekleyen bir arama döngüyü beklemeden uyandırır.
        await visual_index.waker.wait(settings.visual_index_interval_seconds)


def fail_unfinished_summaries() -> int:
    """Önceki süreçte yarım kalan bulut özetlerini "başarısız" yapar."""
    with SessionLocal() as db:
        return ai_results.fail_unfinished(db)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        unfinished = await asyncio.to_thread(fail_unfinished_summaries)
        if unfinished:
            log.info("Yarım kalan %d özet başarısız sayıldı (sunucu yeniden başladı)", unfinished)
    except Exception:
        log.exception("Yarım kalan özetler işaretlenemedi")
    tasks = [asyncio.create_task(_purge_loop()), asyncio.create_task(_index_loop())]
    if settings.visual_index_enabled:
        tasks.append(asyncio.create_task(_visual_loop()))
    try:
        yield
    finally:
        visual_index.waker.detach()
        for task in tasks:
            task.cancel()


app = FastAPI(title="Arkive API", version="0.1.0", lifespan=lifespan)
app.add_middleware(i18n.LanguageMiddleware)
app.include_router(me.router)
app.include_router(folders.router)
app.include_router(files.router)
app.include_router(summaries.router)
app.include_router(search.router)
app.include_router(assistant.router)
app.include_router(trash.router)


@app.exception_handler(StorageError)
def storage_error_handler(_request: Request, _exc: StorageError) -> JSONResponse:
    """Depolamaya ulaşılamazsa 503 döner."""
    return JSONResponse(
        status_code=503, content={"detail": i18n.translate("Dosya depolama şu anda kullanılamıyor")}
    )


@app.exception_handler(StarletteHTTPException)
async def translated_http_exception_handler(request: Request, exc: StarletteHTTPException):
    """Hata mesajını isteğin diline çevirir."""
    if exc.detail is not None:
        exc = StarletteHTTPException(exc.status_code, i18n.translate_detail(exc.detail), headers=exc.headers)
    return await http_exception_handler(request, exc)


@app.get("/health", tags=["system"])
def health() -> dict:
    return {"status": "ok"}
