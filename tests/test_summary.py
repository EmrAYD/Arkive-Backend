import io
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from docx import Document

from app import legacy_doc, summarize
from app.config import settings


def _make_pdf_with_text(text: str) -> bytes:
    """İçinde gerçek metin olan en küçük PDF (tek sayfa, Helvetica). Metin sayfaya sığsın diye en çok 70 karakterlik
    satırlara bölünür: PyMuPDF yalnızca sayfanın içinde kalan metni okur (sayfa dışına taşan yazı görünmez)."""
    lines: list[str] = []
    for word in text.split(" "):
        if lines and len(lines[-1]) + 1 + len(word) <= 70:
            lines[-1] += " " + word
        else:
            lines.append(word)
    body = " T* ".join(f"({line}) Tj" for line in lines)
    stream = f"BT /F1 12 Tf 14 TL 72 720 Td {body} ET".encode()
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, xref)
    return out


def _blank_pdf() -> bytes:
    import pymupdf

    with pymupdf.open() as doc:
        doc.new_page(width=612, height=792)
        return doc.tobytes()


def _docx(text: str) -> bytes:
    d = Document()
    d.add_paragraph(text)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _plus_plan(monkeypatch):
    """Bu dosyadaki testler özetlemenin kendisini sınar: kullanıcı Plus sayılır (bulut özeti açık, özet sınırı yok).
    Plan sınırlarını sınayan testler [real_plans] ile gerçek plan kuralına döner."""
    from app.routers import files as files_router

    monkeypatch.setattr(files_router, "current_plan", lambda db, user: ("Plus", 20 * 1024**3))


@pytest.fixture()
def real_plans(monkeypatch):
    """Kullanıcının gerçek planı (plan satırı/aboneliği yoksa Free) kullanılır."""
    from app import plans
    from app.routers import files as files_router

    monkeypatch.setattr(files_router, "current_plan", plans.current_plan)


@pytest.fixture()
def llm(monkeypatch):
    """LLM yapılandırılmış ve çağrıları kaydedilen sahte sohbet."""
    monkeypatch.setattr(settings, "llm_base_url", "http://llm.test/v1")
    monkeypatch.setattr(settings, "llm_model", "test-model")
    monkeypatch.setattr(settings, "summary_file_kinds", "text,pdf,docx")  # varsayılan yalnızca "text"; testler hepsini açar
    calls: list[tuple[str, str]] = []

    def fake_chat(system, user, max_tokens=None):
        calls.append((system, user))
        return "ÖZET: kısa"

    monkeypatch.setattr(summarize, "_chat", fake_chat)
    return calls


def _ready_file(client, storage, name, data: bytes, mime=None):
    extra = {"mime_type": mime} if mime else {}
    r = client.post("/files/init", json={"name": name, "size": len(data), **extra})
    assert r.status_code == 201, r.text
    meta = r.json()
    key = meta["upload_url"].removeprefix("https://fake-storage.test/put/")
    storage.objects[key] = len(data)
    storage.contents[key] = data
    done = client.post(f"/files/{meta['file']['id']}/complete")
    assert done.status_code == 200, done.text
    return done.json()["id"]


def test_requires_login(client, storage):
    assert client.post("/files/00000000-0000-0000-0000-000000000000/summary").status_code == 401


def test_summarizes_text_file(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "notlar.txt", "Toplantı salı günü yapılacak.".encode(), "text/plain")
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["summary"], body["model"], body["source"], body["truncated"]) == ("ÖZET: kısa", "test-model", "cloud", False)
    assert "Toplantı salı günü" in llm[0][1]  # belge LLM'e gitti
    assert "yönergeye" in llm[0][0]            # sistem mesajı: belgedeki komutlara uyma


def test_summarizes_pdf_and_docx(client, storage, login_as, llm):
    login_as(uid="u1")
    pdf = _ready_file(client, storage, "rapor.pdf", _make_pdf_with_text("Hello summary world " + "word " * 30))
    assert client.post(f"/files/{pdf}/summary").status_code == 200
    assert "Hello summary world" in llm[-1][1]
    docx = _ready_file(client, storage, "tez.docx", _docx("Docx icerigi burada"))
    assert client.post(f"/files/{docx}/summary").status_code == 200
    assert "Docx icerigi burada" in llm[-1][1]


def test_turkish_legacy_encoding_is_decoded(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "eski.txt", "çalışma öğrenci ğüşiİ".encode("cp1254"))
    assert client.post(f"/files/{fid}/summary").status_code == 200
    assert "çalışma öğrenci" in llm[-1][1]


def test_scanned_pdf_without_text_is_422_when_model_has_no_vision(client, storage, login_as, llm, monkeypatch):
    login_as(uid="u1")
    monkeypatch.setattr(settings, "llm_vision", False)
    fid = _ready_file(client, storage, "tarama.pdf", _blank_pdf())
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 422
    assert "metin" in r.json()["detail"]
    assert llm == []  # metin yoksa LLM çağrılmaz


def _image_pdf(pages: int) -> bytes:
    """Her sayfası tek bir resimden ibaret (taranmış belge gibi) PDF."""
    from PIL import Image

    imgs = [Image.new("RGB", (200, 300), (i * 40 % 255, 100, 200)) for i in range(pages)]
    buf = io.BytesIO()
    imgs[0].save(buf, "PDF", save_all=True, append_images=imgs[1:])
    return buf.getvalue()


def test_scanned_pdf_is_sent_as_page_images_to_vision_model(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "tarama.pdf", _image_pdf(2))
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200, r.text
    assert len(llm) == 1                       # 2 sayfa tek istekte
    content = llm[0][1]
    assert isinstance(content, list)
    images = [p for p in content if p["type"] == "image_url"]
    assert len(images) == 2
    assert images[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert r.json()["truncated"] is False


def test_many_pages_are_batched_and_capped(client, storage, login_as, llm, monkeypatch):
    login_as(uid="u1")
    monkeypatch.setattr(settings, "vision_max_pages", 5)
    monkeypatch.setattr(settings, "vision_pages_per_request", 2)
    fid = _ready_file(client, storage, "tarama.pdf", _image_pdf(7))
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200
    assert len(llm) == 3 + 1                   # 5 sayfa => 2+2+1 grup + birleştirme
    assert r.json()["truncated"] is True       # 7 sayfanın yalnızca 5'i okundu


def test_text_pdf_with_enough_words_stays_text_only(client, storage, login_as, llm):
    login_as(uid="u1")
    words = " ".join(["kelime"] * 60)           # tek sayfada 60 kelime: taranmış sayılmaz
    fid = _ready_file(client, storage, "metin.pdf", _make_pdf_with_text(words))
    assert client.post(f"/files/{fid}/summary").status_code == 200
    assert isinstance(llm[0][1], str)           # görsel gönderilmedi


def test_visual_heuristics():
    assert summarize._is_visual(words=900, pages=3, images=9) is True    # çok görsel
    assert summarize._is_visual(words=900, pages=40, images=6) is False  # oran düşük
    # 38 slaytlık ders sunumu: her sayfada resim var ama yazı da var. Resim yolu yalnızca ilk 12 sayfayı okurdu, bu yüzden metin yolu.
    assert summarize._is_visual(words=2200, pages=38, images=33) is False
    assert summarize._is_visual(words=10, pages=38, images=33) is True   # aynı uzunlukta ama taranmış: resim yolu
    assert summarize._is_visual(words=10, pages=5, images=0) is True     # taranmış
    assert summarize._is_visual(words=900, pages=3, images=2) is False


def test_corrupt_pdf_is_422(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "bozuk.pdf", b"bu bir pdf degil")
    assert client.post(f"/files/{fid}/summary").status_code == 422


def test_unsupported_type_is_415(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "foto.png", b"\x89PNG....", "image/png")
    assert client.post(f"/files/{fid}/summary").status_code == 415


def test_too_large_is_413(client, storage, login_as, llm, monkeypatch):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "uzun.txt", b"a" * 100, "text/plain")
    monkeypatch.setattr(settings, "summary_max_file_bytes", 50)
    assert client.post(f"/files/{fid}/summary").status_code == 413


def test_llm_not_configured_is_503(client, storage, login_as, monkeypatch):
    login_as(uid="u1")
    monkeypatch.setattr(settings, "llm_base_url", "")
    fid = _ready_file(client, storage, "a.txt", b"merhaba", "text/plain")
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 503


def test_llm_failure_is_502(client, storage, login_as, monkeypatch):
    login_as(uid="u1")
    monkeypatch.setattr(settings, "llm_base_url", "http://127.0.0.1:9/v1")  # kapalı port
    monkeypatch.setattr(settings, "llm_model", "m")
    monkeypatch.setattr(settings, "llm_timeout_seconds", 2)
    fid = _ready_file(client, storage, "a.txt", b"merhaba", "text/plain")
    assert client.post(f"/files/{fid}/summary").status_code == 502


def test_other_users_file_is_404(client, storage, login_as, llm):
    login_as(uid="u1", email="a@a.com")
    fid = _ready_file(client, storage, "a.txt", b"merhaba", "text/plain")
    login_as(uid="u2", email="b@b.com")
    assert client.post(f"/files/{fid}/summary").status_code == 404


def test_trashed_file_is_404(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba", "text/plain")
    assert client.delete(f"/files/{fid}").status_code == 204
    assert client.post(f"/files/{fid}/summary").status_code == 404


def test_long_text_is_summarized_in_parts_then_merged(client, storage, login_as, llm):
    login_as(uid="u1")
    big = ("Bu cümle belgenin bir parçasıdır. " * 40 + "\n") * 40   # ~55 bin karakter => birkaç parça
    fid = _ready_file(client, storage, "uzun.txt", big.encode(), "text/plain")
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200
    parts = summarize._chunks(summarize.extract(big.encode(), "uzun.txt", "text/plain").text)
    assert len(parts) > 1
    assert len(llm) == len(parts) + 1                  # her parça + birleştirme
    assert "BÖLÜM ÖZETLERİ" in llm[-1][1]


def test_text_beyond_limit_is_truncated_flag(client, storage, login_as, llm, monkeypatch):
    login_as(uid="u1")
    monkeypatch.setattr(settings, "summary_max_chars", 100)
    fid = _ready_file(client, storage, "uzun.txt", ("kelime " * 100).encode(), "text/plain")
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200 and r.json()["truncated"] is True


# --- Kayıtlı özet: has_summary, GET/PUT, tekrar özetleme yok, aynı içerik tek özeti paylaşır ------------------------


def _file(client, fid):
    return client.get(f"/files/{fid}").json()


def test_default_kinds_include_text_pdf_and_docx():
    from app.summarize import enabled_kinds

    assert settings.summary_file_kinds == "text,pdf,docx"
    assert enabled_kinds() == {"text", "pdf", "docx"}


def test_kinds_can_be_restricted_to_plain_text(client, storage, login_as, monkeypatch):
    login_as(uid="u1")
    monkeypatch.setattr(settings, "llm_base_url", "http://llm.test/v1")
    monkeypatch.setattr(settings, "llm_model", "m")
    monkeypatch.setattr(settings, "summary_file_kinds", "text")
    pdf = _ready_file(client, storage, "rapor.pdf", _make_pdf_with_text("x " * 50))
    docx = _ready_file(client, storage, "tez.docx", _docx("merhaba"))
    assert client.post(f"/files/{pdf}/summary").status_code == 415
    assert client.post(f"/files/{docx}/summary").status_code == 415
    assert client.put(f"/files/{pdf}/summary", json={"summary": "x"}).status_code == 415


def test_has_summary_flag_follows_the_summary(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    assert _file(client, fid)["has_summary"] is False
    assert client.get(f"/files/{fid}/summary").status_code == 404
    assert client.post(f"/files/{fid}/summary").status_code == 200
    assert _file(client, fid)["has_summary"] is True
    assert client.get("/files").json()[0]["has_summary"] is True
    got = client.get(f"/files/{fid}/summary").json()
    assert got["summary"] == "ÖZET: kısa" and got["source"] == "cloud"


def test_second_summarize_returns_stored_summary_without_calling_llm(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    first = client.post(f"/files/{fid}/summary").json()
    calls_after_first = len(llm)
    second = client.post(f"/files/{fid}/summary")
    assert second.status_code == 200
    assert second.json()["summary"] == first["summary"]
    assert len(llm) == calls_after_first  # ikinci kez üretilmedi


def test_local_summary_is_saved_and_blocks_cloud_resummary(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    r = client.put(f"/files/{fid}/summary", json={"summary": "  Telefonda üretildi.  ", "model": "gemma3-1b"})
    assert r.status_code == 200, r.text
    assert (r.json()["summary"], r.json()["source"], r.json()["model"]) == ("Telefonda üretildi.", "local", "gemma3-1b")
    assert _file(client, fid)["has_summary"] is True
    # Özet varken bulut isteği yeniden üretmez; telefonun özeti döner
    again = client.post(f"/files/{fid}/summary").json()
    assert again["summary"] == "Telefonda üretildi." and llm == []
    # Özet varken ikinci PUT mevcut özeti ezmez
    r2 = client.put(f"/files/{fid}/summary", json={"summary": "Başka"})
    assert r2.json()["summary"] == "Telefonda üretildi."


def test_put_validates_summary(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba", "text/plain")
    assert client.put(f"/files/{fid}/summary", json={"summary": "   "}).status_code == 422
    assert client.put(f"/files/{fid}/summary", json={"summary": "x" * 20_001}).status_code == 422
    assert client.put(f"/files/{fid}/summary", json={}).status_code == 422


def test_reuploaded_identical_file_is_already_summarized(client, storage, login_as, llm):
    login_as(uid="u1")
    first = _ready_file(client, storage, "a.txt", b"ayni icerik", "text/plain")
    assert client.post(f"/files/{first}/summary").status_code == 200
    # Aynı içerik, başka adla yeniden yükleniyor: yükleme biter bitmez has_summary true, özet hazır.
    second = _ready_file(client, storage, "kopya.txt", b"ayni icerik", "text/plain")
    assert _file(client, second)["has_summary"] is True
    assert client.get(f"/files/{second}/summary").json()["summary"] == "ÖZET: kısa"
    calls = len(llm)
    assert client.post(f"/files/{second}/summary").status_code == 200
    assert len(llm) == calls  # tekrar özetlenmedi


def test_complete_response_already_carries_has_summary(client, storage, login_as, llm):
    login_as(uid="u1")
    first = _ready_file(client, storage, "a.txt", b"ayni", "text/plain")
    client.post(f"/files/{first}/summary")
    data = b"ayni"
    meta = client.post("/files/init", json={"name": "b.txt", "size": len(data), "mime_type": "text/plain"}).json()
    key = meta["upload_url"].removeprefix("https://fake-storage.test/put/")
    storage.objects[key] = len(data)
    storage.contents[key] = data
    done = client.post(f"/files/{meta['file']['id']}/complete").json()
    assert done["has_summary"] is True


def test_different_content_is_not_summarized(client, storage, login_as, llm):
    login_as(uid="u1")
    a = _ready_file(client, storage, "a.txt", b"bir", "text/plain")
    client.post(f"/files/{a}/summary")
    b = _ready_file(client, storage, "b.txt", b"iki", "text/plain")
    assert _file(client, b)["has_summary"] is False


def test_summary_is_not_shared_between_users(client, storage, login_as, llm):
    login_as(uid="u1", email="a@a.com")
    a = _ready_file(client, storage, "a.txt", b"ayni icerik", "text/plain")
    client.post(f"/files/{a}/summary")
    login_as(uid="u2", email="b@b.com")
    b = _ready_file(client, storage, "a.txt", b"ayni icerik", "text/plain")
    assert _file(client, b)["has_summary"] is False
    assert client.get(f"/files/{b}/summary").status_code == 404


def test_summary_survives_deleting_the_last_source_file_and_is_shared_with_copies(
    client, storage, login_as, llm, session_factory
):
    from sqlalchemy import select
    from app.models import AIResult

    login_as(uid="u1")
    a = _ready_file(client, storage, "a.txt", b"ayni icerik", "text/plain")
    client.post(f"/files/{a}/summary")
    b = _ready_file(client, storage, "b.txt", b"ayni icerik", "text/plain")

    def summaries():
        with session_factory() as db:
            return len(db.scalars(select(AIResult)).all())

    assert summaries() == 1
    client.delete(f"/files/{a}")
    client.request("POST", "/trash/delete", json={"file_ids": [a], "folder_ids": []})
    assert summaries() == 1                      # kopya (b) hâlâ var: sonuç kaydı ona devredildi
    assert _file(client, b)["has_summary"] is True
    assert client.get(f"/files/{b}/summary").json()["summary"] == "ÖZET: kısa"
    client.delete(f"/files/{b}")
    client.request("POST", "/trash/delete", json={"file_ids": [b], "folder_ids": []})
    # Son kaynak dosya gitti ama özet ve .txt dosyası kalır: aynı dosya yeniden yüklenince özet hazır gelir.
    assert summaries() == 1
    again = _ready_file(client, storage, "yeni-ad.txt", b"ayni icerik", "text/plain")
    assert _file(client, again)["has_summary"] is True
    assert client.get(f"/files/{again}/summary").json()["summary"] == "ÖZET: kısa"
    assert len(_ai_root_files(client)) == 1


def test_rename_keeps_summary(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba", "text/plain")
    client.post(f"/files/{fid}/summary")
    client.patch(f"/files/{fid}", json={"name": "yeni.txt"})
    assert _file(client, fid)["has_summary"] is True


def test_truncated_note_is_stored_with_the_summary(client, storage, login_as, llm, monkeypatch):
    login_as(uid="u1")
    monkeypatch.setattr(settings, "summary_max_chars", 100)
    fid = _ready_file(client, storage, "uzun.txt", ("kelime " * 100).encode(), "text/plain")
    r = client.post(f"/files/{fid}/summary").json()
    assert r["truncated"] is True and "yalnızca ilk bölümü" in r["summary"]
    assert "yalnızca ilk bölümü" in client.get(f"/files/{fid}/summary").json()["summary"]


# --- Özet, "AI Sonuçlarım" sayfasının en üstünde .txt dosyası olur; ai_results tablosuna da yazılır -------------------------


def _ai_root_files(client):
    return client.get("/files", params={"location": "ai_results"}).json()


def _home_root_files(client):
    return client.get("/files").json()


def _ai_rows(session_factory):
    from sqlalchemy import select

    from app.models import AIResult

    with session_factory() as db:
        return list(db.scalars(select(AIResult).order_by(AIResult.date)))


def _pdf_text(data: bytes) -> str:
    import pymupdf

    with pymupdf.open(stream=data, filetype="pdf") as doc:
        return "\n".join(page.get_text() for page in doc)


def test_summary_becomes_a_pdf_file_at_the_top_of_ai_results(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "notlar.txt", b"merhaba dunya", "text/plain")
    used_before = client.get("/me").json()["used_storage"]
    assert client.post(f"/files/{fid}/summary").status_code == 200

    files = _ai_root_files(client)
    assert [f["name"] for f in files] == ["notlar - özet.pdf"]
    result = files[0]
    assert result["folder_id"] is None and result["mime_type"] == "application/pdf"
    assert result["status"] == "ready" and result["in_ai_results"] is True
    data = storage.contents[f"{client.get('/me').json()['id']}/{result['id']}"]
    assert data.startswith(b"%PDF")
    text = _pdf_text(data)
    assert "Arkive ile özetlenmiştir" in text and "Kaynak dosya: notlar.txt" in text and "kısa" in text
    assert client.get("/me").json()["used_storage"] == used_before + result["size"]
    assert _file(client, fid)["in_ai_results"] is False
    # Ana sayfanın en üstünde görünmez; kaynak dosya orada kalır.
    assert [f["id"] for f in _home_root_files(client)] == [fid]
    # Özetler klasörü artık oluşturulmaz.
    assert client.get("/folders", params={"location": "ai_results"}).json() == []


def test_local_summary_is_saved_as_file_too(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    assert client.put(f"/files/{fid}/summary", json={"summary": "Telefonda yazıldı.", "model": "m"}).status_code == 200
    files = _ai_root_files(client)
    assert len(files) == 1
    key = f"{client.get('/me').json()['id']}/{files[0]['id']}"
    assert "Telefonda yazıldı." in _pdf_text(storage.contents[key])


def test_ai_results_table_gets_a_done_row_for_cloud_summary(client, storage, login_as, llm, session_factory):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    client.post(f"/files/{fid}/summary")
    rows = _ai_rows(session_factory)
    assert len(rows) == 1
    row = rows[0]
    assert str(row.file_id) == fid and row.status == "done"
    assert not hasattr(row, "folder_id")  # sonucun klasörü, sonuç dosyasının klasörüdür (ai_results.folder_id kaldırıldı)
    assert row.model == "test-model" and not hasattr(row, "result")  # tabloda yalnızca model tutulur
    assert str(row.result_file_id) == _ai_root_files(client)[0]["id"]
    # Özetin metni sonuç dosyasından aynen geri okunur.
    out = client.get(f"/files/{fid}/summary").json()
    assert (out["summary"], out["source"], out["model"]) == ("ÖZET: kısa", "cloud", "test-model")


def test_ai_results_table_gets_a_done_row_for_local_summary(client, storage, login_as, llm, session_factory):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    client.put(f"/files/{fid}/summary", json={"summary": "Telefonda yazıldı.", "model": "gemma"})
    (row,) = _ai_rows(session_factory)
    assert row.status == "done" and row.model == "gemma (telefonda)"
    out = client.get(f"/files/{fid}/summary").json()
    assert (out["summary"], out["source"], out["model"]) == ("Telefonda yazıldı.", "local", "gemma")


def test_failed_cloud_summary_leaves_a_failed_row_that_is_reused(client, storage, login_as, llm, session_factory, monkeypatch):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")

    def boom(system, user, max_tokens=None):
        raise summarize.SummaryError(502, "Yapay zeka yanıt vermedi.")

    monkeypatch.setattr(summarize, "_chat", boom)
    assert client.post(f"/files/{fid}/summary").status_code == 502
    assert client.post(f"/files/{fid}/summary").status_code == 502
    (row,) = _ai_rows(session_factory)  # ikinci deneme yeni satır açmadı
    assert row.status == "failed" and row.model is None and row.result_file_id is None
    assert _file(client, fid)["has_summary"] is False

    monkeypatch.setattr(summarize, "_chat", lambda system, user, max_tokens=None: "ÖZET: düzeldi")
    assert client.post(f"/files/{fid}/summary").status_code == 200
    (row,) = _ai_rows(session_factory)
    assert row.status == "done" and row.model == "test-model"
    assert client.get(f"/files/{fid}/summary").json()["summary"] == "ÖZET: düzeldi"


def test_second_summary_request_does_not_create_another_file_or_row(client, storage, login_as, llm, session_factory):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    client.post(f"/files/{fid}/summary")
    client.post(f"/files/{fid}/summary")
    client.put(f"/files/{fid}/summary", json={"summary": "başka"})
    assert len(_ai_root_files(client)) == 1
    assert len(_ai_rows(session_factory)) == 1


def test_same_named_sources_get_numbered_result_names(client, storage, login_as, llm):
    login_as(uid="u1")
    first = _ready_file(client, storage, "rapor.txt", b"birinci icerik", "text/plain")
    second = _ready_file(client, storage, "rapor.md", b"ikinci icerik", "text/markdown")
    client.post(f"/files/{first}/summary")
    client.post(f"/files/{second}/summary")
    assert sorted(f["name"] for f in _ai_root_files(client)) == ["rapor - özet (1).pdf", "rapor - özet.pdf"]


def test_result_files_cannot_be_summarized_again(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    client.post(f"/files/{fid}/summary")
    result_id = _ai_root_files(client)[0]["id"]
    assert client.post(f"/files/{result_id}/summary").status_code == 415
    assert client.put(f"/files/{result_id}/summary", json={"summary": "x"}).status_code == 415


def test_result_files_move_only_between_ai_results_folders(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    client.post(f"/files/{fid}/summary")
    result_id = _ai_root_files(client)[0]["id"]
    ai_folder = client.post("/folders", json={"name": "Derslerim", "location": "ai_results"}).json()
    home_folder = client.post("/folders", json={"name": "Ev"}).json()

    assert client.patch(f"/files/{result_id}", json={"folder_id": home_folder["id"]}).status_code == 400
    moved = client.patch(f"/files/{result_id}", json={"folder_id": ai_folder["id"]})
    assert moved.status_code == 200 and moved.json()["folder_id"] == ai_folder["id"]
    assert _ai_root_files(client) == []
    assert [f["id"] for f in client.get("/files", params={"folder_id": ai_folder["id"]}).json()] == [result_id]
    # Geri AI Sonuçlarım'ın en üstüne (ana sayfaya değil).
    back = client.patch(f"/files/{result_id}", json={"folder_id": None})
    assert back.status_code == 200
    assert [f["id"] for f in _ai_root_files(client)] == [result_id]
    assert [f["id"] for f in _home_root_files(client)] == [fid]
    # Normal dosya AI klasörüne taşınamaz.
    assert client.patch(f"/files/{fid}", json={"folder_id": ai_folder["id"]}).status_code == 400


def test_summary_endpoint_returns_the_result_file_id(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    posted = client.post(f"/files/{fid}/summary").json()
    result_id = _ai_root_files(client)[0]["id"]
    assert posted["result_file_id"] == result_id
    assert client.get(f"/files/{fid}/summary").json()["result_file_id"] == result_id


def test_result_file_in_trash_keeps_the_summary_until_permanently_deleted(
    client, storage, login_as, llm, session_factory
):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    client.post(f"/files/{fid}/summary")
    result_id = _ai_root_files(client)[0]["id"]

    # Çöpe atmak özeti silmez: düğme dolu kalır, özet açılır, yeniden özetleme kapalıdır.
    assert client.delete(f"/files/{result_id}").status_code in (200, 204)
    assert _file(client, fid)["has_summary"] is True
    assert client.get(f"/files/{fid}/summary").json()["summary"] == "ÖZET: kısa"
    assert len(_ai_rows(session_factory)) == 1

    # Çöp kutusundan da silince sonuç kaydı gider ve dosya yeniden özetlenebilir.
    assert client.request("POST", "/trash/delete", json={"file_ids": [result_id], "folder_ids": []}).status_code == 200
    assert _file(client, fid)["has_summary"] is False
    assert client.get(f"/files/{fid}/summary").status_code == 404
    assert _ai_rows(session_factory) == []
    again = client.post(f"/files/{fid}/summary")
    assert again.status_code == 200
    assert _file(client, fid)["has_summary"] is True
    new_files = _ai_root_files(client)
    assert len(new_files) == 1 and new_files[0]["id"] != result_id
    assert again.json()["result_file_id"] == new_files[0]["id"]


def test_restoring_the_result_file_from_trash_keeps_everything(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    client.post(f"/files/{fid}/summary")
    result_id = _ai_root_files(client)[0]["id"]
    client.delete(f"/files/{result_id}")
    assert client.post("/trash/restore", json={"file_ids": [result_id], "folder_ids": []}).status_code == 200
    assert [f["id"] for f in _ai_root_files(client)] == [result_id]
    assert _file(client, fid)["has_summary"] is True


def test_storage_failure_when_writing_the_file_fails_the_summary(client, storage, login_as, llm, monkeypatch, session_factory):
    # Özetin metni yalnızca sonuç dosyasında tutulduğu için dosya yazılamazsa özet kaydedilmiş sayılmaz.
    from app.storage import StorageError

    real_put = storage.put_object

    def boom(*a, **k):
        raise StorageError("down")

    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    monkeypatch.setattr(storage, "put_object", boom)
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 503 and "kaydedilemedi" in r.text
    assert _file(client, fid)["has_summary"] is False
    assert _ai_root_files(client) == []
    (row,) = _ai_rows(session_factory)
    assert row.status == "failed" and row.result_file_id is None

    monkeypatch.setattr(storage, "put_object", real_put)  # depolama düzelince yeniden denenebilir
    assert client.post(f"/files/{fid}/summary").status_code == 200
    (row,) = _ai_rows(session_factory)
    assert row.status == "done" and row.result_file_id is not None


def test_deleting_the_source_keeps_the_result_file_and_blocks_a_second_summary(
    client, storage, login_as, llm, session_factory
):
    login_as(uid="u1")
    a = _ready_file(client, storage, "rapor.txt", b"merhaba dunya", "text/plain")
    client.post(f"/files/{a}/summary")
    result_id = _ai_root_files(client)[0]["id"]
    client.delete(f"/files/{a}")
    client.request("POST", "/trash/delete", json={"file_ids": [a], "folder_ids": []})

    (row,) = _ai_rows(session_factory)
    assert row.file_id is None and str(row.result_file_id) == result_id and row.status == "done"
    assert [f["id"] for f in _ai_root_files(client)] == [result_id]

    b = _ready_file(client, storage, "rapor-kopya.txt", b"merhaba dunya", "text/plain")
    assert _file(client, b)["has_summary"] is True
    assert client.get(f"/files/{b}/summary").json()["result_file_id"] == result_id
    calls_before = len(llm)
    assert client.post(f"/files/{b}/summary").status_code == 200
    assert len(llm) == calls_before            # yeniden özetlenmedi
    assert len(_ai_root_files(client)) == 1    # ikinci .txt oluşmadı

    # Özet dosyası da kalıcı silinirse kayıt gider ve dosya yeniden özetlenebilir.
    client.delete(f"/files/{result_id}")
    client.request("POST", "/trash/delete", json={"file_ids": [result_id], "folder_ids": []})
    assert _file(client, b)["has_summary"] is False


def test_source_summary_of_another_user_does_not_leak(client, storage, login_as, llm):
    login_as(uid="u1")
    a = _ready_file(client, storage, "a.txt", b"gizli icerik", "text/plain")
    client.post(f"/files/{a}/summary")
    client.delete(f"/files/{a}")
    client.request("POST", "/trash/delete", json={"file_ids": [a], "folder_ids": []})
    login_as(uid="u2", email="b@b.com")
    b = _ready_file(client, storage, "a.txt", b"gizli icerik", "text/plain")
    assert _file(client, b)["has_summary"] is False
    assert client.get(f"/files/{b}/summary").status_code == 404


def test_failed_attempt_rows_are_removed_when_the_source_is_deleted(client, storage, login_as, llm, session_factory, monkeypatch):
    login_as(uid="u1")
    a = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")

    def boom(system, user, max_tokens=None):
        raise summarize.SummaryError(502, "Yapay zeka yanıt vermedi.")

    monkeypatch.setattr(summarize, "_chat", boom)
    client.post(f"/files/{a}/summary")
    assert len(_ai_rows(session_factory)) == 1
    client.delete(f"/files/{a}")
    client.request("POST", "/trash/delete", json={"file_ids": [a], "folder_ids": []})
    assert _ai_rows(session_factory) == []


# --- Parolalı dosyalar -------------------------------------------------------------------------------------

DATA = __import__("pathlib").Path(__file__).parent / "data"
WORD_PASSWORD = "parola123"  # tests/data/encrypted-*.docx bu parolayla şifrelenmiştir (içinde "Gizli belge" yazar)


def _encrypted_pdf(text: str, user_password: str, owner_password: str = "sahip") -> bytes:
    import pymupdf

    with pymupdf.open(stream=_make_pdf_with_text(text + " " + "word " * 30), filetype="pdf") as doc:
        return doc.tobytes(
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            user_pw=user_password,
            owner_pw=owner_password,
            permissions=pymupdf.PDF_PERM_ACCESSIBILITY | pymupdf.PDF_PERM_PRINT,  # kopyalama/değiştirme kısıtlı
        )


def _error_code(response):
    return response.json()["detail"]["code"]


def test_encrypted_pdf_asks_for_a_password_without_leaving_a_failed_row(client, storage, login_as, llm, session_factory):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "gizli.pdf", _encrypted_pdf("Gizli rapor icerigi", "123456"))
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 423 and _error_code(r) == "password_required"
    assert llm == []                        # LLM'e hiçbir şey gitmedi
    assert _ai_rows(session_factory) == []  # "başarısız" satırı da açılmadı


def test_wrong_pdf_password_is_423_invalid(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "gizli.pdf", _encrypted_pdf("Gizli rapor icerigi", "123456"))
    r = client.post(f"/files/{fid}/summary", json={"password": "yanlis"})
    assert r.status_code == 423 and _error_code(r) == "password_invalid"
    assert llm == []


def test_correct_pdf_password_summarizes_and_is_not_stored(client, storage, login_as, llm, session_factory):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "gizli.pdf", _encrypted_pdf("Gizli rapor icerigi", "123456"))
    r = client.post(f"/files/{fid}/summary", json={"password": "123456"})
    assert r.status_code == 200, r.text
    assert "Gizli rapor icerigi" in llm[-1][1]
    (row,) = _ai_rows(session_factory)
    assert row.status == "done" and "123456" not in str(row.model) and "123456" not in r.text


def test_pdf_that_only_has_an_owner_password_needs_no_password(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "kisitli.pdf", _encrypted_pdf("Kopyalama kisitli belge", user_password=""))
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200, r.text
    assert "Kopyalama kisitli belge" in llm[-1][1]


@pytest.mark.parametrize("fixture", ["encrypted-standard.docx", "encrypted-agile.docx"])
def test_encrypted_docx_password_flow(client, storage, login_as, llm, session_factory, fixture):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "gizli.docx", (DATA / fixture).read_bytes())
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 423 and _error_code(r) == "password_required"
    r = client.post(f"/files/{fid}/summary", json={"password": "yanlis"})
    assert r.status_code == 423 and _error_code(r) == "password_invalid"
    assert llm == [] and _ai_rows(session_factory) == []
    r = client.post(f"/files/{fid}/summary", json={"password": WORD_PASSWORD})
    assert r.status_code == 200, r.text
    assert "Gizli belge" in llm[-1][1] and "ğüşıöç" in llm[-1][1]


def test_stored_summary_is_returned_without_asking_for_the_password_again(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "gizli.pdf", _encrypted_pdf("Gizli rapor icerigi", "123456"))
    assert client.post(f"/files/{fid}/summary", json={"password": "123456"}).status_code == 200
    calls = len(llm)
    again = client.post(f"/files/{fid}/summary")
    assert again.status_code == 200 and len(llm) == calls


def test_password_is_ignored_for_files_that_are_not_encrypted(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "acik.txt", b"Herkese acik metin", "text/plain")
    assert client.post(f"/files/{fid}/summary", json={"password": "gereksiz"}).status_code == 200
    docx = _ready_file(client, storage, "acik.docx", _docx("Acik docx"))
    assert client.post(f"/files/{docx}/summary", json={"password": "gereksiz"}).status_code == 200
    assert "Acik docx" in llm[-1][1]


def test_broken_ole_docx_is_422_not_500(client, storage, login_as, llm):
    login_as(uid="u1")
    data = bytes.fromhex("D0CF11E0A1B11AE1") + b"\0" * 2000
    fid = _ready_file(client, storage, "bozuk.docx", data)
    assert client.post(f"/files/{fid}/summary").status_code == 422
    assert client.post(f"/files/{fid}/summary", json={"password": "x"}).status_code == 422


def test_password_too_long_is_rejected(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    assert client.post(f"/files/{fid}/summary", json={"password": "x" * 300}).status_code == 422


# --- Özet PDF'i ve şablonlar -------------------------------------------------------------------------------

_TURKISH_SUMMARY = (
    "Özet: Çalışma ğüşıöç ĞÜŞİÖÇ harflerini içerir.\n\nÖnemli noktalar:\n- Birinci madde\n- İkinci madde\n\n"
    "## Sonuç\nBu bir **kalın** paragraftır."
)


def _font_runs(pdf: bytes) -> list[tuple[str, float, str]]:
    """PDF'teki (metin, punto, yazı tipi) üçlüleri."""
    import pymupdf

    runs: list[tuple[str, float, str]] = []
    with pymupdf.open(stream=pdf, filetype="pdf") as doc:
        for page in doc:
            for block in page.get_text("dict")["blocks"]:
                for line in block.get("lines", []):
                    for span in line["spans"]:
                        if span["text"].strip():
                            runs.append((span["text"].strip(), round(span["size"], 1), span["font"]))
    return runs


def test_default_template_is_times_like_with_14pt_bold_headings_and_12pt_body():
    from app import summary_pdf

    runs = _font_runs(summary_pdf.render("rapor.docx", _TURKISH_SUMMARY))
    by_text = {t: (size, font) for t, size, font in runs}
    size, font = by_text["Özet"]
    assert size == 14 and "Bold" in font and "LiberationSerif" in font
    size, font = by_text["Önemli noktalar"]
    assert size == 14 and "Bold" in font
    size, font = by_text["Çalışma ğüşıöç ĞÜŞİÖÇ harflerini içerir."]
    assert size == 12 and "LiberationSerif" in font and "Bold" not in font


@pytest.mark.parametrize("template", ["klasik", "akademik", "modern", "kompakt"])
def test_every_template_renders_turkish_text(template):
    from app import summary_pdf

    text = _pdf_text(summary_pdf.render("ğüşıİ.docx", _TURKISH_SUMMARY, template))
    for part in ("ğüşıöç ĞÜŞİÖÇ", "Önemli noktalar", "Birinci madde", "Sonuç", "kalın"):
        assert part in text, (template, part)


def test_unknown_or_missing_template_falls_back_to_default():
    from app import summary_pdf

    assert summary_pdf.template_for(None).id == summary_pdf.DEFAULT_TEMPLATE
    assert summary_pdf.template_for("yok-boyle-sablon").id == summary_pdf.DEFAULT_TEMPLATE
    assert summary_pdf.render("a.txt", "Merhaba dünya.", "yok").startswith(b"%PDF")


def test_markdown_and_phone_formats_are_split_into_blocks():
    from app import summary_pdf

    blocks = summary_pdf.parse_blocks("# Başlık\nBir satır\nikinci satır\n\n- madde\n3. numaralı\n**Kalın başlık**\nÖzet: kısa metin")
    assert blocks == [
        ("heading", "Başlık", ""),
        ("paragraph", "Bir satır ikinci satır", ""),
        ("bullet", "madde", "•"),
        ("bullet", "numaralı", "3."),
        ("heading", "Kalın başlık", ""),
        ("heading", "Özet", ""),
        ("paragraph", "kısa metin", ""),
    ]


def test_special_characters_in_the_summary_do_not_break_the_pdf():
    from app import summary_pdf

    nasty = "<b>açık etiket & ters </i> < > &amp; **eşleşmeyen\n- <script>x</script>"
    assert summary_pdf.render("<x>&.txt", nasty).startswith(b"%PDF")


def test_cloud_summary_uses_the_template_from_the_request(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "notlar.txt", b"merhaba dunya", "text/plain")
    assert client.post(f"/files/{fid}/summary", json={"template": "modern"}).status_code == 200
    (result,) = _ai_root_files(client)
    data = storage.contents[f"{client.get('/me').json()['id']}/{result['id']}"]
    assert any("LiberationSans" in font for _, _, font in _font_runs(data))


def test_local_summary_uses_the_template_from_the_request(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "notlar.txt", b"merhaba dunya", "text/plain")
    r = client.put(f"/files/{fid}/summary", json={"summary": "Özet: telefonda üretildi", "model": "m", "template": "akademik"})
    assert r.status_code == 200
    (result,) = _ai_root_files(client)
    data = storage.contents[f"{client.get('/me').json()['id']}/{result['id']}"]
    assert "telefonda üretildi" in _pdf_text(data) and result["name"] == "notlar - özet.pdf"


def test_summary_file_falls_back_to_txt_if_pdf_rendering_fails(client, storage, login_as, llm, monkeypatch):
    from app import summary_pdf

    def boom(*args, **kwargs):
        raise RuntimeError("yazı tipi yok")

    monkeypatch.setattr(summary_pdf, "render", boom)
    login_as(uid="u1")
    fid = _ready_file(client, storage, "notlar.txt", b"merhaba dunya", "text/plain")
    assert client.post(f"/files/{fid}/summary").status_code == 200
    (result,) = _ai_root_files(client)
    assert result["name"] == "notlar - özet.txt" and result["mime_type"] == "text/plain"
    assert client.get(f"/files/{fid}/summary").json()["summary"] == "ÖZET: kısa"  # düz metinden de geri okunur


def test_long_summary_text_is_read_back_exactly_from_the_pdf(client, storage, login_as, llm, monkeypatch):
    long = "Özet: Uzun bir belge.\n\nÖnemli noktalar:\n" + "\n".join(
        f"- {i}. madde: " + "çok uzun bir cümle ğüşiöç İ " * 8 for i in range(1, 60)
    )
    monkeypatch.setattr(summarize, "_chat", lambda system, user, max_tokens=None: long)
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    assert client.post(f"/files/{fid}/summary").json()["summary"] == long.strip()
    out = client.get(f"/files/{fid}/summary").json()
    assert out["summary"] == long.strip() and out["truncated"] is False


def test_summary_is_read_from_page_text_when_the_pdf_has_no_hidden_summary(
    client, storage, login_as, llm, monkeypatch, session_factory
):
    # Bu sürümden önce yazılmış (görünmez özet alanı olmayan) PDF'ler: metin sayfalardan okunur, başlık atılır.
    from app import ai_results

    monkeypatch.setattr(ai_results, "_with_summary", lambda pdf, summary: pdf)
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    client.post(f"/files/{fid}/summary")
    summary = client.get(f"/files/{fid}/summary").json()["summary"]
    assert "kısa" in summary and "Arkive ile özetlenmiştir" not in summary and "Kaynak dosya" not in summary


# --- Telefonun ürettiği PDF ------------------------------------------------------------------------------


def _b64(data: bytes) -> str:
    import base64

    return base64.b64encode(data).decode()


def test_local_summary_stores_the_pdf_made_on_the_phone_as_is(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "notlar.txt", b"merhaba dunya", "text/plain")
    phone_pdf = _make_pdf_with_text("Telefonda uretilen PDF")
    r = client.put(
        f"/files/{fid}/summary", json={"summary": "Özet: telefonda", "model": "m", "pdf_base64": _b64(phone_pdf)}
    )
    assert r.status_code == 200
    (result,) = _ai_root_files(client)
    assert result["name"] == "notlar - özet.pdf" and result["mime_type"] == "application/pdf"
    stored = storage.contents[f"{client.get('/me').json()['id']}/{result['id']}"]
    assert result["size"] == len(stored)
    # Görünüm telefondaki gibi kalır; yalnızca özetin metni görünmez bir alan olarak eklenir.
    assert _pdf_text(stored) == _pdf_text(phone_pdf)
    out = client.get(f"/files/{fid}/summary").json()
    assert out["result_file_id"] == result["id"] and out["summary"] == "Özet: telefonda"


@pytest.mark.parametrize(
    "bad",
    ["###", _b64(b"bu pdf degil"), _b64(b"%PDF-1.4 bozuk"), _b64(b"")],
)
def test_invalid_phone_pdf_falls_back_to_the_server_rendered_pdf(client, storage, login_as, llm, bad):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "notlar.txt", b"merhaba dunya", "text/plain")
    r = client.put(f"/files/{fid}/summary", json={"summary": "Özet: sunucu üretir", "pdf_base64": bad})
    assert r.status_code == 200
    (result,) = _ai_root_files(client)
    data = storage.contents[f"{client.get('/me').json()['id']}/{result['id']}"]
    assert result["mime_type"] == "application/pdf" and "sunucu üretir" in _pdf_text(data)


def test_oversized_phone_pdf_is_ignored(client, storage, login_as, llm, monkeypatch):
    from app import ai_results

    monkeypatch.setattr(ai_results, "MAX_CLIENT_PDF_BYTES", 10)
    login_as(uid="u1")
    fid = _ready_file(client, storage, "notlar.txt", b"merhaba dunya", "text/plain")
    client.put(f"/files/{fid}/summary", json={"summary": "Özet: kısa", "pdf_base64": _b64(_make_pdf_with_text("x"))})
    (result,) = _ai_root_files(client)
    data = storage.contents[f"{client.get('/me').json()['id']}/{result['id']}"]
    assert "kısa" in _pdf_text(data)


def test_chat_disables_thinking_and_drops_think_blocks(monkeypatch):
    monkeypatch.setattr(settings, "llm_base_url", "http://llm.test/v1")
    monkeypatch.setattr(settings, "llm_model", "qwen")
    sent = {}

    def sse(text):
        return "data: " + json.dumps({"choices": [{"delta": {"content": text}}]})

    class FakeStream:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def raise_for_status(self):
            pass

        def iter_lines(self):
            yield sse("<think>\nönce düşün\n</think>\n\nÖzet")
            yield ""
            yield sse(": kısa.")
            yield "data: [DONE]"

    def fake_stream(method, url, json, headers, timeout):
        sent.update(method=method, url=url, payload=json)
        return FakeStream()

    monkeypatch.setattr(summarize.httpx, "stream", fake_stream)
    assert summarize._chat("sistem", "belge") == "Özet: kısa."
    assert sent["url"] == "http://llm.test/v1/chat/completions"
    assert sent["payload"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert sent["payload"]["stream"] is True


# --- İptal: istemci gidince özetleme durur, süren model çağrısı kesilir ----------------------------------------------


@pytest.fixture
def streaming_llm(monkeypatch):
    """Gerçek bir HTTP sunucusu: her 20 ms'de bir "kelime" akıtır (en çok 500). Kaç kelime yazıldığını ve bağlantının
    ne zaman koptuğunu kaydeder; model sunucusunun (llama-server) davranışının küçük bir taklidi."""
    state = {"sent": 0, "broken": threading.Event(), "requests": 0, "total": 500}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            state["requests"] += 1
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                for _ in range(state["total"]):
                    chunk = json.dumps({"choices": [{"delta": {"content": "kelime "}}]})
                    self.wfile.write(f"data: {chunk}\n\n".encode())
                    self.wfile.flush()
                    state["sent"] += 1
                    time.sleep(0.02)
                self.wfile.write(b"data: [DONE]\n\n")
            except (BrokenPipeError, ConnectionResetError):
                state["broken"].set()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(settings, "llm_base_url", f"http://127.0.0.1:{server.server_port}/v1")
    monkeypatch.setattr(settings, "llm_model", "m")
    yield state
    server.shutdown()


def test_chat_reads_the_streamed_answer(streaming_llm):
    streaming_llm["total"] = 5
    assert summarize._chat("sistem", "belge") == "kelime kelime kelime kelime kelime"


def test_cancelling_stops_the_model_call_mid_generation(streaming_llm):
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    started = time.monotonic()
    with summarize.cancellable(cancel), pytest.raises(summarize.Cancelled):
        summarize._chat("sistem", "belge")
    assert time.monotonic() - started < 3          # 500 kelime 10 sn sürerdi; iptalde hemen çıkar
    assert streaming_llm["broken"].wait(2)          # bağlantı kapandı: sunucu üretimi bırakmak zorunda
    assert streaming_llm["sent"] < 100


def test_cancelled_before_start_never_calls_the_model(streaming_llm):
    cancel = threading.Event()
    cancel.set()
    with summarize.cancellable(cancel), pytest.raises(summarize.Cancelled):
        summarize._chat("sistem", "belge")
    assert streaming_llm["requests"] == 0


def test_cancel_reaches_parallel_chunk_calls_and_stops_later_ones(streaming_llm, monkeypatch):
    monkeypatch.setattr(settings, "llm_concurrency", 2)
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    big = ("Bu cümle belgenin bir parçasıdır. " * 40 + "\n") * 40  # birkaç parça
    with summarize.cancellable(cancel), pytest.raises(summarize.Cancelled):
        summarize.summarize_text(big)
    assert streaming_llm["requests"] <= 2          # ilk dalgadan sonra yeni çağrı başlamadı


def test_cancelled_summary_marks_the_attempt_failed(client, storage, login_as, llm, session_factory, monkeypatch):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")

    def cancelled(extracted):
        raise summarize.Cancelled

    monkeypatch.setattr(summarize, "summarize", cancelled)
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 499
    (row,) = _ai_rows(session_factory)
    assert row.status == "failed" and row.model is None
    assert _file(client, fid)["has_summary"] is False


# --- Özetleme işi bağlantıdan bağımsızdır: uygulama kapanınca sürer, yalnızca "Durdur" durdurur ----------------------


@pytest.fixture
def slow_summary(monkeypatch):
    """Serbest bırakılana kadar süren (ve iptali yoklayan) sahte özetleme. Kaç kez çağrıldığını sayar."""
    state = {"release": threading.Event(), "started": threading.Event(), "calls": 0}

    def slow(extracted):
        state["calls"] += 1
        state["started"].set()
        while not state["release"].is_set():
            summarize._check_cancelled()
            time.sleep(0.01)
        return "ÖZET: uzun sürdü"

    monkeypatch.setattr(summarize, "summarize", slow)
    yield state
    state["release"].set()


def _client_leaves(monkeypatch):
    """İstemci bağlantıyı bıraktı (uygulama arka plana alındı ya da kapatıldı)."""
    from starlette.requests import Request

    async def gone(self):
        return True

    monkeypatch.setattr(Request, "is_disconnected", gone)


def _wait_for_status(session_factory, wanted, timeout=5):
    """Özetleme işi bitene kadar bekler, sonra kaydın [wanted] durumunda olduğunu doğrular.

    İş sürerken veritabanı yoklanmaz: testlerdeki SQLite tek bağlantıyı bütün iş parçacıklarıyla paylaşır (StaticPool);
    işin açık işlemi sürerken başka bir iş parçacığının oturumu kapanırsa (ROLLBACK) işin yazdıkları da geri alınırdı.
    Üretimde (PostgreSQL, bağlantı havuzu) her iş parçacığının kendi bağlantısı vardır."""
    from app import summary_jobs

    deadline = time.monotonic() + timeout
    while summary_jobs._jobs and time.monotonic() < deadline:
        time.sleep(0.02)
    rows = _ai_rows(session_factory)
    assert rows and rows[0].status == wanted, f"kayıt {wanted} olmadı: {[r.status for r in rows]}"
    return rows[0]


def test_summary_keeps_running_after_the_app_disconnects(
    client, storage, login_as, llm, session_factory, monkeypatch, slow_summary
):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    with monkeypatch.context() as m:
        _client_leaves(m)
        assert client.post(f"/files/{fid}/summary").status_code == 499  # yanıtı bekleyen kalmadı
    assert slow_summary["started"].wait(2)
    from app import summary_jobs

    assert summary_jobs._jobs  # iş durmadı: sunucuda sürüyor
    slow_summary["release"].set()
    row = _wait_for_status(session_factory, "done")
    assert row.result_file_id is not None
    out = client.get(f"/files/{fid}/summary").json()
    assert out["summary"] == "ÖZET: uzun sürdü" and _file(client, fid)["has_summary"] is True


def test_reconnecting_joins_the_running_summary_instead_of_starting_again(
    client, storage, login_as, llm, session_factory, monkeypatch, slow_summary
):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    with monkeypatch.context() as m:
        _client_leaves(m)
        client.post(f"/files/{fid}/summary")
    assert slow_summary["started"].wait(2)

    answer = {}
    second = threading.Thread(target=lambda: answer.update(r=client.post(f"/files/{fid}/summary")))
    second.start()  # uygulama yeniden açıldı ve aynı dosyayı sordu
    time.sleep(0.2)
    slow_summary["release"].set()
    second.join(5)
    assert answer["r"].status_code == 200 and answer["r"].json()["summary"] == "ÖZET: uzun sürdü"
    assert slow_summary["calls"] == 1  # ikinci istek yeni özetleme başlatmadı
    assert len(_ai_rows(session_factory)) == 1 and len(_ai_root_files(client)) == 1


def test_join_only_never_starts_a_new_summary(client, storage, login_as, llm, session_factory):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    r = client.post(f"/files/{fid}/summary", json={"join_only": True})
    assert r.status_code == 404 and _error_code(r) == "no_running_summary"
    assert llm == [] and _ai_rows(session_factory) == []
    # Özet varsa katılma isteği kayıtlı özeti döndürür.
    client.post(f"/files/{fid}/summary")
    r = client.post(f"/files/{fid}/summary", json={"join_only": True})
    assert r.status_code == 200 and r.json()["summary"] == "ÖZET: kısa"


def test_join_only_waits_for_the_running_summary(
    client, storage, login_as, llm, session_factory, monkeypatch, slow_summary
):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    with monkeypatch.context() as m:
        _client_leaves(m)
        client.post(f"/files/{fid}/summary")
    assert slow_summary["started"].wait(2)
    threading.Timer(0.2, slow_summary["release"].set).start()
    r = client.post(f"/files/{fid}/summary", json={"join_only": True})
    assert r.status_code == 200 and r.json()["summary"] == "ÖZET: uzun sürdü" and slow_summary["calls"] == 1


def test_cancel_endpoint_stops_the_running_summary(
    client, storage, login_as, llm, session_factory, monkeypatch, slow_summary
):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    with monkeypatch.context() as m:
        _client_leaves(m)
        client.post(f"/files/{fid}/summary")
    assert slow_summary["started"].wait(2)
    assert client.post(f"/files/{fid}/summary/cancel").status_code == 204
    row = _wait_for_status(session_factory, "failed")
    assert row.result_file_id is None and _ai_root_files(client) == []
    assert _file(client, fid)["has_summary"] is False
    # Durdurulan dosya yeniden özetlenebilir.
    slow_summary["release"].set()
    assert client.post(f"/files/{fid}/summary").json()["summary"] == "ÖZET: uzun sürdü"


def test_cancel_that_arrives_before_the_job_starts_prevents_it(client, storage, login_as, llm, session_factory):
    from app import summary_jobs

    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    started = time.monotonic()
    assert client.post(f"/files/{fid}/summary/cancel").status_code == 204  # dosya okunurken "Durdur"
    me = client.get("/me").json()["id"]
    assert summary_jobs.cancel_requested(uuid.UUID(me), uuid.UUID(fid), since=started)
    # Durdur'dan SONRA gönderilen yeni istek ise normal özetlenir (eski iptal onu etkilemez).
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200 and llm


def test_cancel_without_a_running_summary_is_harmless(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    assert client.post(f"/files/{fid}/summary/cancel").status_code == 204
    login_as(uid="u2")
    assert client.post(f"/files/{fid}/summary/cancel").status_code == 404  # başkasının dosyası


def test_summaries_left_processing_by_a_restart_are_marked_failed(client, storage, login_as, session_factory):
    from app import ai_results
    from app.models import AIResult, File

    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    with session_factory() as db:
        file = db.get(File, uuid.UUID(fid))
        ai_results.begin(db, file)
        assert ai_results.fail_unfinished(db) == 1
        assert db.query(AIResult).one().status == "failed"


# --- Ders notu: konu başlıkları ve kod blokları aynen korunur ---------------------------------------------------------

_KOD = 'int i = 1;\nwhile (i <= 100) {\n    System.out.println(i);\n    i++;\n}'


def test_code_blocks_keep_indentation_and_become_one_block():
    from app import summary_pdf

    blocks = summary_pdf.parse_blocks(f"## while\n- Koşul doğruyken çalışır.\n```java\n{_KOD}\n```\nSon cümle.")
    assert blocks == [
        ("heading", "while", ""),
        ("bullet", "Koşul doğruyken çalışır.", "•"),
        ("code", _KOD, ""),
        ("paragraph", "Son cümle.", ""),
    ]
    assert summary_pdf.parse_blocks("```\nbitmeyen kod")[0] == ("code", "bitmeyen kod", "")  # kesilmiş model çıktısı


def test_pdf_renders_code_blocks_with_monospace_text():
    from app import summary_pdf

    pdf = summary_pdf.render("ders.pdf", f"## while\n```\n{_KOD}\n```")
    text = _pdf_text(pdf)
    assert "while (i <= 100) {" in text and "i++;" in text and "```" not in text


def test_lecture_notes_are_joined_as_sections_not_rewritten(monkeypatch, llm):
    """Bölüm özetleri konu başlığı ve kod içeriyorsa model onları yeniden yazmaz; alt alta konur, kod bozulmaz."""
    calls = []

    def fake_chat(system, user, max_tokens=None):
        calls.append(user[:40])
        if "BÖLÜM:" in user:
            n = user.split(". bölümüdür")[0].split()[-1].split("/")[0]
            return f"## Konu {n}\n- Kural {n}.\n```java\n{_KOD}\n```"
        if user.startswith(summarize._DOC_ASK[:30]):
            return "Java döngüleri üzerine ders sunumu."
        return "Önemli noktalar:\n- while'da sayaç artırılmazsa sonsuz döngü olur."

    monkeypatch.setattr(summarize, "_chat", fake_chat)
    text = ("Döngü konusu bir ders cümlesidir. " * 40 + "\n") * 40
    out = summarize.summarize_text(text)
    parts = summarize._chunks(text)
    assert len(parts) > 1
    assert out.startswith("Özet: Java döngüleri üzerine ders sunumu.")
    assert out.count(_KOD) == len(parts)                      # her bölümün kodu aynen duruyor
    assert out.index("## Konu 1") < out.index("## Konu 2")   # sıra korunuyor
    assert out.rstrip().endswith("sonsuz döngü olur.") and "Önemli noktalar:" in out
    assert len(calls) == len(parts) + 2                      # bölümler + (ne olduğu, önemli noktalar); birleştirme yok


def test_repeated_heading_at_a_chunk_boundary_is_written_once():
    out = summarize._join_sections(["## for\n- a", "## For\n- b", "## break\n- c"])
    assert out == "## for\n- a\n\n- b\n\n## break\n- c"


_DERS = (
    "Döngüler\nwhile döngüsü koşul doğru olduğu sürece çalışır.\n"
    "int i = 1;\nwhile (i <= 3) {\nSystem.out.println(i);\ni.+;\n}\n1\n2\n3\n"
    + "Bu satır döngü konusunun açıklamasıdır. " * 400
)


def test_lecture_code_is_copied_by_the_server_not_written_by_the_model(monkeypatch, llm):
    """Model yalnızca [KOD-n] işaretini yazar; özetteki kod metindeki koddur (bozuk "i.+" düzeltilmiş, çıktısıyla)."""
    prompts = []

    def fake_chat(system, user, max_tokens=None):
        prompts.append(user)
        if "BÖLÜM:" in user or user.rstrip().endswith("BELGE:") or "BELGE:" in user[:3000]:
            return "## Döngüler\n- while koşul doğruyken çalışır.\n- Bu örnek 1, 2, 3 yazar.\n[KOD-1]"
        if user.startswith(summarize._DOC_ASK[:30]):
            return "Java döngü dersi."
        return "Önemli noktalar:\n- Sayaç artırılmazsa sonsuz döngü olur."

    monkeypatch.setattr(summarize, "_chat", fake_chat)
    out = summarize.summarize_text(_DERS)
    assert "```\nint i = 1;\nwhile (i <= 3) {\n    System.out.println(i);\n    i++;\n}\n// Çıktı: 1, 2, 3\n```" in out
    assert "[KOD-" not in out and out.count("```") == 2
    assert any("[KOD-1]\nint i = 1;" in p for p in prompts)       # model kodu görür
    assert not any("[KOD-1]" in p and "```" in p for p in prompts)  # ama kod bloğu yazması istenmez


def test_code_the_model_forgot_is_still_in_the_summary(monkeypatch, llm):
    monkeypatch.setattr(summarize, "_chat", lambda system, user, max_tokens=None: "## Konu\n- Yalnızca açıklama.")
    out = summarize.summarize_text("Giriş.\nint a = 1;\nSystem.out.println(a);\n")
    assert "System.out.println(a);" in out and "[KOD" not in out


def test_cut_off_last_key_point_is_dropped():
    assert summarize._drop_cut_item("Önemli noktalar:\n1. Tam madde.\n2. Bir diğeri.\n3. Yarım kal") == (
        "Önemli noktalar:\n1. Tam madde.\n2. Bir diğeri."
    )
    assert summarize._drop_cut_item("Önemli noktalar:\n1. Tam.\n2. Tam da.") == "Önemli noktalar:\n1. Tam.\n2. Tam da."


def test_pdf_inline_code_is_monospace_and_keeps_its_symbols():
    from app import summary_pdf

    assert summary_pdf._inline("yıldız `*` basılır **önemli**") == (
        'yıldız <font name="LibMono">*</font> basılır <b>önemli</b>'
    )
    text = _pdf_text(summary_pdf.render("a.pdf", "- Yıldız (`*`) ve `i++` yazılır."))
    assert "`" not in text and "(*)" in text and "i++" in text


def test_overview_sentence_is_written_from_topic_titles_and_never_cut_mid_sentence(monkeypatch, llm):
    seen = {}

    def fake_chat(system, user, max_tokens=None):
        if "BÖLÜM:" in user:
            n = user.split(". bölümüdür")[0].split()[-1].split("/")[0]
            return f"## Konu {n}\n- Bu örnek şunu gösterir ve çok uzun bir açıklama yazar.\n[KOD-9]"
        if user.startswith(summarize._DOC_ASK[:30]):
            seen["ask"] = user
            return "Java döngü dersidir. Kapsadığı konular arasında dizi ve"
        return "Önemli noktalar:\n- Madde."

    monkeypatch.setattr(summarize, "_chat", fake_chat)
    out = summarize.summarize_text("Ders cümlesi burada geçer. " * 800)
    assert out.startswith("Özet: Java döngü dersidir.\n")        # yarım kalan ikinci cümle atıldı
    assert "- Konu 1" in seen["ask"] and "açıklama" not in seen["ask"]   # modele yalnızca başlıklar verilir


def test_trim_to_sentence_keeps_a_single_unfinished_sentence():
    assert summarize._trim_to_sentence("Tek cümle ama yarım") == "Tek cümle ama yarım"
    assert summarize._trim_to_sentence("Bir. İki. Üçü yarım") == "Bir. İki."


# --- Eski Word belgesi (.doc) ------------------------------------------------------------------------------
# .doc, .docx ile aynı türdür ("docx"): aynı ayar, aynı akış, aynı parola kuralları. Örnek dosyalar LibreOffice ile
# hazırlandı; parolalıları RC4 (Office 97/2000) ve RC4 CryptoAPI yöntemleriyle şifrelidir (tests/data/make_encrypted_doc.py).

ENCRYPTED_DOCS = ["encrypted-lo-rc4.doc", "encrypted-rc4.doc", "encrypted-capi40.doc", "encrypted-capi128.doc"]


def test_word_family_is_one_kind():
    for name, mime in [
        ("tez.docx", None), ("eski.doc", None), ("SABLON.DOT", None), ("x.bin", "application/msword"),
        ("x.bin", "application/vnd.ms-word"), ("x.bin", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ]:
        assert summarize.kind_of(name, mime) == "docx", (name, mime)
    assert summarize.kind_of("tablo.xls", "application/vnd.ms-excel") is None
    assert summarize.kind_of("macro.docm", None) is None  # makrolu belge ön izlenir ama özetlenmez (uygulamadaki AiPolicy ile aynı)


def test_summarizes_legacy_doc_like_docx(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "ders.doc", (DATA / "plain-rich.doc").read_bytes(), "application/msword")
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200, r.text
    sent = llm[-1][1]
    assert "Algoritma Analizi Ders Notları" in sent and "ğüşiöçİĞÜŞÖÇ" in sent
    assert "for (int i = 0; i < 10; i++) {" in sent        # kod satırları olduğu gibi
    assert "H00 | H01 | H02" in sent                        # tablo satırı
    assert "HYPERLINK" not in sent and "\x13" not in sent   # alan kodları metne sızmaz
    assert "ÜSTBİLGİ" not in sent


def test_legacy_doc_is_unsupported_when_the_word_kind_is_off(client, storage, login_as, monkeypatch):
    login_as(uid="u1")
    monkeypatch.setattr(settings, "llm_base_url", "http://llm.test/v1")
    monkeypatch.setattr(settings, "llm_model", "m")
    monkeypatch.setattr(settings, "summary_file_kinds", "text,pdf")
    fid = _ready_file(client, storage, "ders.doc", (DATA / "plain-rich.doc").read_bytes(), "application/msword")
    assert client.post(f"/files/{fid}/summary").status_code == 415


@pytest.mark.parametrize("fixture", ENCRYPTED_DOCS)
def test_encrypted_legacy_doc_password_flow(client, storage, login_as, llm, session_factory, fixture):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "gizli.doc", (DATA / fixture).read_bytes(), "application/msword")
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 423 and _error_code(r) == "password_required"
    r = client.post(f"/files/{fid}/summary", json={"password": "yanlis"})
    assert r.status_code == 423 and _error_code(r) == "password_invalid"
    assert llm == [] and _ai_rows(session_factory) == []
    r = client.post(f"/files/{fid}/summary", json={"password": WORD_PASSWORD})
    assert r.status_code == 200, r.text
    assert "Başlık Bir" in llm[-1][1] and "public class A {" in llm[-1][1]
    (row,) = _ai_rows(session_factory)
    assert WORD_PASSWORD not in str(row.model) and WORD_PASSWORD not in r.text


def test_decrypted_legacy_doc_never_touches_the_disk(monkeypatch):
    # msoffcrypto eski .doc'un çözülmüş halini geçici dosyaya yazar; burada bellekte kalması denetlenir.
    import tempfile

    def no_disk(*a, **k):
        raise AssertionError("çözülmüş içerik diske yazıldı")

    monkeypatch.setattr(tempfile, "TemporaryFile", no_disk)
    monkeypatch.setattr(tempfile, "NamedTemporaryFile", no_disk)
    monkeypatch.setattr(tempfile, "mkstemp", no_disk)
    clear = summarize.unlock((DATA / "encrypted-capi128.doc").read_bytes(), "a.doc", "application/msword", WORD_PASSWORD)
    assert "Başlık Bir" in summarize.extract(clear, "a.doc", "application/msword").text


def test_decrypted_legacy_doc_equals_the_plain_one():
    plain = summarize.extract((DATA / "plain-small.doc").read_bytes(), "a.doc", None).text
    for fixture in ENCRYPTED_DOCS:
        clear = summarize.unlock((DATA / fixture).read_bytes(), "a.doc", None, WORD_PASSWORD)
        assert summarize.extract(clear, "a.doc", None).text == plain, fixture


def _doc_with_flags(bits: int) -> bytes:
    """Düz bir .doc'un FIB bayraklarına [bits] ekler (WordDocument akışı küçük bir dosyada kendi sektöründedir)."""
    data = bytearray((DATA / "plain-rich.doc").read_bytes())
    i = 512
    while i + 12 < len(data):
        if data[i] == 0xEC and data[i + 1] == 0xA5:
            flags = data[i + 0x0A] | (data[i + 0x0B] << 8) | bits
            data[i + 0x0A], data[i + 0x0B] = flags & 0xFF, flags >> 8
            return bytes(data)
        i += 512
    raise AssertionError("FIB bulunamadı")


def test_xor_obfuscated_doc_is_422_without_asking_for_a_password(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "eski.doc", _doc_with_flags(0x8100), "application/msword")
    for body in (None, {"password": "x"}):
        r = client.post(f"/files/{fid}/summary", json=body) if body else client.post(f"/files/{fid}/summary")
        assert r.status_code == 422, r.text
        assert "desteklenmiyor" in r.json()["detail"]
    assert llm == []


def test_password_is_ignored_for_plain_legacy_doc(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "acik.doc", (DATA / "plain-small.doc").read_bytes(), "application/msword")
    assert client.post(f"/files/{fid}/summary", json={"password": "gereksiz"}).status_code == 200
    assert "Başlık Bir" in llm[-1][1]


def test_broken_legacy_doc_is_422_not_500(client, storage, login_as, llm):
    login_as(uid="u1")
    good = (DATA / "plain-rich.doc").read_bytes()
    for name, data in {
        "bos.doc": bytes.fromhex("D0CF11E0A1B11AE1") + b"\0" * 2000,
        "kesik.doc": good[:700],
        "yazi.doc": "bu bir word belgesi degil".encode(),
    }.items():
        fid = _ready_file(client, storage, name, data, "application/msword")
        assert client.post(f"/files/{fid}/summary").status_code == 422, name
    assert llm == []


def test_legacy_doc_text_cleanup():
    clean = legacy_doc._clean
    assert clean("Merhaba\rDünya\r") == "Merhaba\nDünya\n"
    # alan: komut atılır, sonuç kalır; iç içe alan; sonuçsuz alan tümüyle atılır
    assert clean('Bkz. \x13 HYPERLINK "http://x" \x14bağlantı\x15 burada') == "Bkz. bağlantı burada"
    assert clean("a\x13 X \x13 Y \x14iç\x15 \x14dış\x15 b") == "adış b"
    assert clean("a\x13 TOC \x15b") == "ab"
    # tablo: hücre sonu \x07, satır sonu iki \x07; boş hücre fazladan \x07
    assert clean("a\x07b\x07\x07c\x07d\x07\x07") == "a | b\nc | d\n"
    assert clean("a\x07\x07\x07b\x07\x07") == "a\nb\n"
    # satır/sayfa sonu, sekme, resim ve not işaretleri
    assert clean("bir\x0biki\x0cüç\x01\x02\x05\x08x\ty") == "bir\niki\n\nüçx y"


def test_corrupted_word_files_never_crash_extraction():
    """Rastgele bozulmuş .doc (şifreli olanlar dahil) ya özetlenir ya da SummaryError olur; başka istisna olmaz."""
    import random

    rnd = random.Random(7)
    for fixture in ["plain-rich.doc", "plain-small.doc", *ENCRYPTED_DOCS]:
        original = (DATA / fixture).read_bytes()
        for _ in range(120):
            data = bytearray(original)
            for _ in range(rnd.randint(1, 20)):
                data[rnd.randrange(len(data))] = rnd.randrange(256)
            try:
                clear = summarize.unlock(bytes(data), "a.doc", None, WORD_PASSWORD)
                summarize.extract(clear, "a.doc", None)
            except summarize.SummaryError:
                pass


def test_hostile_container_does_not_burn_cpu_or_memory():
    """Parolası bilinen ama OLE yapısı uydurma bir .doc (mini akış zinciri milyarlarca sektör iddia eder). Bir kütüphane
    onu yeniden yazarken yüz milyonlarca adım atıp belleği tüketiyordu; çözme artık hiçbir OLE dosyası yazmaz."""
    start = time.monotonic()
    try:
        clear = summarize.unlock((DATA / "hostile-ministream.doc").read_bytes(), "a.doc", None, WORD_PASSWORD)
        summarize.extract(clear, "a.doc", None)
    except summarize.SummaryError:
        pass
    assert time.monotonic() - start < 2


# --- Plan sınırları: bulut özeti Plus'a özel, ücretsiz planda en çok 3 özet -------------------------------------


def _make_plus(client, session_factory):
    import uuid

    from app.models import SubscriptionPlan, UserSubscription

    user_id = uuid.UUID(client.get("/me").json()["id"])
    with session_factory() as db:
        plan = SubscriptionPlan(name="Plus", price=49.99, storage_limit=20 * 1024**3)
        db.add(plan)
        db.flush()
        db.add(UserSubscription(user_id=user_id, plan_id=plan.id, status="active"))
        db.commit()


def _put_local(client, fid, text="Telefonda üretildi."):
    return client.put(f"/files/{fid}/summary", json={"summary": text, "model": "yerel"})


def test_free_plan_cannot_summarize_in_cloud(client, storage, login_as, llm, real_plans):
    login_as(uid="free1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 402, r.text
    assert r.json()["detail"]["code"] == "plus_required"
    assert "Plus" in r.json()["detail"]["message"]
    assert llm == []  # yapay zeka hiç çağrılmadı
    assert _file(client, fid)["has_summary"] is False


def test_free_plan_can_save_three_local_summaries_then_402(client, storage, login_as, llm, real_plans):
    login_as(uid="free1")
    ids = [_ready_file(client, storage, f"n{i}.txt", f"metin {i}".encode(), "text/plain") for i in range(4)]
    for fid in ids[:3]:
        assert _put_local(client, fid).status_code == 200
    r = _put_local(client, ids[3])
    assert r.status_code == 402, r.text
    assert r.json()["detail"]["code"] == "summary_limit"
    assert "3 dosya" in r.json()["detail"]["message"]
    assert _file(client, ids[3])["has_summary"] is False
    # Sınır doluyken özeti zaten olan dosya (ve aynı içerikli kopyası) yine özetini getirir: yeni özet sayılmaz.
    assert _put_local(client, ids[0], "başka").json()["summary"] == "Telefonda üretildi."
    copy = _ready_file(client, storage, "kopya.txt", b"metin 0", "text/plain")
    assert _put_local(client, copy).status_code == 200


def test_free_plan_limit_is_per_user(client, storage, login_as, llm, real_plans):
    login_as(uid="free1")
    for i in range(3):
        assert _put_local(client, _ready_file(client, storage, f"a{i}.txt", f"a {i}".encode(), "text/plain")).status_code == 200
    login_as(uid="free2")
    assert _put_local(client, _ready_file(client, storage, "b.txt", b"b", "text/plain")).status_code == 200


def test_plus_plan_summarizes_in_cloud_without_limit(client, storage, login_as, llm, real_plans, session_factory):
    login_as(uid="plus1")
    _make_plus(client, session_factory)
    for i in range(4):
        assert _put_local(client, _ready_file(client, storage, f"p{i}.txt", f"p {i}".encode(), "text/plain")).status_code == 200
    fid = _ready_file(client, storage, "bulut.txt", b"bulutta ozetlenecek", "text/plain")
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200, r.text
    assert r.json()["source"] == "cloud"


def test_me_reports_summary_quota(client, storage, login_as, llm, real_plans, session_factory):
    login_as(uid="free1")
    me = client.get("/me").json()
    assert (me["summary_count"], me["summary_limit"], me["cloud_summary"]) == (0, 3, False)
    _put_local(client, _ready_file(client, storage, "a.txt", b"a", "text/plain"))
    assert client.get("/me").json()["summary_count"] == 1
    login_as(uid="plus1")
    _make_plus(client, session_factory)
    me = client.get("/me").json()
    assert (me["summary_limit"], me["cloud_summary"]) == (None, True)
