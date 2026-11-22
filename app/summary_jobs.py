"""Bulut özetleme işleri. İstemcinin bağlantısından bağımsız çalışır; uygulama kapansa da özet kaydedilir."""
from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any

from fastapi import HTTPException

log = logging.getLogger(__name__)

JobKey = tuple[uuid.UUID, str]

_CANCEL_MEMORY_SECONDS = 300


class Job:
    """Süren bir özetleme. [cancel] kurulunca durur; [done] iş bitince kurulur."""

    def __init__(self, key: JobKey) -> None:
        self.key = key
        self.cancel = threading.Event()
        self.done = threading.Event()
        self.result: Any = None
        self.error: HTTPException | None = None

    def outcome(self) -> Any:
        """Bitmiş işin sonucu; hata varsa o hata atılır."""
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
    """İşi ayrı iş parçacığında başlatır; aynı iş zaten sürüyorsa onu döner."""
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
        except Exception:  # noqa: BLE001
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
    """Dosyanın süren özetini durdurur. İş henüz başlamadıysa iptal hatırlanır."""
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
    """[since]'tan sonra bu dosya için iptal istendi mi."""
    with _lock:
        stamp = _cancel_requests.get((user_id, file_id))
    return stamp is not None and stamp >= since


def reset() -> None:
    """Testler için kayıtları temizler."""
    with _lock:
        _jobs.clear()
        _cancel_requests.clear()
