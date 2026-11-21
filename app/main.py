import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import ai_results, i18n
from app.config import settings
from app.db import SessionLocal
from app.routers import files, folders, me, summaries, trash
from app.storage import StorageError, get_optional_storage
from app.trash import purge_expired

log = logging.getLogger(__name__)


def run_trash_purge() -> int:
    """Süresi dolan çöp öğelerini kalıcı siler (her kullanıcı kendi bekleme süresine göre)."""
    with SessionLocal() as db:
        return purge_expired(db, get_optional_storage())


async def _purge_loop() -> None:
    while True:
        try:
            purged = await asyncio.to_thread(run_trash_purge)
            if purged:
                log.info("Çöp kutusundan %d öğe kalıcı silindi", purged)
        except Exception:  # görev hiçbir koşulda ölmesin; bir sonraki turda yeniden denenir
            log.exception("Çöp temizliği başarısız")
        await asyncio.sleep(settings.trash_purge_interval_seconds)


def fail_unfinished_summaries() -> int:
    """Önceki süreçte yarım kalan bulut özetlerini "başarısız" yapar (işler bellekteydi; bkz. app.summary_jobs)."""
    with SessionLocal() as db:
        return ai_results.fail_unfinished(db)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    try:
        unfinished = await asyncio.to_thread(fail_unfinished_summaries)
        if unfinished:
            log.info("Yarım kalan %d özet başarısız sayıldı (sunucu yeniden başladı)", unfinished)
    except Exception:  # açılış bunun yüzünden durmasın
        log.exception("Yarım kalan özetler işaretlenemedi")
    task = asyncio.create_task(_purge_loop())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="Arkive API", version="0.1.0", lifespan=lifespan)
# İsteğin dili (Accept-Language: tr / en): hata mesajları bu dilde döner (bkz. app/i18n.py).
app.add_middleware(i18n.LanguageMiddleware)
app.include_router(me.router)
app.include_router(folders.router)
app.include_router(files.router)
app.include_router(summaries.router)
app.include_router(trash.router)


@app.exception_handler(StorageError)
def storage_error_handler(_request: Request, _exc: StorageError) -> JSONResponse:
    """RustFS'e ulaşılamadığında ya da hata verdiğinde istemciye anlaşılır bir 503 döner."""
    return JSONResponse(
        status_code=503, content={"detail": i18n.translate("Dosya depolama şu anda kullanılamıyor")}
    )


@app.exception_handler(StarletteHTTPException)
async def translated_http_exception_handler(request: Request, exc: StarletteHTTPException):
    """Hata mesajını isteğin diline çevirir (mesajlar kodda Türkçedir), sonra FastAPI'nin kendi işleyicisine bırakır."""
    if exc.detail is not None:
        exc = StarletteHTTPException(exc.status_code, i18n.translate_detail(exc.detail), headers=exc.headers)
    return await http_exception_handler(request, exc)


@app.get("/health", tags=["system"])
def health() -> dict:
    return {"status": "ok"}
