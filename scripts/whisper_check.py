"""Ses özetleme kurulumunu denetler: Whisper modelini (yoksa) indirir ve istenirse bir ses dosyasını yazıya çevirir.

Backend klasöründe çalıştırın:
    python -m scripts.whisper_check                  modeli indirir ve açılıp açılmadığına bakar
    python -m scripts.whisper_check C:\\ses\\ders.m4a  ayrıca dosyayı yazıya çevirir, süreyi yazar

İnternete yalnızca model indirilirken çıkılır; ses dosyası bu bilgisayardan ayrılmaz.
"""
import json
import logging
import subprocess
import sys
import time
from pathlib import Path

from app import speech
from app.config import settings
from app.summarize import SummaryError


def step(ok: bool, text: str) -> None:
    print(("  [OK]   " if ok else "  [HATA] ") + text, flush=True)
    if not ok:
        sys.exit(1)


def download() -> None:
    """Modeli Hugging Face önbelleğine indirir; önceden indirilmişse hemen döner."""
    try:
        import faster_whisper
        from huggingface_hub import snapshot_download
    except ImportError as e:
        step(False, f"{e}. Kurmak için: python -m pip install -r requirements-speech.txt")
        return
    name = settings.whisper_model
    if Path(name).is_dir():
        step(True, f"model klasörü: {name}")
        return
    repo = getattr(faster_whisper.utils, "_MODELS", {}).get(name, name)
    print(f"  Model: {repo} (ilk seferde indirilir, yaklaşık 1,6 GB)", flush=True)
    try:
        folder = snapshot_download(
            repo, allow_patterns=["config.json", "preprocessor_config.json", "model.bin", "tokenizer.json", "vocabulary.*"]
        )
    except Exception as e:  # noqa: BLE001
        step(False, f"model indirilemedi: {type(e).__name__}: {e}")
        return
    step(True, f"model bilgisayarda: {folder}")


def open_model() -> None:
    """Modeli sunucudaki ayarlarla, internete çıkmadan ayrı süreçte açar."""
    options = speech.worker_options()
    code = (
        "import json,sys,faster_whisper as f; o=json.loads(sys.argv[1]); "
        "f.WhisperModel(o['model'],device=o['device'],compute_type=o['compute_type'],cpu_threads=o['threads'],"
        "local_files_only=True)"
    )
    started = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-c", code, json.dumps(options)], env=speech._worker_env(), capture_output=True, check=False
    )
    if done.returncode != 0:
        step(False, "model açılamadı:\n" + done.stderr.decode("utf-8", errors="replace")[-1_500:])
    step(
        True,
        f"model açıldı ({time.monotonic() - started:.1f} sn; {options['device']}, {options['compute_type']}, "
        f"{options['threads']} iş parçacığı)",
    )


def transcribe(path: Path) -> None:
    if not path.is_file():
        step(False, f"dosya yok: {path}")
    started = time.monotonic()
    try:
        result = speech.transcribe(path.read_bytes())
    except SummaryError as e:
        step(False, e.message)
        return
    seconds = time.monotonic() - started
    duration = result.seconds
    speed = f", kayıt {duration:.0f} sn, {duration / seconds:.1f} kat hızlı" if duration else ""
    step(True, f"yazıya çevrildi: {len(result.text.split())} kelime, dil {result.language}, {seconds:.0f} sn sürdü{speed}")
    if duration and result.speech_seconds is not None:
        step(True, f"kaydın {result.speech_seconds:.0f} / {duration:.0f} saniyesinde konuşma bulundu")
    print("\n" + result.text)


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="  %(message)s")
    download()
    open_model()
    if len(sys.argv) > 1:
        transcribe(Path(sys.argv[1]))
    print("\nHepsi tamam. Ses dosyaları özetlenmeye hazır.")


if __name__ == "__main__":
    main()
