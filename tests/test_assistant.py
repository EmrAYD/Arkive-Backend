"""Asistanın dosya sorgusu: tür, özet, tarih, ad ve içerik süzgeçleri, sıralama ve sınır."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import assistant, text_index
from app.models import AIResult, File, FileText, Folder, User

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def owner(client, login_as, session_factory):
    """Giriş yapmış kullanıcı ve dosya ekleyen yardımcı."""
    login_as(uid="uid-1", email="ali@example.com")
    client.get("/me")
    with session_factory() as db:
        user_id = db.scalar(select(User.id))

    def add(name, mime=None, size=100, days_ago=0, folder_id=None, favorite=False, status="ready", trashed=False,
            summary=False, text=None):
        with session_factory() as db:
            f = File(
                user_id=user_id, folder_id=folder_id, name=name, size=size, mime_type=mime, status=status,
                storage_key=f"k/{uuid.uuid4()}", favorite=favorite, created_at=NOW - timedelta(days=days_ago),
                deleted_at=NOW if trashed else None, content_hash=uuid.uuid4().hex if summary else None,
            )
            db.add(f)
            db.flush()
            if summary:
                db.add(AIResult(file_id=f.id, status="done", result="özet", content_hash=f.content_hash))
            if text is not None:
                db.add(FileText(file_id=f.id, status="indexed", content=text, words=text_index.words_of(text_index.fold(text))))
            db.commit()
            return f.id

    add.user_id = user_id
    return add


def _names(client, **params):
    r = client.get("/assistant/files", params=params)
    assert r.status_code == 200, r.text
    return [x["file"]["name"] for x in r.json()["files"]]


def test_without_token_is_401(client):
    assert client.get("/assistant/files").status_code == 401


def test_last_uploaded_files_newest_first_with_limit(client, owner):
    for i in range(7):
        owner(f"dosya{i}.txt", "text/plain", days_ago=i)

    r = client.get("/assistant/files", params={"limit": 5}).json()

    assert r["total"] == 7
    assert [x["file"]["name"] for x in r["files"]] == [f"dosya{i}.txt" for i in range(5)]


def test_kind_filters_pdf_and_images(client, owner):
    owner("rapor.pdf", "application/pdf")
    owner("tatil.jpg", "image/jpeg")
    owner("ekran.png", "application/octet-stream")  # MIME genel: uzantıya bakılır
    owner("not.txt", "text/plain")

    assert _names(client, kind="pdf") == ["rapor.pdf"]
    assert sorted(_names(client, kind="image")) == ["ekran.png", "tatil.jpg"]
    assert sorted(_names(client, kind=["image", "pdf"])) == ["ekran.png", "rapor.pdf", "tatil.jpg"]


def test_document_means_every_document_kind(client, owner):
    owner("rapor.pdf", "application/pdf")
    owner("tez.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    owner("butce.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    owner("sunum.pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation")
    owner("kitap.epub", "application/epub+zip")
    owner("tatil.jpg", "image/jpeg")
    owner("video.mp4", "video/mp4")

    assert sorted(_names(client, kind="document")) == ["butce.xlsx", "kitap.epub", "rapor.pdf", "sunum.pptx", "tez.docx"]


def test_summary_filter_both_ways(client, owner):
    owner("ozetli.pdf", "application/pdf", summary=True)
    owner("ozetsiz.pdf", "application/pdf")

    assert _names(client, has_summary="true") == ["ozetli.pdf"]
    assert _names(client, has_summary="false") == ["ozetsiz.pdf"]
    r = client.get("/assistant/files", params={"has_summary": "true"}).json()
    assert r["files"][0]["file"]["has_summary"] is True


def test_copy_of_summarized_content_counts_as_summarized(client, owner, session_factory):
    first = owner("ilk.pdf", "application/pdf", summary=True)
    copy = owner("kopya.pdf", "application/pdf")
    with session_factory() as db:
        db.get(File, copy).content_hash = db.get(File, first).content_hash
        db.commit()

    assert sorted(_names(client, has_summary="true")) == ["ilk.pdf", "kopya.pdf"]


def test_date_range(client, owner):
    owner("bugun.txt", "text/plain", days_ago=0)
    owner("dun.txt", "text/plain", days_ago=1)
    owner("gecen_ay.txt", "text/plain", days_ago=40)

    since = (NOW - timedelta(days=1, hours=1)).isoformat()
    until = (NOW - timedelta(hours=1)).isoformat()
    assert _names(client, since=since) == ["bugun.txt", "dun.txt"]
    assert _names(client, since=since, until=until) == ["dun.txt"]
    # Saat dilimi farklı yazılsa da aynı an
    local = (NOW - timedelta(days=1, hours=1)).astimezone(timezone(timedelta(hours=3))).isoformat()
    assert _names(client, since=local) == ["bugun.txt", "dun.txt"]


def test_sorts(client, owner):
    owner("b.txt", "text/plain", size=300, days_ago=2)
    owner("a.txt", "text/plain", size=100, days_ago=1)
    owner("c.txt", "text/plain", size=200, days_ago=3)

    assert _names(client, sort="newest") == ["a.txt", "b.txt", "c.txt"]
    assert _names(client, sort="oldest") == ["c.txt", "b.txt", "a.txt"]
    assert _names(client, sort="largest") == ["b.txt", "c.txt", "a.txt"]
    assert _names(client, sort="smallest") == ["a.txt", "c.txt", "b.txt"]
    assert _names(client, sort="name") == ["a.txt", "b.txt", "c.txt"]


def test_total_size_counts_all_matches_not_only_shown(client, owner):
    owner("a.pdf", "application/pdf", size=1000)
    owner("b.pdf", "application/pdf", size=2000)
    owner("c.pdf", "application/pdf", size=3000)
    owner("d.jpg", "image/jpeg", size=9999)

    r = client.get("/assistant/files", params={"kind": "pdf", "limit": 1}).json()

    assert (r["total"], r["total_size"], len(r["files"])) == (3, 6000, 1)


def test_text_matches_name_or_content(client, owner):
    owner("Bütçe 2026.xlsx", "application/vnd.ms-excel")
    owner("toplanti.pdf", "application/pdf", text="Toplantıda bütçe planı konuşuldu")
    owner("baska.pdf", "application/pdf", text="Hiç ilgisi yok")

    assert sorted(_names(client, q="butce")) == ["Bütçe 2026.xlsx", "toplanti.pdf"]
    assert _names(client, q="bütçe", kind="pdf") == ["toplanti.pdf"]


def test_favorite_filter(client, owner):
    owner("yildizli.pdf", "application/pdf", favorite=True)
    owner("sade.pdf", "application/pdf")

    assert _names(client, favorite="true") == ["yildizli.pdf"]


def test_hides_trashed_unfinished_and_others_files(client, owner, login_as, session_factory):
    owner("gorunur.pdf", "application/pdf")
    owner("copte.pdf", "application/pdf", trashed=True)
    owner("yarim.pdf", "application/pdf", status="uploading")
    login_as(uid="uid-2", email="veli@example.com")
    client.get("/me")
    with session_factory() as db:
        other = db.scalar(select(User.id).where(User.id != owner.user_id))
        db.add(File(user_id=other, name="baskasinin.pdf", size=1, mime_type="application/pdf", status="ready",
                    storage_key="k/other", created_at=NOW))
        db.commit()

    assert _names(client) == ["baskasinin.pdf"]
    login_as(uid="uid-1", email="ali@example.com")
    assert _names(client) == ["gorunur.pdf"]


def test_path_of_file_in_nested_folder(client, owner, session_factory):
    with session_factory() as db:
        top = Folder(user_id=owner.user_id, name="Okul", location="home")
        db.add(top)
        db.flush()
        sub = Folder(user_id=owner.user_id, name="Tez", parent_id=top.id, location="home")
        db.add(sub)
        db.commit()
        sub_id = sub.id
    owner("tez.pdf", "application/pdf", folder_id=sub_id)
    owner("kok.pdf", "application/pdf", days_ago=1)

    files = client.get("/assistant/files").json()["files"]

    assert [(x["file"]["name"], x["path"]) for x in files] == [("tez.pdf", ["Okul", "Tez"]), ("kok.pdf", [])]


def test_invalid_values_are_422(client, owner):
    assert client.get("/assistant/files", params={"kind": "muzik"}).status_code == 422
    assert client.get("/assistant/files", params={"sort": "random"}).status_code == 422
    assert client.get("/assistant/files", params={"limit": 0}).status_code == 422
    assert client.get("/assistant/files", params={"limit": 101}).status_code == 422


@pytest.mark.parametrize(
    "name,mime,kind",
    [
        ("a.jpg", "image/jpeg", "image"),
        ("a.mp4", "video/mp4", "video"),
        ("a.mp3", "audio/mpeg", "audio"),
        ("a.pdf", "application/pdf", "pdf"),
        ("a.rtf", "text/rtf", "document"),
        ("a.csv", "text/csv", "text"),
        ("a.doc", "application/msword", "word"),
        ("a.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "excel"),
        ("a.ppt", "application/vnd.ms-powerpoint", "presentation"),
        ("a.odt", "application/vnd.oasis.opendocument.text", "document"),
        ("a.zip", "application/zip", "archive"),
        ("a.bin", "application/x-thing", "other"),
        ("foto.HEIC", None, "image"),
        ("sunum.pptx", "application/octet-stream", "presentation"),
        ("adsiz", None, "other"),
    ],
)
def test_file_kind_matches_app_rules(name, mime, kind):
    assert assistant.file_kind(name, mime) == kind
