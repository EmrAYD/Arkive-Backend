"""Görsel arama dizinleyicisi: dosyalardan parça çıkarma, vektör kaydı, durum satırları ve arka plan turu.

Gerçek model yerine sahte bir model kullanılır; testler internet, model ya da pgvector gerektirmez.
"""
import gzip
import io
import struct
import sys
import types
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import ClassVar

import numpy as np
import pytest
from PIL import Image
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app import legacy_images, main, visual_index
from app.config import settings
from app.models import VECTOR_DIMENSIONS, File, FileVector, User
from conftest import FakeStorage

DATA = Path(__file__).parent / "data"


class FakeEmbedder:
    """Her resim için ortalama rengine göre bir vektör döndürür ve gördüğü resimleri kaydeder."""

    def __init__(self):
        self.seen: list[tuple[int, int]] = []

    def images(self, images):
        out = []
        for image in images:
            self.seen.append(image.size)
            r, g, b = (sum(c) / len(c) for c in zip(*image.get_flattened_data()))
            vector = [0.0] * VECTOR_DIMENSIONS
            vector[:3] = [r / 255, g / 255, b / 255]
            out.append(vector)
        return out

    def query(self, text):
        return [1.0] + [0.0] * (VECTOR_DIMENSIONS - 1)


class BrokenEmbedder(FakeEmbedder):
    def images(self, images):
        raise visual_index.EmbedderUnavailable("model yok")


@pytest.fixture()
def db(session_factory):
    session = session_factory()
    yield session
    session.close()


@pytest.fixture()
def user(db):
    u = User(firebase_uid="v1", email="v1@example.com")
    db.add(u)
    db.commit()
    return u


def _png(size=(320, 240), color=(200, 30, 30), mode="RGB") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, color).save(buf, "PNG")
    return buf.getvalue()


def _jpeg(size=(320, 240), color=(30, 30, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG")
    return buf.getvalue()


def _add(db, user, storage, name, data: bytes, mime=None, **kw) -> File:
    key = str(uuid.uuid4())
    storage.contents[key] = data
    storage.objects[key] = len(data)
    f = File(user_id=user.id, name=name, size=len(data), storage_key=key, mime_type=mime, status="ready", **kw)
    db.add(f)
    db.commit()
    return f


def _rows(db, file):
    return db.scalars(
        select(FileVector).where(FileVector.file_id == file.id).order_by(FileVector.kind, FileVector.position)
    ).all()


def _pdf_with_pictures() -> bytes:
    import pymupdf

    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Yalnızca yazı olan sayfa")
    photo = doc.new_page()
    photo.insert_text((72, 60), "Köpek fotoğrafı")
    photo.insert_image(pymupdf.Rect(72, 100, 520, 500), stream=_png((400, 300), (120, 80, 40)))
    icon = doc.new_page()
    icon.insert_text((72, 72), "Küçük simgeli sayfa")
    icon.insert_image(pymupdf.Rect(72, 100, 92, 120), stream=_png((20, 20), (0, 200, 0)))
    data = doc.tobytes()
    doc.close()
    return data


def _docx_with_pictures() -> bytes:
    from docx import Document
    from docx.shared import Cm

    d = Document()
    d.add_paragraph("Bahçede köpek")
    d.add_picture(io.BytesIO(_png((400, 300), (10, 200, 10))), width=Cm(8))
    d.add_picture(io.BytesIO(_jpeg((300, 300), (200, 200, 10))), width=Cm(6))
    d.add_picture(io.BytesIO(_png((16, 16), (0, 0, 0))), width=Cm(0.5))
    d.add_picture(io.BytesIO(_png((400, 300), (10, 200, 10))), width=Cm(4))
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def _pptx_with_picture() -> bytes:
    from pptx import Presentation
    from pptx.util import Inches

    p = Presentation()
    slide = p.slides.add_slide(p.slide_layouts[6])
    slide.shapes.add_picture(io.BytesIO(_png((500, 400), (90, 90, 250))), Inches(1), Inches(1))
    buf = io.BytesIO()
    p.save(buf)
    return buf.getvalue()


def _odt_with_picture() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        zf.writestr("content.xml", "<office:document-content/>")
        zf.writestr("Pictures/10000000.png", _png((300, 300), (250, 0, 250)))
        zf.writestr("Thumbnails/thumbnail.png", _png((256, 256), (0, 0, 0)))
    return buf.getvalue()


def _video(seconds=12, fps=10) -> bytes:
    """Her saniye rengi değişen kısa bir MP4."""
    import av

    buf = io.BytesIO()
    with av.open(buf, mode="w", format="mp4") as out:
        stream = out.add_stream("mpeg4", rate=fps)
        stream.width, stream.height = 160, 120
        stream.pix_fmt = "yuv420p"
        for i in range(seconds * fps):
            shade = (i // fps) * 20
            frame = av.VideoFrame.from_image(Image.new("RGB", (160, 120), (shade, 255 - shade, 128)))
            for packet in stream.encode(frame):
                out.mux(packet)
        for packet in stream.encode():
            out.mux(packet)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("name", "mime", "kind"),
    [
        ("kopek.JPG", None, "image"),
        ("IMG_0001.heic", None, "image"),
        ("tarama.pdf", None, "pdf"),
        ("rapor.docx", None, "document"),
        ("sunu.pptx", None, "document"),
        ("tablo.ods", None, "document"),
        ("kitap.epub", None, "document"),
        ("tatil.MOV", None, "video"),
        ("adsiz", "image/png", "image"),
        ("adsiz", "video/mp4", "video"),
        ("adsiz", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "document"),
        ("adsiz", "application/epub+zip", "document"),
        ("logo.svg", "image/svg+xml", "image"),
        ("not.txt", "text/plain", None),
        ("eski.doc", "application/msword", "document"),
        ("eski.ppt", "application/vnd.ms-powerpoint", "document"),
        ("ESKI.XLS", None, "document"),
        ("adsiz", "application/vnd.ms-excel", "document"),
        ("adsiz", "application/msword", "document"),
        ("ses.mp3", "audio/mpeg", None),
    ],
)
def test_kind_of(name, mime, kind):
    assert visual_index.kind_of(name, mime) == kind


def test_image_file_becomes_one_vector(db, user):
    storage = FakeStorage()
    f = _add(db, user, storage, "kopek.png", _png((2000, 1000), (200, 30, 30)))
    embedder = FakeEmbedder()
    assert visual_index.index_file(db, f, storage, embedder) == visual_index.INDEXED
    rows = _rows(db, f)
    assert [(r.kind, r.position) for r in rows] == [("image", None)]
    assert len(rows[0].embedding) == VECTOR_DIMENSIONS
    assert rows[0].embedding[0] == pytest.approx(200 / 255, abs=0.01)
    assert max(embedder.seen[0]) == settings.visual_image_max_side


def test_transparent_image_gets_white_background(db, user):
    storage = FakeStorage()
    f = _add(db, user, storage, "seffaf.png", _png((100, 100), (0, 0, 0, 0), mode="RGBA"))
    visual_index.index_file(db, f, storage, FakeEmbedder())
    assert _rows(db, f)[0].embedding[:3] == pytest.approx([1.0, 1.0, 1.0])


def test_exif_rotation_is_applied():
    image = Image.new("RGB", (300, 100), (10, 10, 10))
    exif = image.getexif()
    exif[0x0112] = 6
    buf = io.BytesIO()
    image.save(buf, "JPEG", exif=exif.tobytes())
    assert visual_index.open_image(buf.getvalue()).size == (100, 300)


def test_pdf_pages_with_pictures_are_rendered(db, user):
    storage = FakeStorage()
    f = _add(db, user, storage, "belge.pdf", _pdf_with_pictures())
    embedder = FakeEmbedder()
    assert visual_index.index_file(db, f, storage, embedder) == visual_index.INDEXED
    assert [(r.kind, r.position) for r in _rows(db, f)] == [("page", 2)]
    assert max(embedder.seen[0]) == pytest.approx(settings.visual_image_max_side, abs=1)


def test_pdf_page_limit(db, user, monkeypatch):
    import pymupdf

    doc = pymupdf.open()
    for i in range(5):
        doc.new_page().insert_image(pymupdf.Rect(0, 0, 595, 842), stream=_png((60, 80), (i * 40, 0, 0)))
    data = doc.tobytes()
    monkeypatch.setattr(settings, "visual_max_pages", 3)
    storage = FakeStorage()
    f = _add(db, user, storage, "tarama.pdf", data)
    visual_index.index_file(db, f, storage, FakeEmbedder())
    assert [r.position for r in _rows(db, f)] == [1, 2, 3]


def test_text_only_pdf_is_empty(db, user):
    import pymupdf

    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), "Sadece yazı")
    storage = FakeStorage()
    f = _add(db, user, storage, "yazi.pdf", doc.tobytes())
    assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.EMPTY
    rows = _rows(db, f)
    assert [(r.kind, r.position, r.embedding) for r in rows] == [("empty", None, None)]


def test_encrypted_pdf(db, user):
    import pymupdf

    doc = pymupdf.open()
    doc.new_page().insert_image(pymupdf.Rect(0, 0, 400, 400), stream=_png())
    data = doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="123456", owner_pw="123456")
    storage = FakeStorage()
    f = _add(db, user, storage, "gizli.pdf", data)
    assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.ENCRYPTED


def test_word_pictures_skip_small_and_duplicate_images(db, user):
    storage = FakeStorage()
    f = _add(db, user, storage, "rapor.docx", _docx_with_pictures())
    embedder = FakeEmbedder()
    visual_index.index_file(db, f, storage, embedder)
    rows = _rows(db, f)
    assert [(r.kind, r.position) for r in rows] == [("embedded", 1), ("embedded", 2)]
    colors = sorted(round(r.embedding[0], 2) for r in rows)
    assert colors == [pytest.approx(10 / 255, abs=0.01), pytest.approx(200 / 255, abs=0.02)]


def test_powerpoint_and_odf_pictures(db, user):
    storage = FakeStorage()
    pptx = _add(db, user, storage, "sunu.pptx", _pptx_with_picture())
    odt = _add(db, user, storage, "yazi.odt", _odt_with_picture())
    for f in (pptx, odt):
        assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.INDEXED
    assert [(r.kind, r.position) for r in _rows(db, pptx)] == [("embedded", 1)]
    odt_rows = _rows(db, odt)
    assert len(odt_rows) == 1
    assert odt_rows[0].embedding[0] == pytest.approx(250 / 255, abs=0.01)


def test_document_image_limit(db, user, monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for i in range(12):
            zf.writestr(f"word/media/image{i + 1}.png", _png((200, 200), (i * 20, 0, 0)))
    monkeypatch.setattr(settings, "visual_max_images", 10)
    storage = FakeStorage()
    f = _add(db, user, storage, "cok.docx", buf.getvalue())
    visual_index.index_file(db, f, storage, FakeEmbedder())
    rows = _rows(db, f)
    assert [r.position for r in rows] == list(range(1, 11))
    assert rows[1].embedding[0] == pytest.approx(20 / 255, abs=0.01)
    assert rows[9].embedding[0] == pytest.approx(180 / 255, abs=0.01)


def _data(name: str) -> bytes:
    raw = (DATA / name).read_bytes()
    return gzip.decompress(raw) if name.endswith(".gz") else raw


@pytest.mark.parametrize("name", ["encrypted-standard.docx", "encrypted-agile.docx"])
def test_encrypted_office_file(db, user, name):
    storage = FakeStorage()
    f = _add(db, user, storage, name, _data(name))
    assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.ENCRYPTED


@pytest.mark.parametrize("name", ["resimli.doc", "resimli.xls", "resimli.ppt.gz"])
def test_old_office_pictures(db, user, name):
    storage = FakeStorage()
    f = _add(db, user, storage, name.removesuffix(".gz"), _data(name))
    assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.INDEXED
    rows = _rows(db, f)
    assert [(r.kind, r.position) for r in rows] == [("embedded", 1), ("embedded", 2)]
    assert rows[0].embedding[:3] == pytest.approx([220 / 255, 30 / 255, 30 / 255], abs=0.02)
    assert rows[1].embedding[:3] == pytest.approx([30 / 255, 60 / 255, 220 / 255], abs=0.03)


@pytest.mark.parametrize("name", ["encrypted-rc4.doc", "encrypted-capi128.doc", "parolali.xls"])
def test_encrypted_old_office_files(db, user, name):
    storage = FakeStorage()
    f = _add(db, user, storage, name, _data(name))
    assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.ENCRYPTED


def _ppt_streams(data: bytes):
    import olefile

    ole = olefile.OleFileIO(io.BytesIO(data))
    try:
        return ole.openstream("PowerPoint Document").read(), ole.openstream("Current User").read()
    finally:
        ole.close()


def test_encrypted_old_presentation(db, user, monkeypatch):
    from app import legacy_ppt

    data = _data("resimli.ppt.gz")
    assert not legacy_ppt.is_encrypted(*_ppt_streams(data))
    monkeypatch.setattr(legacy_ppt, "is_encrypted", lambda doc, current_user: True)
    storage = FakeStorage()
    f = _add(db, user, storage, "gizli.ppt", data)
    assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.ENCRYPTED


def test_old_office_name_but_other_content(db, user):
    storage = FakeStorage()
    rtf = _add(db, user, storage, "eski.doc", b"{\\rtf1\\ansi Merhaba}")
    renamed = _add(db, user, storage, "aslinda-docx.doc", _docx_with_pictures())
    assert visual_index.index_file(db, rtf, storage, FakeEmbedder()) == visual_index.EMPTY
    assert visual_index.index_file(db, renamed, storage, FakeEmbedder()) == visual_index.INDEXED
    assert len(_rows(db, renamed)) == 2


def test_broken_old_office_file(db, user):
    storage = FakeStorage()
    f = _add(db, user, storage, "bozuk.ppt", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 600)
    assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.FAILED


def _blip(rtype: int, instance: int, image: bytes) -> bytes:
    uids = b"\x11" * (32 if instance & 1 else 16)
    body = uids + b"\xff" + image
    return struct.pack("<HHI", instance << 4, rtype, len(body)) + body


def test_blips_are_found_in_order_and_false_matches_are_skipped():
    png = _png((150, 150), (1, 2, 3))
    jpeg = _jpeg((150, 150), (200, 200, 10))
    noise = b"\x00" * 7 + struct.pack("<HHI", 0x6E0 << 4, 0xF01E, 40) + b"rastgele" * 10
    wrong_instance = struct.pack("<HHI", 0x123 << 4, 0xF01D, len(jpeg) + 17) + b"\0" * 17 + jpeg
    buf = noise + _blip(0xF01D, 0x46B, jpeg) + wrong_instance + _blip(0xF01E, 0x6E0, png)
    assert list(legacy_images.blips(buf)) == [jpeg, png]


def test_dib_blips_become_bmp_files():
    bmp = io.BytesIO()
    Image.new("RGB", (130, 140), (10, 120, 230)).save(bmp, "BMP")
    dib = bmp.getvalue()[14:]
    [image] = legacy_images.blips(_blip(0xF01F, 0x7A8, dib))
    opened = Image.open(io.BytesIO(image))
    assert opened.size == (130, 140)
    assert opened.convert("RGB").getpixel((5, 5)) == (10, 120, 230)


def test_excel_drawing_group_is_joined_across_continue_records():
    png = _png((400, 400), (9, 9, 9)) + b"\0" * 9000
    blip = _blip(0xF01E, 0x6E0, png)
    first, rest = blip[:8000], blip[8000:]

    def record(rtype: int, data: bytes) -> bytes:
        return struct.pack("<HH", rtype, len(data)) + data

    workbook = record(0x0809, b"\0" * 16) + record(0x00EB, first) + record(0x003C, rest) + record(0x000A, b"")
    assert list(legacy_images.blips(legacy_images._drawing_group(workbook))) == [png]
    with pytest.raises(legacy_images.EncryptedLegacy):
        legacy_images._drawing_group(record(0x002F, b"\0" * 6) + workbook)


def test_video_frames_at_intervals(db, user, monkeypatch):
    monkeypatch.setattr(settings, "visual_video_interval_seconds", 5)
    storage = FakeStorage()
    f = _add(db, user, storage, "tatil.mp4", _video(seconds=12))
    assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.INDEXED
    rows = _rows(db, f)
    assert [r.kind for r in rows] == ["frame", "frame"]
    first, second = (r.position for r in rows)
    assert 2 <= first <= 4 and 7 <= second <= 9
    assert rows[0].embedding[0] < rows[1].embedding[0]


def test_all_frames_are_decoded_when_needed(monkeypatch):
    monkeypatch.setattr(settings, "visual_video_interval_seconds", 5)
    parts, wanted = visual_index._video_frames(_video(seconds=12), keyframes_only=False)
    assert wanted == 2
    assert [(p.kind, p.position) for p in parts] == [("frame", 2), ("frame", 7)]


def test_sparse_keyframes_fall_back_to_all_frames(monkeypatch):
    monkeypatch.setattr(settings, "visual_video_interval_seconds", 5)
    real = visual_index._video_frames
    calls = []

    def sparse(data, keyframes_only):
        calls.append(keyframes_only)
        return ([], 2) if keyframes_only else real(data, keyframes_only)

    monkeypatch.setattr(visual_index, "_video_frames", sparse)
    parts = list(visual_index.extract_parts(_video(seconds=12), "video"))
    assert calls == [True, False]
    assert [p.position for p in parts] == [2, 7]


def test_frame_times():
    assert visual_index.frame_times(3) == [1.5]
    assert visual_index.frame_times(12) == [2.5, 7.5]
    long = visual_index.frame_times(3600)
    assert len(long) == settings.visual_video_max_frames
    assert long[1] - long[0] == pytest.approx(3600 / settings.visual_video_max_frames)
    assert len(visual_index.frame_times(None)) == settings.visual_video_max_frames


def test_broken_and_unsupported_files(db, user):
    storage = FakeStorage()
    bad = _add(db, user, storage, "bozuk.jpg", b"jpeg degil")
    txt = _add(db, user, storage, "not.txt", b"merhaba")
    storage.contents.pop(txt.storage_key)
    assert visual_index.index_file(db, bad, storage, FakeEmbedder()) == visual_index.FAILED
    assert visual_index.index_file(db, txt, storage, FakeEmbedder()) == visual_index.UNSUPPORTED
    assert [(r.kind, r.embedding) for r in _rows(db, bad)] == [("failed", None)]
    assert [(r.kind, r.embedding) for r in _rows(db, txt)] == [("unsupported", None)]


def test_too_large_files_are_not_read(db, user, monkeypatch):
    storage = FakeStorage()
    f = _add(db, user, storage, "dev.mp4", b"x" * 100)
    storage.contents.pop(f.storage_key)
    monkeypatch.setattr(settings, "visual_max_file_bytes", 50)
    assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.TOO_LARGE


def test_storage_unavailable_is_retried_later(db, user):
    storage = FakeStorage()
    f = _add(db, user, storage, "kopek.png", _png())
    assert visual_index.index_file(db, f, None, FakeEmbedder()) is None
    assert _rows(db, f) == []


def test_reindexing_replaces_rows(db, user):
    storage = FakeStorage()
    f = _add(db, user, storage, "kopek.png", _png())
    visual_index.index_file(db, f, storage, FakeEmbedder())
    visual_index.index_file(db, f, storage, FakeEmbedder())
    assert len(_rows(db, f)) == 1


def test_backfill_processes_ready_files_once(db, user):
    storage = FakeStorage()
    now = datetime.now(timezone.utc)
    old = _add(db, user, storage, "eski.png", _png(), created_at=now - timedelta(days=2))
    new = _add(db, user, storage, "yeni.png", _png(), created_at=now)
    _add(db, user, storage, "cop.png", _png(), deleted_at=now)
    uploading = _add(db, user, storage, "yukleniyor.png", _png())
    uploading.status = "uploading"
    db.commit()
    assert visual_index.backfill(db, storage, FakeEmbedder(), limit=1) == 1
    assert _rows(db, new) and not _rows(db, old)
    assert visual_index.backfill(db, storage, FakeEmbedder(), limit=10) == 1
    assert visual_index.backfill(db, storage, FakeEmbedder(), limit=10) == 0
    assert visual_index.backfill(db, storage, None, limit=10) == 0
    assert visual_index.backfill(db, None, FakeEmbedder(), limit=10) == 0


def test_backfill_stops_when_model_is_missing(db, user):
    storage = FakeStorage()
    f = _add(db, user, storage, "kopek.png", _png())
    assert visual_index.backfill(db, storage, BrokenEmbedder(), limit=10) == 0
    assert _rows(db, f) == []


def test_vectors_are_deleted_with_the_file(db, user):
    storage = FakeStorage()
    f = _add(db, user, storage, "kopek.png", _png())
    visual_index.index_file(db, f, storage, FakeEmbedder())
    db.delete(f)
    db.commit()
    assert db.scalars(select(FileVector)).all() == []


def test_kind_is_checked(db, user):
    storage = FakeStorage()
    f = _add(db, user, storage, "kopek.png", _png())
    db.add(FileVector(file_id=f.id, kind="baska", position=None, embedding=None))
    with pytest.raises(IntegrityError):
        db.commit()


def test_run_visual_backfill_does_nothing_when_disabled(monkeypatch):
    monkeypatch.setattr(settings, "visual_index_enabled", False)
    assert visual_index.get_embedder() is None
    assert main.run_visual_backfill() == 0


class _FakeSentenceTransformer:
    instances: ClassVar[list["_FakeSentenceTransformer"]] = []
    prompts: ClassVar[dict[str, str]] = {}

    def __init__(self, name, device=None, config_kwargs=None, model_kwargs=None):
        self.name, self.device, self.config_kwargs = name, device, config_kwargs
        self.model_kwargs = model_kwargs
        self.calls = []
        _FakeSentenceTransformer.instances.append(self)

    def encode(self, inputs, **kwargs):
        self.calls.append((inputs, kwargs))
        if isinstance(inputs, list):
            return np.ones((len(inputs), VECTOR_DIMENSIONS), dtype=np.float32)
        return np.ones(VECTOR_DIMENSIONS, dtype=np.float32)


@pytest.fixture()
def fake_sentence_transformers(monkeypatch):
    _FakeSentenceTransformer.instances = []
    module = types.ModuleType("sentence_transformers")
    module.SentenceTransformer = _FakeSentenceTransformer
    monkeypatch.setitem(sys.modules, "sentence_transformers", module)
    # İşlemcide model float32 yüklenir (visual_index.model_kwargs); test için torch'un kendisi gerekmez.
    torch = types.ModuleType("torch")
    torch.float32 = "float32"
    monkeypatch.setitem(sys.modules, "torch", torch)
    return _FakeSentenceTransformer


def test_gemma_embedder_loads_once_without_audio(fake_sentence_transformers, monkeypatch):
    monkeypatch.setattr(fake_sentence_transformers, "prompts", {"SearchQuery": "task: search result | query: "})
    embedder = visual_index.GemmaEmbedder("google/embeddinggemma-2", "cpu", batch_size=4)
    image = Image.new("RGB", (10, 10))
    vectors = embedder.images([image, image])
    assert len(vectors) == 2 and len(vectors[0]) == VECTOR_DIMENSIONS
    assert embedder.query("köpek") == [1.0] * VECTOR_DIMENSIONS
    [model] = fake_sentence_transformers.instances
    assert (model.name, model.device, model.config_kwargs) == ("google/embeddinggemma-2", "cpu", {"audio_config": None})
    assert model.model_kwargs == {"dtype": "float32"}
    (inputs, kwargs), (text, query_kwargs) = model.calls
    assert inputs == [{"image": image}, {"image": image}]
    assert kwargs["normalize_embeddings"] is True and kwargs["batch_size"] == 4
    assert text == "köpek" and query_kwargs["prompt_name"] == "SearchQuery"


def test_gemma_embedder_query_prompt_fallback(fake_sentence_transformers, monkeypatch):
    monkeypatch.setattr(fake_sentence_transformers, "prompts", {"Retrieval-query": "task: search result | query: "})
    embedder = visual_index.GemmaEmbedder("m", "cpu", 8)
    embedder.query("kedi")
    assert fake_sentence_transformers.instances[0].calls[0][1]["prompt_name"] == "Retrieval-query"


def test_gemma_embedder_reports_missing_package(monkeypatch):
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)
    embedder = visual_index.GemmaEmbedder("m", "cpu", 8)
    with pytest.raises(visual_index.EmbedderUnavailable):
        embedder.query("kedi")


def test_gemma_embedder_rejects_wrong_dimension(fake_sentence_transformers, monkeypatch):
    monkeypatch.setattr(
        fake_sentence_transformers, "encode", lambda self, inputs, **kw: np.ones(10, dtype=np.float32)
    )
    with pytest.raises(ValueError):
        visual_index.GemmaEmbedder("m", "cpu", 8).query("kedi")


def test_get_embedder_is_shared(monkeypatch):
    monkeypatch.setattr(settings, "visual_index_enabled", True)
    monkeypatch.setattr(visual_index, "_embedder", None)
    first = visual_index.get_embedder()
    assert isinstance(first, visual_index.GemmaEmbedder)
    assert visual_index.get_embedder() is first
