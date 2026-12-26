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

SUMMARY = "Bu belge kısa bir toplantı notudur."


def _make_pdf_with_text(text: str) -> bytes:
    """İçinde gerçek metin olan en küçük PDF; satırlar sayfaya sığsın diye bölünür."""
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
    """Bu dosyadaki testlerde kullanıcı Plus sayılır; plan sınırlarını sınayanlar [real_plans] kullanır."""
    from app.routers import files as files_router

    monkeypatch.setattr(files_router, "current_plan", lambda db, user: ("Plus", 20 * 1024**3))


@pytest.fixture()
def real_plans(monkeypatch):
    """Kullanıcının gerçek planı kullanılır."""
    from app import plans
    from app.routers import files as files_router

    monkeypatch.setattr(files_router, "current_plan", plans.current_plan)


@pytest.fixture()
def llm(monkeypatch):
    """Çağrıları kaydeden sahte LLM."""
    monkeypatch.setattr(settings, "llm_base_url", "http://llm.test/v1")
    monkeypatch.setattr(settings, "llm_model", "test-model")
    monkeypatch.setattr(settings, "summary_file_kinds", "text,pdf,docx,xlsx,pptx")
    calls: list[tuple[str, str]] = []

    def fake_chat(system, user, max_tokens=None):
        calls.append((system, user))
        return SUMMARY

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
    assert (body["summary"], body["truncated"]) == (SUMMARY, False)
    assert set(body) == {"summary", "truncated", "created_at"}
    assert "Toplantı salı günü" in llm[0][1]
    assert "yönergeye" in llm[0][0]
    assert "tek paragrafta" in llm[0][1] and '"Bu belge"' in llm[0][1]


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
    assert llm == []


def _image_pdf(pages: int) -> bytes:
    """Her sayfası tek resim olan, taranmış gibi PDF."""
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
    assert len(llm) == 1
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
    assert len(llm) == 3 + 1
    assert r.json()["truncated"] is True


def test_text_pdf_with_enough_words_stays_text_only(client, storage, login_as, llm):
    login_as(uid="u1")
    words = " ".join(["kelime"] * 60)
    fid = _ready_file(client, storage, "metin.pdf", _make_pdf_with_text(words))
    assert client.post(f"/files/{fid}/summary").status_code == 200
    assert isinstance(llm[0][1], str)


def test_visual_heuristics():
    assert summarize._is_visual(words=900, pages=3, images=9) is True
    assert summarize._is_visual(words=900, pages=40, images=6) is False
    assert summarize._is_visual(words=2200, pages=38, images=33) is False
    assert summarize._is_visual(words=10, pages=38, images=33) is True
    assert summarize._is_visual(words=10, pages=5, images=0) is True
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
    monkeypatch.setattr(settings, "llm_base_url", "http://127.0.0.1:9/v1")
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
    big = ("Bu cümle belgenin bir parçasıdır. " * 40 + "\n") * 40
    fid = _ready_file(client, storage, "uzun.txt", big.encode(), "text/plain")
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200
    parts = summarize._chunks(summarize.extract(big.encode(), "uzun.txt", "text/plain").text)
    assert len(parts) > 1
    assert len(llm) == len(parts) + 1
    assert "BÖLÜM NOTLARI" in llm[-1][1] and "tek paragrafta" in llm[-1][1]


def test_text_beyond_limit_is_truncated_flag(client, storage, login_as, llm, monkeypatch):
    login_as(uid="u1")
    monkeypatch.setattr(settings, "summary_max_chars", 100)
    fid = _ready_file(client, storage, "uzun.txt", ("kelime " * 100).encode(), "text/plain")
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200 and r.json()["truncated"] is True


def _file(client, fid):
    return client.get(f"/files/{fid}").json()


def test_default_kinds_include_text_pdf_word_excel_powerpoint_and_audio():
    from app.summarize import enabled_kinds

    assert settings.summary_file_kinds == "text,pdf,docx,xlsx,pptx"
    assert enabled_kinds() == {"text", "pdf", "docx", "xlsx", "pptx", "audio"}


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
    assert got["summary"] == SUMMARY and got["truncated"] is False


def test_second_summarize_returns_stored_summary_without_calling_llm(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    first = client.post(f"/files/{fid}/summary").json()
    calls_after_first = len(llm)
    second = client.post(f"/files/{fid}/summary")
    assert second.status_code == 200
    assert second.json()["summary"] == first["summary"]
    assert len(llm) == calls_after_first


def test_local_summary_is_saved_and_blocks_cloud_resummary(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    r = client.put(f"/files/{fid}/summary", json={"summary": "  Telefonda üretildi.  "})
    assert r.status_code == 200, r.text
    assert r.json()["summary"] == "Telefonda üretildi."
    assert _file(client, fid)["has_summary"] is True
    again = client.post(f"/files/{fid}/summary").json()
    assert again["summary"] == "Telefonda üretildi." and llm == []
    r2 = client.put(f"/files/{fid}/summary", json={"summary": "Başka"})
    assert r2.json()["summary"] == "Telefonda üretildi."


def test_put_validates_summary(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba", "text/plain")
    assert client.put(f"/files/{fid}/summary", json={"summary": "   "}).status_code == 422
    assert client.put(f"/files/{fid}/summary", json={"summary": "x" * 5_001}).status_code == 422
    assert client.put(f"/files/{fid}/summary", json={}).status_code == 422


def test_reuploaded_identical_file_is_already_summarized(client, storage, login_as, llm):
    login_as(uid="u1")
    first = _ready_file(client, storage, "a.txt", b"ayni icerik", "text/plain")
    assert client.post(f"/files/{first}/summary").status_code == 200
    second = _ready_file(client, storage, "kopya.txt", b"ayni icerik", "text/plain")
    assert _file(client, second)["has_summary"] is True
    assert client.get(f"/files/{second}/summary").json()["summary"] == SUMMARY
    calls = len(llm)
    assert client.post(f"/files/{second}/summary").status_code == 200
    assert len(llm) == calls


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


def test_summary_moves_to_a_copy_and_goes_away_with_the_last_file(client, storage, login_as, llm, session_factory):
    login_as(uid="u1")
    a = _ready_file(client, storage, "a.txt", b"ayni icerik", "text/plain")
    client.post(f"/files/{a}/summary")
    b = _ready_file(client, storage, "b.txt", b"ayni icerik", "text/plain")

    assert len(_ai_rows(session_factory)) == 1
    client.delete(f"/files/{a}")
    client.request("POST", "/trash/delete", json={"file_ids": [a], "folder_ids": []})
    (row,) = _ai_rows(session_factory)
    assert str(row.file_id) == b
    assert _file(client, b)["has_summary"] is True
    assert client.get(f"/files/{b}/summary").json()["summary"] == SUMMARY
    client.delete(f"/files/{b}")
    client.request("POST", "/trash/delete", json={"file_ids": [b], "folder_ids": []})
    assert _ai_rows(session_factory) == []
    again = _ready_file(client, storage, "yeni-ad.txt", b"ayni icerik", "text/plain")
    assert _file(client, again)["has_summary"] is False


def test_summary_stays_while_its_file_is_in_the_trash(client, storage, login_as, llm):
    login_as(uid="u1")
    a = _ready_file(client, storage, "a.txt", b"ayni icerik", "text/plain")
    client.post(f"/files/{a}/summary")
    client.delete(f"/files/{a}")
    copy = _ready_file(client, storage, "a.txt", b"ayni icerik", "text/plain")
    assert _file(client, copy)["has_summary"] is True
    calls = len(llm)
    assert client.post(f"/files/{copy}/summary").json()["summary"] == SUMMARY
    assert len(llm) == calls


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
    assert r["truncated"] is True and r["summary"].startswith(SUMMARY) and "yalnızca ilk bölümü" in r["summary"]
    got = client.get(f"/files/{fid}/summary").json()
    assert got["truncated"] is True and "yalnızca ilk bölümü" in got["summary"]


def _summaries(client):
    return client.get("/summaries").json()


def _home_root_files(client):
    return client.get("/files").json()


def _ai_rows(session_factory):
    from sqlalchemy import select

    from app.models import AIResult

    with session_factory() as db:
        return list(db.scalars(select(AIResult).order_by(AIResult.date)))


def test_summary_is_stored_in_ai_results_and_no_file_is_created(client, storage, login_as, llm, session_factory):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "notlar.txt", b"merhaba dunya", "text/plain")
    used_before = client.get("/me").json()["used_storage"]
    objects_before = set(storage.objects)
    assert client.post(f"/files/{fid}/summary").status_code == 200

    (row,) = _ai_rows(session_factory)
    assert str(row.file_id) == fid and row.status == "done" and row.result == SUMMARY
    assert row.content_hash == summarize.content_hash(b"merhaba dunya")
    assert set(storage.objects) == objects_before
    assert client.get("/me").json()["used_storage"] == used_before
    assert [f["id"] for f in _home_root_files(client)] == [fid]
    assert "in_ai_results" not in _file(client, fid)


def test_ai_results_page_lists_summaries_named_after_their_files(client, storage, login_as, llm, monkeypatch):
    login_as(uid="u1")
    assert _summaries(client) == []
    a = _ready_file(client, storage, "rapor.pdf", _make_pdf_with_text("Rapor metni " + "kelime " * 30))
    b = _ready_file(client, storage, "notlar.txt", b"ders notlari", "text/plain")
    _ready_file(client, storage, "ozetsiz.txt", b"bu ozetlenmedi", "text/plain")
    client.post(f"/files/{a}/summary")
    monkeypatch.setattr(summarize, "_chat", lambda system, user, max_tokens=None: "Bu belge ders notlarıdır.")
    client.post(f"/files/{b}/summary")

    items = _summaries(client)
    assert [(i["file"]["id"], i["file"]["name"], i["summary"]) for i in items] == [
        (b, "notlar.txt", "Bu belge ders notlarıdır."),
        (a, "rapor.pdf", SUMMARY),
    ]
    assert items[0]["truncated"] is False and items[0]["file"]["has_summary"] is True
    assert set(items[0]) == {"id", "summary", "truncated", "created_at", "file"}


def test_summary_of_a_trashed_file_is_hidden_until_restored(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    client.post(f"/files/{fid}/summary")
    client.delete(f"/files/{fid}")
    assert _summaries(client) == []
    client.post("/trash/restore", json={"file_ids": [fid], "folder_ids": []})
    assert [i["file"]["id"] for i in _summaries(client)] == [fid]


def test_summary_is_listed_under_a_copy_when_its_own_file_is_trashed(client, storage, login_as, llm):
    login_as(uid="u1")
    a = _ready_file(client, storage, "a.txt", b"ayni icerik", "text/plain")
    client.post(f"/files/{a}/summary")
    b = _ready_file(client, storage, "kopya.txt", b"ayni icerik", "text/plain")
    assert [i["file"]["id"] for i in _summaries(client)] == [a]
    client.delete(f"/files/{a}")
    assert [i["file"]["name"] for i in _summaries(client)] == ["kopya.txt"]
    assert _file(client, b)["has_summary"] is True


def test_summaries_of_other_users_are_not_listed(client, storage, login_as, llm):
    login_as(uid="u1", email="a@a.com")
    client.post(f"/files/{_ready_file(client, storage, 'a.txt', b'gizli', 'text/plain')}/summary")
    login_as(uid="u2", email="b@b.com")
    assert _summaries(client) == []


def test_deleting_a_summary_lets_the_file_be_summarized_again(client, storage, login_as, llm, session_factory):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    copy = _ready_file(client, storage, "b.txt", b"merhaba dunya", "text/plain")
    assert client.delete(f"/files/{fid}/summary").status_code == 404
    client.post(f"/files/{fid}/summary")
    assert client.delete(f"/files/{copy}/summary").status_code == 204
    assert _ai_rows(session_factory) == [] and _summaries(client) == []
    assert _file(client, fid)["has_summary"] is False
    assert client.get(f"/files/{fid}/summary").status_code == 404
    calls = len(llm)
    assert client.post(f"/files/{fid}/summary").status_code == 200
    assert len(llm) > calls
    login_as(uid="u2")
    assert client.delete(f"/files/{fid}/summary").status_code == 404


def test_failed_cloud_summary_leaves_a_failed_row_that_is_reused(client, storage, login_as, llm, session_factory, monkeypatch):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")

    def boom(system, user, max_tokens=None):
        raise summarize.SummaryError(502, "Yapay zeka yanıt vermedi.")

    monkeypatch.setattr(summarize, "_chat", boom)
    assert client.post(f"/files/{fid}/summary").status_code == 502
    assert client.post(f"/files/{fid}/summary").status_code == 502
    (row,) = _ai_rows(session_factory)
    assert row.status == "failed" and row.result is None
    assert _file(client, fid)["has_summary"] is False and _summaries(client) == []

    monkeypatch.setattr(summarize, "_chat", lambda system, user, max_tokens=None: "Bu belge düzeldi.")
    assert client.post(f"/files/{fid}/summary").status_code == 200
    (row,) = _ai_rows(session_factory)
    assert row.status == "done" and row.result == "Bu belge düzeldi."
    assert client.get(f"/files/{fid}/summary").json()["summary"] == "Bu belge düzeldi."


def test_second_summary_request_does_not_create_another_row(client, storage, login_as, llm, session_factory):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    client.post(f"/files/{fid}/summary")
    client.post(f"/files/{fid}/summary")
    client.put(f"/files/{fid}/summary", json={"summary": "başka"})
    assert len(_ai_rows(session_factory)) == 1 and len(_summaries(client)) == 1


def test_source_summary_of_another_user_does_not_leak(client, storage, login_as, llm):
    login_as(uid="u1")
    a = _ready_file(client, storage, "a.txt", b"gizli icerik", "text/plain")
    client.post(f"/files/{a}/summary")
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


DATA = __import__("pathlib").Path(__file__).parent / "data"
WORD_PASSWORD = "parola123"


def _encrypted_pdf(text: str, user_password: str, owner_password: str = "sahip") -> bytes:
    import pymupdf

    with pymupdf.open(stream=_make_pdf_with_text(text + " " + "word " * 30), filetype="pdf") as doc:
        return doc.tobytes(
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            user_pw=user_password,
            owner_pw=owner_password,
            permissions=pymupdf.PDF_PERM_ACCESSIBILITY | pymupdf.PDF_PERM_PRINT,
        )


def _error_code(response):
    return response.json()["detail"]["code"]


def test_encrypted_pdf_asks_for_a_password_without_leaving_a_failed_row(client, storage, login_as, llm, session_factory):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "gizli.pdf", _encrypted_pdf("Gizli rapor icerigi", "123456"))
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 423 and _error_code(r) == "password_required"
    assert llm == []
    assert _ai_rows(session_factory) == []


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
    assert row.status == "done" and "123456" not in str(row.result) and "123456" not in r.text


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
    monkeypatch.setattr(settings, "llm_temperature", 1.0)
    monkeypatch.setattr(settings, "llm_top_p", 0.95)
    monkeypatch.setattr(settings, "llm_top_k", 64)
    monkeypatch.setattr(settings, "llm_presence_penalty", 0.0)
    assert summarize._chat("sistem", "belge") == "Özet: kısa."
    assert sent["url"] == "http://llm.test/v1/chat/completions"
    assert sent["payload"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert sent["payload"]["stream"] is True
    sampling = {k: sent["payload"][k] for k in ("temperature", "top_p", "top_k", "presence_penalty")}
    assert sampling == {"temperature": 1.0, "top_p": 0.95, "top_k": 64, "presence_penalty": 0.0}


@pytest.fixture
def streaming_llm(monkeypatch):
    """Kelime kelime yanıt akıtan gerçek bir HTTP sunucusu; bağlantının ne zaman koptuğunu kaydeder."""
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
    assert time.monotonic() - started < 3
    assert streaming_llm["broken"].wait(2)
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
    big = ("Bu cümle belgenin bir parçasıdır. " * 40 + "\n") * 40
    with summarize.cancellable(cancel), pytest.raises(summarize.Cancelled):
        summarize.summarize_text(big)
    assert streaming_llm["requests"] <= 2


def test_cancelled_summary_marks_the_attempt_failed(client, storage, login_as, llm, session_factory, monkeypatch):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")

    def cancelled(extracted):
        raise summarize.Cancelled

    monkeypatch.setattr(summarize, "summarize", cancelled)
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 499
    (row,) = _ai_rows(session_factory)
    assert row.status == "failed" and row.result is None
    assert _file(client, fid)["has_summary"] is False


@pytest.fixture
def slow_summary(monkeypatch):
    """Serbest bırakılana kadar süren sahte özetleme."""
    state = {"release": threading.Event(), "started": threading.Event(), "calls": 0}

    def slow(extracted):
        state["calls"] += 1
        state["started"].set()
        while not state["release"].is_set():
            summarize._check_cancelled()
            time.sleep(0.01)
        return "Bu belge uzun sürdü."

    monkeypatch.setattr(summarize, "summarize", slow)
    yield state
    state["release"].set()


def _client_leaves(monkeypatch):
    """İstemci bağlantıyı bıraktı."""
    from starlette.requests import Request

    async def gone(self):
        return True

    monkeypatch.setattr(Request, "is_disconnected", gone)


def _wait_for_status(session_factory, wanted, timeout=5):
    """Özetleme işi bitince kaydın [wanted] durumunda olduğunu doğrular."""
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
        assert client.post(f"/files/{fid}/summary").status_code == 499
    assert slow_summary["started"].wait(2)
    from app import summary_jobs

    assert summary_jobs._jobs
    slow_summary["release"].set()
    row = _wait_for_status(session_factory, "done")
    assert row.result == "Bu belge uzun sürdü."
    out = client.get(f"/files/{fid}/summary").json()
    assert out["summary"] == "Bu belge uzun sürdü." and _file(client, fid)["has_summary"] is True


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
    second.start()
    time.sleep(0.2)
    slow_summary["release"].set()
    second.join(5)
    assert answer["r"].status_code == 200 and answer["r"].json()["summary"] == "Bu belge uzun sürdü."
    assert slow_summary["calls"] == 1
    assert len(_ai_rows(session_factory)) == 1 and len(_summaries(client)) == 1


def test_join_only_never_starts_a_new_summary(client, storage, login_as, llm, session_factory):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    r = client.post(f"/files/{fid}/summary", json={"join_only": True})
    assert r.status_code == 404 and _error_code(r) == "no_running_summary"
    assert llm == [] and _ai_rows(session_factory) == []
    client.post(f"/files/{fid}/summary")
    r = client.post(f"/files/{fid}/summary", json={"join_only": True})
    assert r.status_code == 200 and r.json()["summary"] == SUMMARY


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
    assert r.status_code == 200 and r.json()["summary"] == "Bu belge uzun sürdü." and slow_summary["calls"] == 1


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
    assert row.result is None and _summaries(client) == []
    assert _file(client, fid)["has_summary"] is False
    slow_summary["release"].set()
    assert client.post(f"/files/{fid}/summary").json()["summary"] == "Bu belge uzun sürdü."


def test_cancel_that_arrives_before_the_job_starts_prevents_it(client, storage, login_as, llm, session_factory):
    from app import summary_jobs

    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    started = time.monotonic()
    assert client.post(f"/files/{fid}/summary/cancel").status_code == 204
    me = client.get("/me").json()["id"]
    assert summary_jobs.cancel_requested(uuid.UUID(me), uuid.UUID(fid), since=started)
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200 and llm


def test_cancel_without_a_running_summary_is_harmless(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    assert client.post(f"/files/{fid}/summary/cancel").status_code == 204
    login_as(uid="u2")
    assert client.post(f"/files/{fid}/summary/cancel").status_code == 404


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


def test_model_answer_is_turned_into_one_paragraph():
    p = summarize._paragraph
    assert p("Özet: Bu belge bir rapordur.") == "Bu belge bir rapordur."
    assert p("**Özet:** Bu belge\nbir rapordur.\n\nSonuçları da içerir.") == "Bu belge bir rapordur. Sonuçları da içerir."
    assert p("## Başlık\n- Bu belge bir maddedir.\n- İkinci madde.") == "Başlık Bu belge bir maddedir. İkinci madde."
    assert p("Bu belge bir rapordur. Sonuçları da yarı") == "Bu belge bir rapordur."
    assert p("This document is a report.") == "This document is a report."


def test_answer_without_a_paragraph_is_an_empty_answer(monkeypatch):
    monkeypatch.setattr(summarize, "_chat", lambda system, user, max_tokens=None: "**Özet:**\n- ")
    with pytest.raises(summarize.SummaryError) as error:
        summarize.summarize(summarize.Extracted(text="Kısa bir metin."))
    assert error.value.status_code == 502


def test_long_document_notes_are_merged_into_one_paragraph(monkeypatch):
    prompts = []

    def fake_chat(system, user, max_tokens=None):
        prompts.append((user, max_tokens))
        if "BÖLÜM:" in user:
            return "Bu bölümde döngüler anlatılıyor."
        return "Bu belge döngüleri anlatan bir ders notudur.\n\nÖrnekler de içerir."

    monkeypatch.setattr(summarize, "_chat", fake_chat)
    text = ("Döngü konusu bir ders cümlesidir. " * 40 + "\n") * 40
    out = summarize.summarize(summarize.Extracted(text=text))
    parts = summarize._chunks(text)
    assert len(parts) > 1 and len(prompts) == len(parts) + 1
    assert all(tokens == summarize.PART_MAX_TOKENS for _, tokens in prompts[:-1])
    merge, tokens = prompts[-1]
    assert tokens == summarize.FINAL_MAX_TOKENS and merge.count("Bu bölümde döngüler anlatılıyor.") == len(parts)
    assert out == "Bu belge döngüleri anlatan bir ders notudur. Örnekler de içerir."


def test_many_notes_are_shortened_in_groups_before_the_final_paragraph(monkeypatch):
    monkeypatch.setattr(summarize, "MERGE_CHARS", 100)
    asks = []

    def fake_chat(system, user, max_tokens=None):
        asks.append(user)
        return "Kısa not." if user.startswith(summarize._GROUP_ASK[:30]) else "Bu belge uzundur."

    monkeypatch.setattr(summarize, "_chat", fake_chat)
    out = summarize._merge({f"Bölüm {i}": "x" * 40 for i in range(1, 7)})
    assert out == "Bu belge uzundur."
    assert sum(a.startswith(summarize._GROUP_ASK[:30]) for a in asks) >= 2


def test_english_summary_asks_for_an_english_paragraph(llm):
    with summarize.summary_language("en"):
        summarize.summarize(summarize.Extracted(text="Kısa bir metin."))
    system, user = llm[-1]
    assert "Write the summary in English." in system and '"This document"' in user and "İngilizce" in user


def test_trim_to_sentence_keeps_a_single_unfinished_sentence():
    assert summarize._trim_to_sentence("Tek cümle ama yarım") == "Tek cümle ama yarım"
    assert summarize._trim_to_sentence("Bir. İki. Üçü yarım") == "Bir. İki."


ENCRYPTED_DOCS = ["encrypted-lo-rc4.doc", "encrypted-rc4.doc", "encrypted-capi40.doc", "encrypted-capi128.doc"]


def test_word_family_is_one_kind():
    for name, mime in [
        ("tez.docx", None), ("eski.doc", None), ("SABLON.DOT", None), ("x.bin", "application/msword"),
        ("x.bin", "application/vnd.ms-word"), ("x.bin", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ]:
        assert summarize.kind_of(name, mime) == "docx", (name, mime)
    assert summarize.kind_of("resim.png", "image/png") is None
    assert summarize.kind_of("macro.docm", None) is None


def test_summarizes_legacy_doc_like_docx(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "ders.doc", (DATA / "plain-rich.doc").read_bytes(), "application/msword")
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200, r.text
    sent = llm[-1][1]
    assert "Algoritma Analizi Ders Notları" in sent and "ğüşiöçİĞÜŞÖÇ" in sent
    assert "for (int i = 0; i < 10; i++) {" in sent
    assert "H00 | H01 | H02" in sent
    assert "HYPERLINK" not in sent and "\x13" not in sent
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
    assert WORD_PASSWORD not in str(row.result) and WORD_PASSWORD not in r.text


def test_decrypted_legacy_doc_never_touches_the_disk(monkeypatch):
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
    """Düz bir .doc'un FIB bayraklarına [bits] ekler."""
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
    assert clean('Bkz. \x13 HYPERLINK "http://x" \x14bağlantı\x15 burada') == "Bkz. bağlantı burada"
    assert clean("a\x13 X \x13 Y \x14iç\x15 \x14dış\x15 b") == "adış b"
    assert clean("a\x13 TOC \x15b") == "ab"
    assert clean("a\x07b\x07\x07c\x07d\x07\x07") == "a | b\nc | d\n"
    assert clean("a\x07\x07\x07b\x07\x07") == "a\nb\n"
    assert clean("bir\x0biki\x0cüç\x01\x02\x05\x08x\ty") == "bir\niki\n\nüçx y"


def test_corrupted_word_files_never_crash_extraction():
    """Bozuk .doc ya özetlenir ya da SummaryError olur; başka hata çıkmaz."""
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
    """Uydurma OLE yapılı bir .doc işlemciyi ve belleği tüketmemeli."""
    start = time.monotonic()
    try:
        clear = summarize.unlock((DATA / "hostile-ministream.doc").read_bytes(), "a.doc", None, WORD_PASSWORD)
        summarize.extract(clear, "a.doc", None)
    except summarize.SummaryError:
        pass
    assert time.monotonic() - start < 2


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
    return client.put(f"/files/{fid}/summary", json={"summary": text})


def test_free_plan_cannot_summarize_in_cloud(client, storage, login_as, llm, real_plans):
    login_as(uid="free1")
    fid = _ready_file(client, storage, "a.txt", b"merhaba dunya", "text/plain")
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 402, r.text
    assert r.json()["detail"]["code"] == "plus_required"
    assert "Plus" in r.json()["detail"]["message"]
    assert llm == []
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
    assert r.json()["summary"] == SUMMARY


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


def test_deleting_a_summary_gives_the_free_slot_back(client, storage, login_as, llm, real_plans):
    login_as(uid="free1")
    ids = [_ready_file(client, storage, f"n{i}.txt", f"metin {i}".encode(), "text/plain") for i in range(4)]
    for fid in ids[:3]:
        _put_local(client, fid)
    assert _put_local(client, ids[3]).status_code == 402
    assert client.delete(f"/files/{ids[0]}/summary").status_code == 204
    assert client.get("/me").json()["summary_count"] == 2
    assert _put_local(client, ids[3]).status_code == 200


def _xlsx() -> bytes:
    from datetime import datetime

    from openpyxl import Workbook

    wb = Workbook()
    sales = wb.active
    sales.title = "Satışlar"
    sales.append(["Ürün", "Adet", "Fiyat", "Tarih"])
    sales.append(["Kalem", 3, 12.5, datetime(2026, 11, 28)])
    sales.append(["Defter", 10, 0.1 + 0.2, datetime(2026, 11, 28, 14, 30)])
    sales.append([])
    sales.append([None, None, "Toplam ağırlık", None])
    notes = wb.create_sheet("Notlar")
    notes["A1"] = "Kasım sonu sayımı"
    notes["C1000"] = "Son satır"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _pptx() -> bytes:
    from pptx import Presentation
    from pptx.util import Inches

    prs = Presentation()
    title = prs.slides.add_slide(prs.slide_layouts[0])
    title.shapes.title.text = "Veri Yapıları"
    title.placeholders[1].text = "Dördüncü hafta"
    body = prs.slides.add_slide(prs.slide_layouts[1])
    body.shapes.title.text = "Yığınlar"
    body.placeholders[1].text_frame.text = "LIFO düzeni"
    body.placeholders[1].text_frame.add_paragraph().text = "push ve pop işlemleri"
    table = body.shapes.add_table(2, 2, Inches(1), Inches(4), Inches(4), Inches(1)).table
    table.cell(0, 0).text, table.cell(0, 1).text = "İşlem", "Süre"
    table.cell(1, 0).text, table.cell(1, 1).text = "push", "O(1)"
    group = body.shapes.add_group_shape()
    group.shapes.add_textbox(Inches(5), Inches(5), Inches(2), Inches(1)).text_frame.text = "Grup içi yazı"
    body.notes_slide.notes_text_frame.text = "Örnek kodu tahtada göster"
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def _with_main_type(data: bytes, main_type: str) -> bytes:
    """Sunuyu başka bir PowerPoint türüne (gösteri, şablon) çevirir; yalnızca içerik türü değişir."""
    import zipfile

    source = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as target:
        for info in source.infolist():
            body = source.read(info)
            if info.filename == "[Content_Types].xml":
                body = body.replace(
                    b"application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml",
                    main_type.encode(),
                )
            target.writestr(info, body)
    return out.getvalue()


def _encrypt_office(data: bytes, password: str) -> bytes:
    from msoffcrypto.format.ooxml import OOXMLFile

    out = io.BytesIO()
    OOXMLFile(io.BytesIO(data)).encrypt(password, out)
    return out.getvalue()


def test_office_kinds():
    for name, mime, kind in [
        ("tablo.xlsx", None, "xlsx"), ("MAKRO.XLSM", None, "xlsx"), ("sablon.xltx", None, "xlsx"),
        ("x.bin", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx"),
        ("sunu.pptx", None, "pptx"), ("gosteri.ppsx", None, "pptx"), ("sablon.potx", None, "pptx"),
        ("x.bin", "application/vnd.openxmlformats-officedocument.presentationml.presentation", "pptx"),
        ("eski.xls", None, "xlsx"), ("SABLON.XLT", None, "xlsx"), ("x.bin", "application/vnd.ms-excel", "xlsx"),
        ("eski.ppt", None, "pptx"), ("gosteri.pps", None, "pptx"), ("x.bin", "application/vnd.ms-powerpoint", "pptx"),
        ("liste.csv", "application/vnd.ms-excel", "text"),
    ]:
        assert summarize.kind_of(name, mime) == kind, (name, mime)


def test_summarizes_excel_sheet_by_sheet(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "sayim.xlsx", _xlsx())
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200, r.text
    sent = llm[-1][1]
    assert "# Satışlar\nÜrün | Adet | Fiyat | Tarih\nKalem | 3 | 12.5 | 2026-11-28\n" in sent
    assert "Defter | 10 | 0.3 | 2026-11-28 14:30\n | | Toplam ağırlık\n# Notlar\nKasım sonu sayımı\n | | Son satır" in sent


def test_long_excel_stops_reading_at_the_limit(client, storage, login_as, llm, monkeypatch):
    from openpyxl import Workbook

    login_as(uid="u1")
    monkeypatch.setattr(settings, "summary_max_chars", 500)
    wb = Workbook()
    for i in range(5000):
        wb.active.append([f"satır {i}", i])
    buf = io.BytesIO()
    wb.save(buf)
    fid = _ready_file(client, storage, "uzun.xlsx", buf.getvalue())
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200 and r.json()["truncated"] is True
    assert "satır 10 | 10" in llm[-1][1] and "satır 4999" not in llm[-1][1]


def test_summarizes_powerpoint_slides_tables_groups_and_notes(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "sunu.pptx", _pptx())
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200, r.text
    sent = llm[-1][1]
    assert "# Slayt 1\nVeri Yapıları\nDördüncü hafta\n# Slayt 2\nYığınlar\nLIFO düzeni\npush ve pop işlemleri" in sent
    assert "İşlem | Süre\npush | O(1)" in sent
    assert "Grup içi yazı" in sent
    assert "Konuşmacı notu: Örnek kodu tahtada göster" in sent


def test_english_summary_labels_slides_in_english():
    with summarize.summary_language("en"):
        text = summarize.extract(_pptx(), "sunu.pptx", None).text
    assert text.startswith("# Slide 1\n") and "Speaker notes: Örnek kodu" in text


@pytest.mark.parametrize("name, main_type", [
    ("gosteri.ppsx", "application/vnd.openxmlformats-officedocument.presentationml.slideshow.main+xml"),
    ("sablon.potx", "application/vnd.openxmlformats-officedocument.presentationml.template.main+xml"),
])
def test_slideshows_and_templates_are_read_like_presentations(client, storage, login_as, llm, name, main_type):
    login_as(uid="u1")
    fid = _ready_file(client, storage, name, _with_main_type(_pptx(), main_type))
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200, r.text
    assert "Veri Yapıları" in llm[-1][1]


@pytest.mark.parametrize("name, make, expected", [
    ("gizli.xlsx", _xlsx, "Kasım sonu sayımı"),
    ("gizli.pptx", _pptx, "Veri Yapıları"),
])
def test_encrypted_excel_and_powerpoint_password_flow(
    client, storage, login_as, llm, session_factory, name, make, expected,
):
    login_as(uid="u1")
    fid = _ready_file(client, storage, name, _encrypt_office(make(), WORD_PASSWORD))
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 423 and _error_code(r) == "password_required"
    r = client.post(f"/files/{fid}/summary", json={"password": "yanlis"})
    assert r.status_code == 423 and _error_code(r) == "password_invalid"
    assert llm == [] and _ai_rows(session_factory) == []
    r = client.post(f"/files/{fid}/summary", json={"password": WORD_PASSWORD})
    assert r.status_code == 200, r.text
    assert expected in llm[-1][1]


@pytest.mark.parametrize("name, data, message", [
    ("bozuk.xlsx", b"PK\x03\x04 bozuk", summarize.EXCEL_UNREADABLE),
    ("bozuk.pptx", b"bu bir sunu degil", summarize.POWERPOINT_UNREADABLE),
    ("bozuk-ole.xlsx", bytes.fromhex("D0CF11E0A1B11AE1") + b"\0" * 2000, summarize._ENCRYPTED_UNREADABLE["xlsx"]),
    ("yanlis.pptx", None, summarize.POWERPOINT_UNREADABLE),
])
def test_unreadable_office_files_are_422(client, storage, login_as, llm, name, data, message):
    login_as(uid="u1")
    fid = _ready_file(client, storage, name, data if data is not None else _xlsx())
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 422, r.text
    assert r.json()["detail"] == message
    assert llm == []


def test_summarizes_legacy_xls_like_xlsx(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "tablo.xls", (DATA / "tablo.xls").read_bytes(), "application/vnd.ms-excel")
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200, r.text
    assert (
        "# Satışlar\nÜrün | Adet | Tarih\nKırmızı kalem | 3 | 2026-11-28\nDefter | 0.1 | 0.3\n# Notlar\nKasım sonu sayımı"
        in llm[-1][1]
    )


def test_encrypted_legacy_xls_password_flow(client, storage, login_as, llm, session_factory):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "gizli.xls", (DATA / "parolali.xls").read_bytes())
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 423 and _error_code(r) == "password_required"
    r = client.post(f"/files/{fid}/summary", json={"password": "yanlis"})
    assert r.status_code == 423 and _error_code(r) == "password_invalid"
    assert llm == [] and _ai_rows(session_factory) == []
    r = client.post(f"/files/{fid}/summary", json={"password": WORD_PASSWORD})
    assert r.status_code == 200, r.text
    assert "Kırmızı kalem | 3 | 2026-11-28" in llm[-1][1]


def test_excel_default_password_opens_without_asking(monkeypatch):
    import msoffcrypto
    from msoffcrypto.exceptions import InvalidKeyError

    tried = []

    class Protected:
        def __init__(self, _file):
            self.key = None

        def is_encrypted(self):
            return True

        def load_key(self, password):
            tried.append(password)
            if password != "VelvetSweatshop":
                raise InvalidKeyError("yanlış")

        def decrypt(self, out):
            out.write(b"cozuldu")

    monkeypatch.setattr(msoffcrypto, "OfficeFile", Protected)
    ole = bytes.fromhex("D0CF11E0A1B11AE1") + b"\0" * 100
    assert summarize.unlock(ole, "korumali.xls", None, None) == b"cozuldu"
    with pytest.raises(summarize.SummaryError) as e:
        summarize.unlock(ole, "korumali.ppt", None, None)
    assert e.value.code == "password_required" and tried == ["VelvetSweatshop"]


def test_summarizes_legacy_ppt_with_notes(client, storage, login_as, llm):
    import gzip

    login_as(uid="u1")
    data = gzip.decompress((DATA / "sunu.ppt.gz").read_bytes())
    fid = _ready_file(client, storage, "sunu.ppt", data, "application/vnd.ms-powerpoint")
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200, r.text
    assert (
        "# Slayt 1\nVeri Yapıları\nDördüncü hafta\nKonuşmacı notu: Giriş slaytı\n"
        "# Slayt 2\nYığınlar\nLIFO düzeni\npush ve pop işlemleri\nKonuşmacı notu: Örnek kodu tahtada göster"
    ) in llm[-1][1]


def test_html_saved_as_xls_is_read_as_a_table(client, storage, login_as, llm):
    login_as(uid="u1")
    page = (
        "<html><head><style>td{color:red}</style></head><body><table>"
        "<tr><th>Tarih</th><th>Açıklama</th><th>Tutar</th></tr>"
        "<tr><td>28.11.2026</td><td>Market &amp; fırın</td><td>-125,50</td></tr>"
        "</table></body></html>"
    )
    fid = _ready_file(client, storage, "hesap-ozeti.xls", page.encode("utf-8"), "application/vnd.ms-excel")
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 200, r.text
    assert "Tarih | Açıklama | Tutar\n28.11.2026 | Market & fırın | -125,50" in llm[-1][1]
    assert "color" not in llm[-1][1]


def test_broken_legacy_ppt_is_422(client, storage, login_as, llm):
    login_as(uid="u1")
    fid = _ready_file(client, storage, "bozuk.ppt", (DATA / "tablo.xls").read_bytes())
    r = client.post(f"/files/{fid}/summary")
    assert r.status_code == 422 and r.json()["detail"] == summarize.POWERPOINT_UNREADABLE


def test_office_file_that_unpacks_too_large_is_413(client, storage, login_as, llm, monkeypatch):
    login_as(uid="u1")
    monkeypatch.setattr(summarize, "OFFICE_MAX_UNPACKED_BYTES", 1000)
    fid = _ready_file(client, storage, "buyuk.xlsx", _xlsx())
    assert client.post(f"/files/{fid}/summary").status_code == 413
    assert llm == []


def test_excel_and_powerpoint_can_be_turned_off(client, storage, login_as, llm, monkeypatch):
    login_as(uid="u1")
    monkeypatch.setattr(settings, "summary_file_kinds", "text,pdf,docx")
    xlsx = _ready_file(client, storage, "tablo.xlsx", _xlsx())
    pptx = _ready_file(client, storage, "sunu.pptx", _pptx())
    assert client.post(f"/files/{xlsx}/summary").status_code == 415
    assert client.post(f"/files/{pptx}/summary").status_code == 415
