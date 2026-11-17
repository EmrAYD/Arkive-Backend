"""Bulut özetleme işleri: istemcinin bağlantısından bağımsız çalışır.

Telefon özet isteğini gönderdikten sonra uygulama arka plana alınabilir ya da kapatılabilir; bağlantı kopar ama özetleme
sunucuda sürer ve sonuç kaydedilir (AI Sonuçlarım'a PDF olarak düşer). İş yalnızca kullanıcı açıkça iptal edince
("Durdur", `POST /files/{id}/summary/cancel`) durur.

İşler bu süreçte (bellekte) tutulur: aynı içerik için ikinci bir istek yeni iş başlatmaz, süren işe katılır ve onun
sonucunu bekler. Sunucu tek süreçle çalışır (uvicorn, tek worker); süreç yeniden başlarsa yarım kalan işler açılışta
"başarısız" sayılır ([app.ai_results.fail_unfinished]) ve dosya yeniden özetlenebilir.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

from fastapi import HTTPException

log = logging.getLogger(__name__)

# İş anahtarı: (kullanıcı, içerik özeti). Aynı içerikli kopyalar tek özeti paylaştığı için tek iş de paylaşılır.
JobKey = tuple[uuid.UUID, str]

# İptal isteği, iş henüz başlamadan (dosya okunurken) gelirse bir süre hatırlanır; o arada başlayacak iş başlamaz.
_CANCEL_MEMORY_SECONDS = 300


class Job:
    """Süren bir özetleme. [cancel] kurulunca özetleme durur; [done] iş bitince (başarılı ya da değil) kurulur."""

    def __init__(self, key: JobKey) -> None:
        self.key = key
        self.cancel = threading.Event()
        self.done = threading.Event()
        self.result: Any = None
        self.error: HTTPException | None = None

    def outcome(self) -> Any:
        """Bitmiş işin sonucu; iş hatayla bittiyse o hata fırlatılır."""
        if self.error is not None:
            raise self.error
        return self.result


_lock = threading.Lock()
_jobs: dict[JobKey, Job] = {}
_cancel_requests: dict[tuple[uuid.UUID, uuid.UUID], float] = {}


def running(user_id: uuid.UUID, content_hash: str | None) -> Job | None:
    """Bu kullanıcının bu içerik için süren işi; yoksa None."""
    if not content_hash:
        return None
    with _lock:
        return _jobs.get((user_id, content_hash))


def start(key: JobKey, work: Callable[[threading.Event], Any]) -> Job:
    """[work]'ü ayrı bir iş parçacığında başlatır (istek bitse de sürer). Aynı anahtarla süren bir iş varsa yenisi
    başlatılmaz, o döner. [work] iptal bayrağını alır; sonucunu döndürür ya da HTTPException fırlatır."""
    with _lock:
        existing = _jobs.get(key)
        if existing is not None:
            return existing
        job = Job(key)
        _jobs[key] = job

    def run() -> None:
        try:
            job.result = work(job.cancel)
        except HTTPException as e:
            job.error = e
        except Exception:  # noqa: BLE001  (iş parçacığı sessizce ölmesin; bekleyen istek 500 alır)
            log.exception("Özetleme işi beklenmedik biçimde bitti")
            job.error = HTTPException(500, "Özetleme sırasında beklenmeyen bir hata oluştu.")
        finally:
            with _lock:
                if _jobs.get(key) is job:
                    del _jobs[key]
            job.done.set()

    threading.Thread(target=run, name=f"summary-{key[1][:8]}", daemon=True).start()
    return job


def request_cancel(user_id: uuid.UUID, file_id: uuid.UUID, content_hash: str | None) -> bool:
    """Kullanıcının bu dosya için süren özetlemesini durdurur. İş henüz başlamadıysa iptal hatırlanır: bu andan önce
    gönderilmiş istek işi başlatmaz ([cancel_requested]). Süren bir iş durdurulduysa True."""
    now = time.monotonic()
    with _lock:
        for key, stamp in list(_cancel_requests.items()):
            if now - stamp > _CANCEL_MEMORY_SECONDS:
                del _cancel_requests[key]
        _cancel_requests[(user_id, file_id)] = now
        job = _jobs.get((user_id, content_hash)) if content_hash else None
    if job is None:
        return False
    job.cancel.set()
    return True


def cancel_requested(user_id: uuid.UUID, file_id: uuid.UUID, since: float) -> bool:
    """[since]'tan (isteğin geldiği andan) sonra bu dosya için iptal istendi mi."""
    with _lock:
        stamp = _cancel_requests.get((user_id, file_id))
    return stamp is not None and stamp >= since


def reset() -> None:
    """Testler için: kayıtlı işleri ve iptal isteklerini unutur (süren iş parçacıklarına dokunmaz)."""
    with _lock:
        _jobs.clear()
        _cancel_requests.clear()
