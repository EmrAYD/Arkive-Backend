"""Ses dosyalarını Whisper ile yazıya çevirir. Whisper bu bilgisayarda, ayrı bir süreçte çalışır (app/speech_worker.py);
ses hiçbir yere gönderilmez.
"""
import json
import logging
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import summarize, text_index
from app.config import settings
from app.models import File, FileText
from app.summarize import SummaryError

log = logging.getLogger(__name__)

NOT_INSTALLED = "Ses özetleme bu sunucuda kurulu değil (Whisper)."
UNREADABLE = "Ses dosyası okunamadı (bozuk ya da desteklenmeyen biçimde)."
NO_SPEECH = "Ses kaydında konuşma bulunamadı."
FAILED = "Ses yazıya çevrilemedi. Lütfen sonra tekrar deneyin."

_WORKER = Path(__file__).with_name("speech_worker.py")

PAUSE_SECONDS = 1.5
"""Konuşmada bundan uzun ara yeni paragraf sayılır."""
PARAGRAPH_CHARS = 600
"""Bu uzunluğu geçen paragraf ilk cümle sonunda biter."""
PARAGRAPH_MAX_CHARS = 1_500
"""Noktalama konmamış konuşmada paragrafın en büyük uzunluğu."""

_one_at_a_time = threading.Lock()


@dataclass
class Transcript:
    """Ses kaydının metni. [truncated]: kayıt sınırdan uzundu, yalnızca başı çevrildi. [speech_seconds]: kaydın
    işlenen [seconds] saniyesinin konuşma sayılan kısmı."""

    text: str
    truncated: bool = False
    language: str | None = None
    seconds: float | None = None
    speech_seconds: float | None = None


def _threads() -> int:
    """Whisper'ın kullanacağı işlemci iş parçacığı sayısı; ayarda 0 ise çekirdek sayısının yarısı (2-8)."""
    return settings.whisper_threads or min(max((os.cpu_count() or 4) // 2, 2), 8)


def worker_options() -> dict:
    return {
        "model": settings.whisper_model,
        "device": settings.whisper_device,
        "compute_type": settings.whisper_compute_type,
        "threads": _threads(),
        "beam_size": settings.whisper_beam_size,
        "language": settings.whisper_language,
        "max_seconds": settings.audio_max_minutes * 60,
    }


def _worker_env() -> dict:
    """Whisper süreci internete çıkmasın: model önceden indirilmiş olmalı (scripts/whisper_check.py)."""
    return {**os.environ, "HF_HUB_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1", "PYTHONIOENCODING": "utf-8"}


def _start_worker(errors) -> subprocess.Popen:
    return subprocess.Popen(
        # -P: app/ klasörü içe aktarma yoluna girmesin; oradaki adlar (config, models...) kütüphanelerle karışabilir.
        [sys.executable, "-P", str(_WORKER), json.dumps(worker_options())],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=errors,
        env=_worker_env(),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _pump(process: subprocess.Popen, data: bytes, lines: "queue.Queue[bytes | None]") -> None:
    """Sesi sürece verir, çıktısını satır satır kuyruğa koyar; süreç bitince None koyar."""
    try:
        try:
            process.stdin.write(data)
            process.stdin.close()
        except OSError:
            pass  # süreç dosyayı okumadan kapandı; nedeni çıktısından anlaşılır
        for line in process.stdout:
            lines.put(line)
    except ValueError:
        pass  # süreç durduruldu, borular kapandı
    finally:
        lines.put(None)


def _worker_error(code: str, detail: str) -> SummaryError:
    log.warning("Ses yazıya çevrilemedi (%s): %s", code, detail)
    if code in ("missing_package", "missing_model"):
        return SummaryError(503, NOT_INSTALLED)
    if code == "unreadable":
        return SummaryError(422, UNREADABLE)
    return SummaryError(502, FAILED)


def _paragraphs(segments: list[dict]) -> str:
    """Whisper'ın cümle parçalarını paragraflara toplar; uzun metin özetlenirken paragraf aralarından bölünür."""
    paragraphs: list[str] = []
    current = ""
    last_end = 0.0
    for segment in segments:
        long_enough = len(current) >= PARAGRAPH_CHARS and current.endswith((".", "!", "?", "…"))
        paused = segment["start"] - last_end > PAUSE_SECONDS
        if current and (paused or long_enough or len(current) >= PARAGRAPH_MAX_CHARS):
            paragraphs.append(current)
            current = ""
        current = f"{current} {segment['text']}".strip()
        last_end = segment["end"]
    if current:
        paragraphs.append(current)
    return "\n".join(paragraphs)


def transcribe(data: bytes, check_cancelled: Callable[[], None] = lambda: None) -> Transcript:
    """Sesi yazıya çevirir. [check_cancelled] yarım saniyede bir çağrılır; hata atarsa Whisper süreci kapatılır.

    Aynı anda tek kayıt çevrilir; diğerleri sırasını bekler.
    """
    while not _one_at_a_time.acquire(timeout=0.5):
        check_cancelled()
    try:
        return _transcribe(data, check_cancelled)
    finally:
        _one_at_a_time.release()


def _transcribe(data: bytes, check_cancelled: Callable[[], None]) -> Transcript:
    check_cancelled()
    started = time.monotonic()
    with tempfile.TemporaryFile() as errors:
        process = _start_worker(errors)
        lines: queue.Queue[bytes | None] = queue.Queue()
        pump = threading.Thread(target=_pump, args=(process, data, lines), name="whisper-pump", daemon=True)
        pump.start()
        segments: list[dict] = []
        done: dict | None = None
        heard_at = time.monotonic()
        try:
            while True:
                check_cancelled()
                try:
                    line = lines.get(timeout=0.5)
                except queue.Empty:
                    if time.monotonic() - heard_at > settings.whisper_timeout_seconds:
                        raise _worker_error("timeout", f"{settings.whisper_timeout_seconds} sn yanıt gelmedi") from None
                    continue
                if line is None:
                    break
                heard_at = time.monotonic()
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if message["type"] == "segment":
                    segments.append(message)
                elif message["type"] == "error":
                    raise _worker_error(message["code"], message.get("detail", ""))
                elif message["type"] == "done":
                    done = message
        finally:
            if process.poll() is None:
                if done is None:
                    process.kill()
                process.wait()
            pump.join(timeout=5)
            process.stdout.close()
        if done is None:
            errors.seek(0)
            tail = errors.read()[-2_000:].decode("utf-8", errors="replace").strip()
            raise _worker_error("crashed", f"çıkış kodu {process.returncode}. {tail}")
    text = _paragraphs(segments)
    if not text:
        raise SummaryError(422, NO_SPEECH)
    log.info("Ses yazıya çevrildi: %d karakter, %.0f sn sürdü", len(text), time.monotonic() - started)
    return Transcript(
        text=text,
        truncated=bool(done.get("truncated")),
        language=done.get("language"),
        seconds=done.get("seconds"),
        speech_seconds=done.get("speech_seconds"),
    )


def saved_transcript(db: Session, user_id: uuid.UUID, content_hash: str | None) -> Transcript | None:
    """Bu sesin daha önce çıkarılmış metni (kullanıcının aynı içerikli bir dosyasından da olabilir)."""
    if not content_hash:
        return None
    row = db.scalar(
        select(FileText)
        .join(File, File.id == FileText.file_id)
        .where(File.user_id == user_id, File.content_hash == content_hash, FileText.status == text_index.INDEXED)
        .limit(1)
    )
    if row is None or not row.content:
        return None
    return Transcript(text=row.content, truncated=row.truncated)


def extract(db: Session, file: File, data: bytes) -> summarize.Extracted:
    """Ses dosyasının özetlenecek metni.

    Metin aramaya da yazılır: kayıtta geçen kelimelerle dosya bulunur, özet yeniden istenirse Whisper bir daha
    çalışmaz.
    """
    transcript = saved_transcript(db, file.user_id, file.content_hash)
    if transcript is None:
        transcript = transcribe(data, summarize.check_cancelled)
        text_index.store_text(db, file.id, transcript.text, transcript.truncated)
    limit = settings.summary_max_chars
    return summarize.Extracted(
        text=transcript.text[:limit],
        truncated=transcript.truncated or len(transcript.text) > limit,
        audio=True,
    )
