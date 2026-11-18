"""Sunucunun iki dilli olması: hata mesajları isteğin dilinde (Accept-Language), özet ise istenen dilde yazılır."""
import ast
import pathlib

import pytest

from app import i18n, summarize
from app.config import settings
from tests.test_summary import _ai_root_files, _pdf_text, _ready_file

APP = pathlib.Path(__file__).resolve().parent.parent / "app"
EN = {"Accept-Language": "en"}


# --- Accept-Language -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "language"),
    [
        (None, "tr"),
        ("", "tr"),
        ("en", "en"),
        ("en-US,en;q=0.9", "en"),
        ("tr-TR", "tr"),
        ("de-DE,en;q=0.8,tr;q=0.5", "en"),
        ("de, fr", "tr"),
        ("tr;q=0.4, en;q=0.6", "en"),
        ("en;q=0, tr", "tr"),
    ],
)
def test_accept_language_picks_the_best_supported_language(header, language):
    assert i18n.parse_accept_language(header) == language


def test_error_messages_follow_the_request_language(client, storage, login_as):
    login_as(uid="u1")
    missing = "/files/00000000-0000-0000-0000-000000000000"
    assert client.get(missing).json()["detail"] == "Dosya bulunamadı"  # başlık yok: Türkçe (eski sürümler)
    assert client.get(missing, headers={"Accept-Language": "tr"}).json()["detail"] == "Dosya bulunamadı"
    assert client.get(missing, headers=EN).json()["detail"] == "File not found"
    # Değişkenli mesajlar da çevrilir.
    r = client.post("/files/init", json={"name": "büyük.bin", "size": 11 * 1024**2}, headers=EN)
    assert r.status_code == 413
    assert r.json()["detail"] == "The file is too large. On the Free plan you can upload at most 10 MB per file."


def test_coded_errors_translate_only_their_message(client, storage, login_as, monkeypatch):
    login_as(uid="u1")
    monkeypatch.setattr(settings, "llm_base_url", "http://llm.test/v1")
    monkeypatch.setattr(settings, "llm_model", "test-model")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    r = client.post(f"/files/{fid}/summary", headers=EN)  # ücretsiz plan: bulut özeti yok
    assert r.status_code == 402
    assert r.json()["detail"] == {
        "code": "plus_required",
        "message": "AI summaries in the cloud are exclusive to the Plus plan. "
        "On the free plan, files are summarized only on the phone.",
    }


def test_restored_items_get_a_suffix_in_the_request_language():
    assert i18n.restored_suffix(1, "tr") == " (geri yüklendi)"
    assert i18n.restored_suffix(2, "tr") == " (geri yüklendi 2)"
    assert i18n.restored_suffix(1, "en") == " (restored)"
    assert i18n.restored_suffix(3, "en") == " (restored 3)"


def _turkish_messages() -> list[tuple[str, int, str]]:
    """Koddaki kullanıcıya giden Türkçe hata mesajları: HTTPException / SummaryError / yardımcılarına verilen sabitler ve
    bu çağrılarda adıyla kullanılan modül sabitleri."""
    callers = {"HTTPException", "SummaryError", "_unauthorized", "_plan_error", "JSONResponse", "translate"}
    found: list[tuple[str, int, str]] = []
    for path in APP.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        constants = {
            target.id: node.value.value
            for node in tree.body
            if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
            for target in node.targets
            if isinstance(target, ast.Name)
        }
        # f-string'lerin sabit parçaları ayrı mesaj değildir (değişkenli mesajlar kalıplarla çevrilir, aşağıda sınanır).
        in_fstring = {id(v) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for v in node.values}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
            if name not in callers:
                continue
            for arg in [*node.args, *(k.value for k in node.keywords)]:
                for sub in ast.walk(arg):
                    text = None
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and id(sub) not in in_fstring:
                        text = sub.value
                    elif isinstance(sub, ast.Name) and sub.id in constants:
                        text = constants[sub.id]
                    if text and any(ch in text for ch in "çğıöşüÇĞİÖŞÜ"):
                        found.append((path.name, node.lineno, text))
    return found


def test_every_error_message_has_an_english_translation():
    messages = _turkish_messages()
    assert len(messages) > 40
    missing = [m for m in messages if not i18n.has_translation(m[2])]
    assert missing == []
    # Değişkenli mesajlar (f-string) kalıplarla çevrilir.
    assert i18n.translate("Ücretsiz planda en çok 1 dosya özetlenebilir. Sınırsız özet için Plus'a geçin.", "en") == (
        "On the free plan, at most 1 file can be summarized. Go Plus for unlimited summaries."
    )
    assert i18n.translate("Gold planı tanımlı değil.", "en") == "The Gold plan isn't defined."


# --- Özetin dili --------------------------------------------------------------------------------------------------


@pytest.fixture()
def plus(monkeypatch):
    """Kullanıcı Plus sayılır (bulut özeti açık)."""
    from app.routers import files as files_router

    monkeypatch.setattr(files_router, "current_plan", lambda db, user: ("Plus", 20 * 1024**3))


@pytest.fixture()
def english_llm(monkeypatch):
    monkeypatch.setattr(settings, "llm_base_url", "http://llm.test/v1")
    monkeypatch.setattr(settings, "llm_model", "test-model")
    calls: list[tuple[str, str]] = []

    def fake_chat(system, user, max_tokens=None):
        calls.append((system, user))
        return "Summary: short\n\nKey points:\n- one"

    monkeypatch.setattr(summarize, "_chat", fake_chat)
    return calls


def test_cloud_summary_is_written_in_the_requested_language(client, storage, login_as, plus, english_llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "notes.txt", b"merhaba dunya", "text/plain")
    r = client.post(f"/files/{fid}/summary", json={"language": "en"})
    assert r.status_code == 200, r.text
    system, user = english_llm[0]
    assert "İngilizce" in user and "Türkçe" not in user
    assert "Write the whole summary in English." in system and '"Key points:"' in system
    (result,) = _ai_root_files(client)
    assert result["name"] == "notes - summary.pdf"
    text = _pdf_text(storage.contents[f"{client.get('/me').json()['id']}/{result['id']}"])
    assert "Summarized with Arkive" in text and "Source file: notes.txt" in text and "Page 1" in text
    assert "Arkive ile özetlenmiştir" not in text
    assert client.get(f"/files/{fid}/summary").json()["summary"] == "Summary: short\n\nKey points:\n- one"


def test_summary_language_defaults_to_the_request_language(client, storage, login_as, plus, english_llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "notes.txt", b"merhaba dunya", "text/plain")
    assert client.post(f"/files/{fid}/summary", headers=EN).status_code == 200
    assert "İngilizce" in english_llm[0][1]
    # Uygulama İngilizce olsa da özet dili ayrıca Türkçe seçilebilir.
    other = _ready_file(client, storage, "b.txt", b"baska bir metin", "text/plain")
    assert client.post(f"/files/{other}/summary", json={"language": "tr"}, headers=EN).status_code == 200
    system, user = english_llm[-1]
    assert "Türkçe" in user and system == summarize.SYSTEM_PROMPT


def test_english_truncated_note_is_recognized(client, storage, login_as, plus, english_llm, monkeypatch):
    monkeypatch.setattr(settings, "summary_max_chars", 5)
    login_as(uid="u1")
    fid = _ready_file(client, storage, "notes.txt", b"merhaba dunya", "text/plain")
    out = client.post(f"/files/{fid}/summary", json={"language": "en"}).json()
    assert out["truncated"] is True and out["summary"].endswith("only its first part was summarized.)")
    assert client.get(f"/files/{fid}/summary").json()["truncated"] is True


def test_phone_summary_without_pdf_gets_english_labels(client, storage, login_as):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "notes.txt", b"merhaba dunya", "text/plain")
    r = client.put(
        f"/files/{fid}/summary", json={"summary": "Summary: written on the phone.", "model": "m", "language": "en"}
    )
    assert r.status_code == 200, r.text
    (result,) = _ai_root_files(client)
    assert result["name"] == "notes - summary.pdf"
    text = _pdf_text(storage.contents[f"{client.get('/me').json()['id']}/{result['id']}"])
    assert "Summarized with Arkive" in text and "Summary" in text and "written on the phone." in text


def test_english_pdf_text_is_cleaned_like_the_turkish_one():
    from app.ai_results import _clean_summary_text

    raw = "Summarized with Arkive\nSource file: notes.txt\nSummary: short\nKey points:\n- one\nPage 1\n"
    assert _clean_summary_text(raw) == "Summary: short\nKey points:\n- one"


def test_unknown_summary_language_falls_back_to_turkish():
    with summarize.summary_language("de"):
        assert summarize.current_summary_language() == "tr"
    with summarize.summary_language("en"):
        assert summarize.truncated_note().startswith("\n\n(The file")
    assert summarize.truncated_note() == summarize.TRUNCATED_NOTE
