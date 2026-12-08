"""Arama: dosya ve klasör adlarında, dosyaların içinde."""
import io
import uuid
import zipfile
from pathlib import Path

import pymupdf
from docx import Document
from sqlalchemy import select

from app import text_index
from app.config import settings
from app.models import File, FileText, User

DATA = Path(__file__).parent / "data"


def _upload(client, storage, name, data: bytes, mime="application/octet-stream", folder_id=None):
    body = {"name": name, "size": len(data), "mime_type": mime}
    if folder_id:
        body["folder_id"] = folder_id
    r = client.post("/files/init", json=body)
    assert r.status_code == 201, r.text
    meta = r.json()
    key = meta["upload_url"].removeprefix("https://fake-storage.test/put/")
    storage.objects[key] = len(data)
    storage.contents[key] = data
    done = client.post(f"/files/{meta['file']['id']}/complete")
    assert done.status_code == 200, done.text
    return done.json()


def _search(client, q, mode="all"):
    r = client.get("/search", params={"q": q, "mode": mode})
    assert r.status_code == 200, r.text
    return r.json()


def _names(hits):
    return [(h["file"] or h["folder"])["name"] for h in hits]


def _zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return buf.getvalue()


def _pdf(text: str) -> bytes:
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), text)
    return doc.tobytes()


def _status(session_factory, file_id):
    with session_factory() as db:
        return db.get(FileText, uuid.UUID(file_id)).status


def test_requires_login(client):
    assert client.get("/search", params={"q": "rapor"}).status_code == 401


def test_name_search_ignores_case_and_turkish_letters(client, storage, login_as):
    login_as(uid="u1")
    _upload(client, storage, "Küçük Rapor.pdf", b"%PDF")
    _upload(client, storage, "İSTANBUL notları.jpg", b"x", "image/jpeg")
    _upload(client, storage, "fatura.png", b"x", "image/png")
    folder = client.post("/folders", json={"name": "Şirket Belgeleri"}).json()

    assert _names(_search(client, "kucuk")) == ["Küçük Rapor.pdf"]
    assert _names(_search(client, "RAPOR")) == ["Küçük Rapor.pdf"]
    assert _names(_search(client, "istanbul")) == ["İSTANBUL notları.jpg"]
    hit = _search(client, "sirket")[0]
    assert hit["type"] == "folder" and hit["folder"]["id"] == folder["id"]
    assert hit["name_ranges"] == [[0, 6]]
    assert _search(client, "k") == []


def test_content_search_finds_text_and_shows_snippet(client, storage, login_as):
    login_as(uid="u1")
    text = "Giriş. " + "dolgu " * 40 + "Toplantı salı günü Ankara'da yapılacak. " + "son " * 40
    f = _upload(client, storage, "notlar.txt", text.encode(), "text/plain")

    hits = _search(client, "ankara")
    assert [h["file"]["id"] for h in hits] == [f["id"]]
    snippet = hits[0]["snippet"]
    assert snippet.startswith("…") and snippet.endswith("…")
    a, b = hits[0]["snippet_ranges"][0]
    assert snippet[a:b] == "Ankara"

    assert len(_search(client, "toplanti ankara")) == 1
    assert _search(client, "ankara izmir") == []


def test_office_and_other_formats_are_searchable(client, storage, login_as):
    login_as(uid="u1")
    doc = Document()
    doc.add_paragraph("Bütçe planı 2027")
    doc.add_table(rows=1, cols=1).rows[0].cells[0].text = "Mersin şubesi"
    buf = io.BytesIO()
    doc.save(buf)
    _upload(client, storage, "plan.docx", buf.getvalue())
    _upload(client, storage, "rapor.pdf", _pdf("Quarterly revenue grew strongly"), "application/pdf")
    _upload(client, storage, "sunum.pptx", _zip({
        "ppt/slides/slide1.xml": '<p:sld><a:p><a:r><a:t>Yeni Ürün Lansmanı</a:t></a:r></a:p></p:sld>',
    }))
    _upload(client, storage, "tablo.xlsx", _zip({
        "xl/workbook.xml": '<workbook><sheets><sheet name="Gelirler" sheetId="1"/></sheets></workbook>',
        "xl/sharedStrings.xml": "<sst><si><t>Kira geliri</t></si></sst>",
    }))
    _upload(client, storage, "mektup.odt", _zip({
        "META-INF/manifest.xml": "<manifest/>",
        "content.xml": "<office:text><text:p>Sevgili Ayşe,</text:p><text:p>Görüşmek üzere</text:p></office:text>",
    }))
    _upload(client, storage, "eski.rtf", rb"{\rtf1\ansi\ansicpg1254{\fonttbl{\f0 Arial;}}Merhaba \'fe\'f0 d\u252?nya\par}")
    _upload(client, storage, "sayfa.html", b"<html><head><style>.gizli{}</style></head>"
                                            b"<body><p>Fiyat listesi</p><script>var saklanan=1</script></body></html>")
    _upload(client, storage, "kitap.epub", _zip({
        "META-INF/container.xml": '<container><rootfiles><rootfile full-path="OEBPS/content.opf"/></rootfiles></container>',
        "OEBPS/content.opf": '<package><manifest><item id="c1" href="bolum1.xhtml" media-type="application/xhtml+xml"/>'
                             '</manifest><spine><itemref idref="c1"/></spine></package>',
        "OEBPS/bolum1.xhtml": "<html><body><p>Uzak bir ülkede</p></body></html>",
    }))

    expected = {
        "butce": "plan.docx", "mersin": "plan.docx", "revenue": "rapor.pdf", "lansmani": "sunum.pptx",
        "kira": "tablo.xlsx", "gelirler": "tablo.xlsx", "ayse": "mektup.odt", "merhaba sg": "eski.rtf",
        "dunya": "eski.rtf", "fiyat": "sayfa.html", "ulkede": "kitap.epub",
    }
    for query, name in expected.items():
        assert _names(_search(client, query, "content")) == [name], query
    assert _search(client, "saklanan", "content") == []


def test_encrypted_and_unsupported_files_are_recorded_but_not_searched(client, storage, login_as, session_factory):
    login_as(uid="u1")
    enc = _upload(client, storage, "gizli.docx", (DATA / "encrypted-agile.docx").read_bytes())
    img = _upload(client, storage, "foto.jpg", b"\xff\xd8\xff", "image/jpeg")
    assert _status(session_factory, enc["id"]) == text_index.ENCRYPTED
    assert _status(session_factory, img["id"]) == text_index.UNSUPPORTED


def test_too_large_files_are_not_read(client, storage, login_as, session_factory, monkeypatch):
    login_as(uid="u1")
    monkeypatch.setattr(settings, "search_max_file_bytes", 10)
    f = _upload(client, storage, "uzun.txt", b"bu dosya on bayttan uzun", "text/plain")
    assert _status(session_factory, f["id"]) == text_index.TOO_LARGE


def test_modes_separate_name_and_content_matches(client, storage, login_as):
    login_as(uid="u1")
    _upload(client, storage, "elma.txt", b"armut", "text/plain")
    _upload(client, storage, "armut.txt", b"elma", "text/plain")

    assert _names(_search(client, "elma", "name")) == ["elma.txt"]
    assert _names(_search(client, "elma", "content")) == ["armut.txt"]
    both = _search(client, "elma")
    assert _names(both) == ["elma.txt", "armut.txt"]
    assert both[0]["snippet"] is None and both[1]["snippet"] == "elma"


def test_file_matching_name_and_content_appears_once_with_snippet(client, storage, login_as):
    login_as(uid="u1")
    _upload(client, storage, "sozlesme.txt", b"Bu sozlesme iki taraf arasinda", "text/plain")
    hits = _search(client, "sozlesme")
    assert len(hits) == 1 and hits[0]["name_ranges"] == [[0, 8]] and "sozlesme" in hits[0]["snippet"]


def test_results_show_folder_path(client, storage, login_as):
    login_as(uid="u1")
    top = client.post("/folders", json={"name": "Belgeler"}).json()
    sub = client.post("/folders", json={"name": "2026", "parent_id": top["id"]}).json()
    _upload(client, storage, "vergi.txt", b"beyanname", "text/plain", folder_id=sub["id"])

    hit = _search(client, "beyanname")[0]
    assert hit["path"] == ["Belgeler", "2026"]
    assert _search(client, "2026")[0]["path"] == ["Belgeler"]


def test_trashed_and_foreign_files_are_hidden(client, storage, login_as):
    login_as(uid="u1")
    f = _upload(client, storage, "gizem.txt", b"hazine haritasi", "text/plain")
    login_as(uid="u2")
    assert _search(client, "hazine") == [] and _search(client, "gizem") == []

    login_as(uid="u1")
    assert client.delete(f"/files/{f['id']}").status_code == 204
    assert _search(client, "hazine") == []
    client.post("/trash/restore", json={"file_ids": [f["id"]]})
    assert len(_search(client, "hazine")) == 1


def test_index_is_removed_with_the_file(client, storage, login_as, session_factory):
    login_as(uid="u1")
    f = _upload(client, storage, "silinecek.txt", b"metin", "text/plain")
    client.delete(f"/files/{f['id']}")
    client.post("/trash/delete", json={"file_ids": [f["id"]]})
    with session_factory() as db:
        assert db.get(FileText, uuid.UUID(f["id"])) is None


def test_like_wildcards_are_literal(client, storage, login_as):
    login_as(uid="u1")
    _upload(client, storage, "indirim.txt", b"Her seyde %50 indirim", "text/plain")
    _upload(client, storage, "diger.txt", b"Her seyde 5 indirim", "text/plain")
    assert _names(_search(client, "%50", "content")) == ["indirim.txt"]
    assert _search(client, "a_b", "content") == []


def test_backfill_indexes_existing_files(client, storage, login_as, session_factory):
    login_as(uid="u1")
    client.get("/me")
    with session_factory() as db:
        user = db.scalar(select(User))
        file = File(user_id=user.id, name="eski.txt", size=5, status="ready", storage_key="k/eski", mime_type="text/plain")
        db.add(file)
        db.commit()
        storage.contents["k/eski"] = b"arsiv"
        assert text_index.backfill(db, storage, limit=10) == 1
        assert text_index.backfill(db, storage, limit=10) == 0
    assert _names(_search(client, "arsiv")) == ["eski.txt"]


def test_fold_keeps_length():
    text = "İSTANBUL Iğdır ŞÇÖÜ naïve 한국 …"
    folded = text_index.fold(text)
    assert len(folded) == len(text)
    assert folded.startswith("istanbul igdir scou naive")


def test_old_word_documents(client, storage, login_as, session_factory):
    login_as(uid="u1")
    _upload(client, storage, "eski.doc", (DATA / "plain-small.doc").read_bytes(), "application/msword")
    enc = _upload(client, storage, "kilitli.doc", (DATA / "encrypted-rc4.doc").read_bytes(), "application/msword")
    assert _names(_search(client, "alt madde", "content")) == ["eski.doc"]
    assert _status(session_factory, enc["id"]) == text_index.ENCRYPTED


def test_content_matches_words_that_start_with_the_query(client, storage, login_as):
    login_as(uid="u1")
    _upload(client, storage, "rapor.txt", "Yıllık raporları ve bütçeyi inceledik.".encode(), "text/plain")
    hits = _search(client, "rapor", "content")
    assert _names(hits) == ["rapor.txt"]
    a, b = hits[0]["snippet_ranges"][0]
    assert hits[0]["snippet"][a:b] == "rapor"
    assert _search(client, "apor", "content") == []
    assert _names(_search(client, "yillik butce", "content")) == ["rapor.txt"]
    assert _names(_search(client, "bütçe-yıllık", "content")) == ["rapor.txt"]


def test_highlights_only_word_starts():
    assert text_index.ranges("bukucuk ve küçük", ["kucuk"], word_start=True) == [[11, 16]]
    assert text_index.ranges("bukucuk ve küçük", ["kucuk"]) == [[2, 7], [11, 16]]


def test_word_list_has_each_word_once_and_is_bounded(monkeypatch):
    assert text_index.words_of("bir iki bir üç") == "bir iki üç"
    assert text_index.words_of("a" * 101 + " kisa") == "kisa"
    monkeypatch.setattr(text_index, "WORDS_MAX_BYTES", 10)
    assert text_index.words_of("abcd efgh ijkl") == "abcd efgh"
    assert text_index.tsquery(["rapor", "2026"]) == "'rapor':* & '2026':*"
    assert text_index.terms("Bütçe-2026, rapor!") == ["butce", "2026", "rapor"]


def _xlsx_with_numbers() -> bytes:
    from datetime import datetime

    from openpyxl import Workbook

    wb = Workbook()
    wb.active.title = "Faturalar"
    wb.active.append(["Fatura no", "Tutar", "Tarih"])
    wb.active.append(["FT-48213", 1250.75, datetime(2026, 11, 28)])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _pptx_with_notes() -> bytes:
    from pptx import Presentation

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "Pazarlama planı"
    slide.notes_slide.notes_text_frame.text = "Bütçeyi Ocak ayında onayla"
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def test_excel_and_powerpoint_contents_are_searchable(client, storage, login_as, session_factory):
    import gzip

    login_as(uid="u1")
    _upload(client, storage, "faturalar.xlsx", _xlsx_with_numbers())
    _upload(client, storage, "sayim.xls", (DATA / "tablo.xls").read_bytes(), "application/vnd.ms-excel")
    _upload(client, storage, "plan.pptx", _pptx_with_notes())
    _upload(client, storage, "ders.ppt", gzip.decompress((DATA / "sunu.ppt.gz").read_bytes()))
    locked = _upload(client, storage, "gizli.xls", (DATA / "parolali.xls").read_bytes())

    expected = {
        "48213": "faturalar.xlsx", "1250": "faturalar.xlsx", "faturalar": "faturalar.xlsx",
        "kirmizi kalem": "sayim.xls", "kasim sayimi": "sayim.xls",
        "pazarlama": "plan.pptx", "ocak": "plan.pptx",
        "yiginlar": "ders.ppt", "tahtada": "ders.ppt",
    }
    for query, name in expected.items():
        assert _names(_search(client, query, "content")) == [name], query
    assert _status(session_factory, locked["id"]) == text_index.ENCRYPTED
    assert _search(client, "konusmaci", "content") == []


def test_rows_indexed_before_full_text_search_get_their_word_list(client, storage, login_as, session_factory):
    login_as(uid="u1")
    f = _upload(client, storage, "eski-not.txt", "Kütüphane kartı yenilenecek".encode(), "text/plain")
    with session_factory() as db:
        db.get(FileText, uuid.UUID(f["id"])).words = ""
        db.commit()
    assert _search(client, "kutuphane", "content") == []
    with session_factory() as db:
        assert text_index.backfill(db, None, 20) == 1
        assert text_index.backfill(db, None, 20) == 0
    assert _names(_search(client, "kutuphane", "content")) == ["eski-not.txt"]


def test_text_without_words_counts_as_empty_and_does_not_stall_the_indexer(
    client, storage, login_as, session_factory,
):
    login_as(uid="u1")
    new = _upload(client, storage, "cizgi.txt", "★★★ --- ••• ___".encode(), "text/plain")
    old = _upload(client, storage, "eski.txt", b"eski kayit", "text/plain")
    assert _status(session_factory, new["id"]) == text_index.EMPTY
    with session_factory() as db:
        row = db.get(FileText, uuid.UUID(old["id"]))
        row.content, row.words = "--- !!!", ""
        db.commit()
        user = db.scalar(select(User))
        db.add(File(user_id=user.id, name="bekleyen.txt", size=4, status="ready", storage_key="k/b"))
        db.commit()
        storage.contents["k/b"] = b"yeni"
        assert text_index.backfill(db, storage, 20) == 2
        assert text_index.backfill(db, storage, 20) == 0
    assert _status(session_factory, old["id"]) == text_index.EMPTY
    assert _names(_search(client, "yeni", "content")) == ["bekleyen.txt"]


def test_snippet_is_found_in_the_original_text(client, storage, login_as):
    login_as(uid="u1")
    filler = "Giriş bölümü. " * 20
    body = filler + "ŞEHİRLERARASI yolculuk; İSTANBUL'dan IĞDIR'a café ve naïve notlar. " + filler
    _upload(client, storage, "yol.txt", body.encode(), "text/plain")
    for query, shown in (("sehirlerarasi", "ŞEHİRLERARASI"), ("istanbul", "İSTANBUL"), ("igdir", "IĞDIR"),
                         ("cafe", "café"), ("naive", "naïve")):
        [hit] = _search(client, query, "content")
        a, b = hit["snippet_ranges"][0]
        assert hit["snippet"][a:b] == shown, query
        assert hit["snippet"].startswith("…") and hit["snippet"].endswith("…")


def test_first_position_prefers_a_word_start():
    assert text_index.first_position("Arapor ve RAPORLAR", "rapor") == 10
    assert text_index.first_position("Arapor", "rapor") == 1
    assert text_index.first_position("Arapor", "kalem") == -1


def test_pattern_matches_every_spelling_of_a_letter():
    import re

    variants = text_index._variant_table()
    assert set("iIİıÌÍ") <= set(variants["i"]) and set("sSşŞ") <= set(variants["s"])
    regex = re.compile(text_index.pattern("isik"))
    assert regex.fullmatch("IŞIK") and regex.fullmatch("ışık") and not regex.fullmatch("isim")
