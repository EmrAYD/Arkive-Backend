"""Ses dosyalarının Whisper ile yazıya çevrilip özetlenmesi. Whisper süreci sahtesiyle değiştirilir; model gerekmez."""
import io
import json
import threading
import time
import wave

import numpy as np
import pytest

from app import i18n, speech, speech_worker, summarize
from app.config import settings
from app.models import FileText
from tests.test_summary import SUMMARY, _plus_plan, _ready_file, llm  # noqa: F401

TALK = [
    {"type": "start", "duration": 9.0},
    {"type": "segment", "start": 0.0, "end": 3.0, "text": "Toplantı salı günü saat 14'te."},
    {"type": "segment", "start": 3.2, "end": 5.0, "text": "Bütçe 1250 lira."},
    {"type": "segment", "start": 8.0, "end": 9.0, "text": "Teşekkürler."},
    {"type": "done", "language": "tr", "truncated": False},
]


def _wav(seconds: float = 1.0, rate: int = 16_000) -> bytes:
    t = np.arange(int(seconds * rate)) / rate
    samples = (np.sin(2 * np.pi * 220 * t) * 8_000).astype("<i2")
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples.tobytes())
    return out.getvalue()


@pytest.fixture()
def whisper(tmp_path, monkeypatch):
    """Whisper sürecinin yerine verilen satırları yazan bir süreç koyar; her çalışmasını kaydeder."""
    runs = tmp_path / "runs.txt"
    runs.write_text("")

    def _set(lines, *, sleep: float = 0, exit_code: int = 0):
        script = tmp_path / "worker.py"
        script.write_text(
            "import sys, time\n"
            f"data = sys.stdin.buffer.read()\n"
            f"open({str(runs)!r}, 'a').write(str(len(data)) + ' ' + sys.argv[1] + '\\n')\n"
            f"for line in {[json.dumps(line) for line in lines]!r}:\n"
            "    print(line, flush=True)\n"
            f"time.sleep({sleep})\n"
            f"sys.stderr.write('ayrinti'); sys.exit({exit_code})\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(speech, "_WORKER", script)

    _set.runs = lambda: runs.read_text().splitlines()
    return _set


# --- tür ve sınırlar ---


@pytest.mark.parametrize(
    ("name", "mime", "kind"),
    [
        ("ders.m4a", None, "audio"),
        ("AUD-20261224-WA0003.opus", "application/octet-stream", "audio"),
        ("Ses 001.M4A", "audio/mp4", "audio"),
        ("kayit", "audio/mpeg", "audio"),
        ("kayit.bin", "application/ogg", "audio"),
        ("melodi", "audio/midi", None),
        ("liste.m3u8", "audio/x-mpegurl", None),
        ("video.mp4", "video/mp4", None),
        ("notlar.txt", "audio/mpeg", "text"),
    ],
)
def test_audio_kind(name, mime, kind):
    assert summarize.kind_of(name, mime) == kind


def test_audio_does_not_depend_on_the_document_kinds_setting(monkeypatch):
    monkeypatch.setattr(settings, "summary_file_kinds", "text")
    assert summarize.kind_of("a.mp3", None) == "audio" and summarize.kind_of("a.pdf", None) is None
    monkeypatch.setattr(settings, "audio_summary_enabled", False)
    monkeypatch.setattr(settings, "summary_file_kinds", "text,audio")
    assert summarize.kind_of("a.mp3", None) is None


def test_audio_has_its_own_size_limit(client, storage, login_as, llm, whisper, monkeypatch):  # noqa: F811
    login_as(uid="u1")
    whisper(TALK)
    monkeypatch.setattr(settings, "summary_max_file_bytes", 10)
    big = _ready_file(client, storage, "ders.mp3", b"x" * 50)
    assert client.post(f"/files/{big}/summary").status_code == 200
    monkeypatch.setattr(settings, "audio_max_file_bytes", 40)
    huge = _ready_file(client, storage, "uzun.mp3", b"y" * 50)
    assert client.post(f"/files/{huge}/summary").status_code == 413


# --- özet ---


def test_audio_is_transcribed_then_summarized(client, storage, login_as, llm, whisper):  # noqa: F811
    login_as(uid="u1")
    whisper(TALK)
    fid = _ready_file(client, storage, "toplanti.m4a", b"ses verisi", "audio/mp4")
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200, r.text
    assert (r.json()["summary"], r.json()["truncated"]) == (SUMMARY, False)
    (system, user), = llm
    assert "Toplantı salı günü saat 14'te. Bütçe 1250 lira.\nTeşekkürler." in user
    assert '"Bu ses kaydı"' in user and '"Bu belge"' not in user
    assert "ses kaydının otomatik olarak yazıya dökülmüş" in system
    size, options = whisper.runs()[0].split(" ", 1)
    options = json.loads(options)
    assert int(size) == len(b"ses verisi")
    assert options["model"] == settings.whisper_model and options["max_seconds"] == settings.audio_max_minutes * 60
    assert client.get(f"/files/{fid}").json()["has_summary"] is True


def test_document_prompts_are_not_changed_by_audio(client, storage, login_as, llm, whisper):  # noqa: F811
    login_as(uid="u1")
    whisper(TALK)
    audio = _ready_file(client, storage, "a.mp3", b"ses")
    text = _ready_file(client, storage, "a.txt", b"merhaba dunya")
    assert client.post(f"/files/{audio}/summary").status_code == 200
    assert client.post(f"/files/{text}/summary").status_code == 200
    system, user = llm[-1]
    assert system == summarize.SYSTEM_PROMPT and '"Bu belge"' in user and "ses kaydı" not in user


def test_english_audio_summary(client, storage, login_as, llm, whisper):  # noqa: F811
    login_as(uid="u1")
    whisper(TALK)
    fid = _ready_file(client, storage, "a.mp3", b"ses")
    assert client.post(f"/files/{fid}/summary", json={"language": "en"}).status_code == 200
    system, user = llm[-1]
    assert '"This recording"' in user and "İngilizce" in user and "Write the summary in English." in system


def test_long_recording_gets_the_first_part_note(client, storage, login_as, llm, whisper):  # noqa: F811
    login_as(uid="u1")
    whisper([*TALK[:-1], {"type": "done", "language": "tr", "truncated": True}])
    fid = _ready_file(client, storage, "ders.mp3", b"ses")
    body = client.post(f"/files/{fid}/summary").json()
    assert body["truncated"] is True and body["summary"].endswith("yalnızca ilk bölümü özetlendi.)")


def test_transcript_is_kept_for_search_and_a_second_summary(
    client, storage, login_as, llm, whisper, session_factory  # noqa: F811
):
    login_as(uid="u1")
    whisper(TALK)
    fid = _ready_file(client, storage, "toplanti.m4a", b"ses")
    assert client.post(f"/files/{fid}/summary").status_code == 200
    with session_factory() as db:
        (row,) = db.query(FileText).all()
        assert row.status == "indexed" and "1250 lira" in row.content and "butce" in row.words.split()
    assert client.delete(f"/files/{fid}/summary").status_code == 204
    assert client.post(f"/files/{fid}/summary").status_code == 200
    assert len(whisper.runs()) == 1 and len(llm) == 2


def test_transcript_survives_a_language_model_failure(client, storage, login_as, llm, whisper, monkeypatch):  # noqa: F811
    login_as(uid="u1")
    whisper(TALK)
    fid = _ready_file(client, storage, "toplanti.m4a", b"ses")
    working = summarize._chat

    def down(*_args):
        raise summarize.SummaryError(502, "Yapay zeka sunucusundan yanıt alınamadı. Lütfen sonra tekrar deneyin.")

    monkeypatch.setattr(summarize, "_chat", down)
    assert client.post(f"/files/{fid}/summary").status_code == 502
    monkeypatch.setattr(summarize, "_chat", working)
    assert client.post(f"/files/{fid}/summary").status_code == 200
    assert len(whisper.runs()) == 1


def test_transcript_is_not_shared_between_users(client, storage, login_as, llm, whisper):  # noqa: F811
    whisper(TALK)
    for uid in ("u1", "u2"):
        login_as(uid=uid)
        fid = _ready_file(client, storage, "a.mp3", b"ayni ses")
        assert client.post(f"/files/{fid}/summary").status_code == 200
    assert len(whisper.runs()) == 2


# --- hatalar ---


@pytest.mark.parametrize(
    ("lines", "status", "message"),
    [
        ([{"type": "error", "code": "missing_package", "detail": "x"}], 503, speech.NOT_INSTALLED),
        ([{"type": "error", "code": "missing_model", "detail": "x"}], 503, speech.NOT_INSTALLED),
        ([{"type": "error", "code": "unreadable", "detail": "x"}], 422, speech.UNREADABLE),
        ([{"type": "error", "code": "failed", "detail": "x"}], 502, speech.FAILED),
        ([{"type": "done", "language": None, "truncated": False}], 422, speech.NO_SPEECH),
        ([], 502, speech.FAILED),
    ],
)
def test_whisper_errors_reach_the_user(client, storage, login_as, llm, whisper, lines, status, message):  # noqa: F811
    login_as(uid="u1")
    whisper(lines, exit_code=0 if lines else 3)
    fid = _ready_file(client, storage, "a.mp3", b"ses")
    r = client.post(f"/files/{fid}/summary")
    assert (r.status_code, r.json()["detail"]) == (status, message)
    assert llm == []
    english = client.post(f"/files/{fid}/summary", headers={"Accept-Language": "en"})
    assert english.json()["detail"] == i18n.translate(message, "en") != message


def test_cancel_kills_the_whisper_process(whisper):
    whisper(TALK[:2], sleep=60)
    cancelled = threading.Event()

    def check():
        if cancelled.is_set():
            raise summarize.Cancelled

    threading.Timer(1.0, cancelled.set).start()
    started = time.monotonic()
    with pytest.raises(summarize.Cancelled):
        speech.transcribe(b"ses", check)
    assert time.monotonic() - started < 10
    assert not speech._one_at_a_time.locked()


def test_stuck_whisper_process_is_stopped(whisper, monkeypatch):
    whisper(TALK[:2], sleep=60)
    monkeypatch.setattr(settings, "whisper_timeout_seconds", 1)
    started = time.monotonic()
    with pytest.raises(summarize.SummaryError) as e:
        speech.transcribe(b"ses")
    assert e.value.status_code == 502 and time.monotonic() - started < 10


def test_whisper_process_never_goes_online():
    assert speech._worker_env()["HF_HUB_OFFLINE"] == "1"


def test_paragraphs_break_at_pauses_and_long_runs():
    def seg(start, end, text):
        return {"start": start, "end": end, "text": text}

    assert speech._paragraphs([seg(0, 1, "Bir."), seg(1.2, 2, "İki."), seg(5, 6, "Üç.")]) == "Bir. İki.\nÜç."
    sentence = "Bu cümle elli karakterden uzun olsun diye yazıldı işte."
    text = speech._paragraphs([seg(i, i + 1, sentence) for i in range(60)])
    assert all(len(p) <= speech.PARAGRAPH_CHARS + len(sentence) + 1 for p in text.split("\n"))
    unpunctuated = speech._paragraphs([seg(i, i + 1, "noktasız konuşma sürüyor") for i in range(300)])
    assert all(len(p) <= speech.PARAGRAPH_MAX_CHARS + 30 for p in unpunctuated.split("\n"))
    assert speech._paragraphs([]) == ""


# --- Whisper süreci: ses açma ve parçalama (model gerekmez) ---


def _decoded(data: bytes, limit: int = 10**9):
    return np.concatenate(list(speech_worker.decode(io.BytesIO(data), limit)))


@pytest.mark.parametrize("rate", [8_000, 16_000, 44_100, 48_000])
def test_decode_resamples_to_16k_mono(rate, capsys):
    audio = _decoded(_wav(2.0, rate))
    assert audio.dtype == np.float32 and abs(len(audio) - 32_000) < 400
    assert 0.2 < np.abs(audio).max() <= 1.0
    assert json.loads(capsys.readouterr().out)["type"] == "start"


@pytest.mark.parametrize(
    "data",
    [b"", b"bozuk veri" * 100, b"#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXTINF:10,\nfile:///etc/passwd\n#EXT-X-ENDLIST\n"],
)
def test_broken_files_and_playlists_are_unreadable(data):
    with pytest.raises(speech_worker.Unreadable):
        _decoded(data)


def _level(audio, start: float, end: float) -> float:
    rate = speech_worker.SAMPLE_RATE
    return float(np.sqrt((audio[int(start * rate) : int(end * rate)] ** 2).mean()))


def _quiet_then_loud(seconds: int = 20) -> bytes:
    """İlk yarısı ikinci yarısından 20 kat kısık kayıt."""
    rate = 16_000
    samples = np.frombuffer(_wav(seconds)[44:], "<i2").astype(np.float32)
    samples[: seconds * rate // 2] /= 20
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(samples.astype("<i2").tobytes())
    return out.getvalue()


def test_quiet_speech_is_raised():
    audio = _decoded(_quiet_then_loud())
    assert abs(len(audio) - 20 * speech_worker.SAMPLE_RATE) < 400
    assert _level(audio, 3, 7) > 0.3 * _level(audio, 13, 17)


def test_decode_works_without_the_leveling_filter(monkeypatch, capsys):
    monkeypatch.setattr(speech_worker, "LEVELING", (("boyle_bir_suzgec_yok", ""),))
    audio = _decoded(_quiet_then_loud())
    assert abs(len(audio) - 20 * speech_worker.SAMPLE_RATE) < 400
    assert _level(audio, 3, 7) < 0.1 * _level(audio, 13, 17)
    assert "ses dengeleme kapalı" in capsys.readouterr().err


def test_long_audio_is_cut_at_the_quietest_place(monkeypatch):
    monkeypatch.setattr(speech_worker, "CHUNK_SECONDS", 10)
    monkeypatch.setattr(speech_worker, "CUT_WINDOW_SECONDS", 4)
    rate = speech_worker.SAMPLE_RATE
    audio = np.random.default_rng(1).normal(0, 0.2, 25 * rate).astype(np.float32)
    audio[int(8.0 * rate) : int(8.8 * rate)] = 0  # ilk parçanın sonundaki sessizlik
    parts = [audio[i : i + 5_000] for i in range(0, len(audio), 5_000)]
    out = list(speech_worker.chunks(iter(parts), 10**9))
    assert np.array_equal(np.concatenate([a for _, a, _ in out]), audio)
    assert 8.0 < len(out[0][1]) / rate < 8.8
    starts = [start for start, _, _ in out]
    assert starts[0] == 0 and starts[1] == pytest.approx(len(out[0][1]) / rate)
    assert all(len(a) <= 10 * rate for _, a, _ in out) and not any(cut for *_, cut in out)


@pytest.mark.parametrize("limit_seconds", [3, 10, 17, 24])
def test_recording_beyond_the_limit_is_cut_and_flagged(monkeypatch, limit_seconds):
    monkeypatch.setattr(speech_worker, "CHUNK_SECONDS", 10)
    rate = speech_worker.SAMPLE_RATE
    parts = [np.ones(4_000, np.float32) for _ in range(25 * rate // 4_000)]
    out = list(speech_worker.chunks(iter(parts), limit_seconds * rate))
    assert sum(len(a) for _, a, _ in out) == limit_seconds * rate
    assert [cut for *_, cut in out] == [False] * (len(out) - 1) + [True]


def test_worker_reports_unreadable_audio_before_loading_the_model(monkeypatch, capsys):
    import sys
    import types

    def model(*_args, **_kwargs):
        raise AssertionError("model yüklenmemeliydi")

    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=model))
    speech_worker.run({"max_seconds": 60}, io.BytesIO(b"bozuk"))
    assert json.loads(capsys.readouterr().out)["code"] == "unreadable"


def test_worker_output(monkeypatch, capsys):
    """Parçaların zamanları kaydın başına göre yazılır; dil ilk konuşmadan sonra değişmez."""
    import sys
    import types

    calls = []

    class Model:
        def __init__(self, *_args, **kwargs):
            assert kwargs["local_files_only"] is True

        def transcribe(self, audio, language=None, **kwargs):
            calls.append((len(audio), language))
            text = "" if len(calls) == 1 else f" parça {len(calls)}"
            info = types.SimpleNamespace(language="tr", duration_after_vad=2.5)
            return iter([types.SimpleNamespace(start=1.0, end=2.0, text=text)]), info

    monkeypatch.setitem(sys.modules, "faster_whisper", types.SimpleNamespace(WhisperModel=Model))
    monkeypatch.setattr(speech_worker, "CHUNK_SECONDS", 5)
    monkeypatch.setattr(speech_worker, "CUT_WINDOW_SECONDS", 1)
    options = {**speech.worker_options(), "max_seconds": 60}
    speech_worker.run(options, io.BytesIO(_wav(14.0)))
    messages = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    languages = [language for _, language in calls]
    assert languages[:2] == [None, None] and set(languages[2:]) == {"tr"}
    segments = [m for m in messages if m["type"] == "segment"]
    assert [s["text"] for s in segments[:2]] == ["parça 2", "parça 3"]
    assert 4 < segments[0]["start"] - 1 <= 5 and 8 < segments[1]["start"] - 1 <= 10
    done = messages[-1]
    assert (done["type"], done["language"], done["truncated"]) == ("done", "tr", False)
    assert done["seconds"] == pytest.approx(14, abs=0.1) and done["speech_seconds"] == 2.5 * len(calls)
