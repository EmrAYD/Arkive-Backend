"""Görsel aramanın okuduğu resim türleri: Pillow'un diğer biçimleri, JPEG XL, SVG / SVGZ, ham fotoğraf (RAW), EMF / WMF
(tek başına, yeni ve eski Office belgelerinin içinde), hareketli resimler ve çok sayfalı TIFF.

EMF / WMF'yi Pillow yalnızca Windows'ta çizebilir. Bu testlerin çoğu Pillow'a sahte bir çizici takar; gerçek çizim
yalnızca Windows'ta denenir.
"""
import gzip
import io
import struct
import sys
import types
import zipfile
import zlib

import numpy as np
import pytest
from PIL import Image, WmfImagePlugin

from app import legacy_images, visual_index
from app.config import settings
from app.models import User
from conftest import FakeStorage
from test_visual_index import FakeEmbedder, _add, _data, _jpeg, _png, _rows

RED, GREEN, BLUE = (220, 30, 30), (30, 200, 60), (30, 60, 220)
WINDOWS = sys.platform == "win32"


@pytest.fixture()
def db(session_factory):
    session = session_factory()
    yield session
    session.close()


@pytest.fixture()
def user(db):
    u = User(firebase_uid="v2", email="v2@example.com")
    db.add(u)
    db.commit()
    return u


def _color(row) -> tuple[float, float, float]:
    return tuple(round(v * 255) for v in row.embedding[:3])


def _encoded(image, fmt: str, **kw) -> bytes:
    buf = io.BytesIO()
    image.save(buf, fmt, **kw)
    return buf.getvalue()


# --- Türler -----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "mime", "kind"),
    [
        ("logo.svg", "image/svg+xml", "image"),
        ("harita.SVGZ", None, "image"),
        ("adsiz", "image/svg+xml", "image"),
        ("foto.jxl", None, "image"),
        ("foto.jfif", None, "image"),
        ("simge.ico", None, "image"),
        ("doku.tga", None, "image"),
        ("tarama.jp2", None, "image"),
        ("katman.psd", None, "image"),
        ("cizim.emf", None, "image"),
        ("cizim.WMF", None, "image"),
        ("hareketli.apng", None, "image"),
        ("IMG_0001.CR2", None, "raw"),
        ("DSC_0001.nef", "image/x-nikon-nef", "raw"),
        ("foto.dng", None, "raw"),
        ("adsiz", "image/x-adobe-dng", "raw"),
        ("adsiz", "image/x-sony-arw", "raw"),
        ("adsiz", "image/x-icon", "image"),
    ],
)
def test_kind_of_new_types(name, mime, kind):
    assert visual_index.kind_of(name, mime) == kind


def _pillow_formats():
    """Pillow'un bu kurulumda yazabildiği, görsel aramaya eklenen biçimler."""
    candidates = [
        ("simge.ico", "ICO", {"sizes": [(128, 128)]}),
        ("tarama.jp2", "JPEG2000", {}),
        ("doku.tga", "TGA", {}),
        ("resim.ppm", "PPM", {}),
        ("resim.pcx", "PCX", {}),
        ("resim.sgi", "SGI", {}),
        ("resim.dds", "DDS", {}),
        ("resim.qoi", "QOI", {}),
        ("foto.jfif", "JPEG", {}),
    ]
    out = []
    for name, fmt, kw in candidates:
        try:
            _encoded(Image.new("RGB", (128, 128)), fmt, **kw)
        except (KeyError, OSError, ValueError):
            continue
        out.append(pytest.param(name, fmt, kw, id=fmt))
    return out


@pytest.mark.parametrize(("name", "fmt", "kw"), _pillow_formats())
def test_other_pillow_formats(db, user, name, fmt, kw):
    storage = FakeStorage()
    f = _add(db, user, storage, name, _encoded(Image.new("RGB", (128, 128), RED), fmt, **kw))
    assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.INDEXED
    [row] = _rows(db, f)
    assert row.kind == "image"
    assert _color(row) == pytest.approx(RED, abs=8)


def test_jpeg_xl(db, user):
    pytest.importorskip("pillow_jxl")
    storage = FakeStorage()
    f = _add(db, user, storage, "foto.jxl", _encoded(Image.new("RGB", (200, 150), GREEN), "JXL", lossless=True))
    assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.INDEXED
    assert _color(_rows(db, f)[0]) == pytest.approx(GREEN, abs=2)


# --- SVG --------------------------------------------------------------------------------------------------------------

_SVG = (
    '<?xml version="1.0" encoding="UTF-8"?>\n<!-- çizim -->\n'
    '<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd">\n'
    '<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 30 20">'
    '<rect width="30" height="20" fill="#dc1e1e"/></svg>'
)


def _svg(w="300", h="200") -> bytes:
    return _SVG.format(w=w, h=h).encode()


def test_svg_is_drawn_at_full_size(db, user):
    pytest.importorskip("resvg_py")
    storage = FakeStorage()
    embedder = FakeEmbedder()
    f = _add(db, user, storage, "logo.svg", _svg())
    assert visual_index.index_file(db, f, storage, embedder) == visual_index.INDEXED
    assert embedder.seen == [(settings.visual_image_max_side, settings.visual_image_max_side * 2 // 3 + 1)]
    assert _color(_rows(db, f)[0]) == pytest.approx(RED, abs=2)


def test_svgz_tall_svg_and_svg_without_name(db, user):
    pytest.importorskip("resvg_py")
    storage = FakeStorage()
    embedder = FakeEmbedder()
    svgz = _add(db, user, storage, "harita.svgz", gzip.compress(_svg()))
    tall = _add(db, user, storage, "uzun.svg", _svg("100", "400").replace(b"0 0 30 20", b"0 0 10 40"))
    unnamed = _add(db, user, storage, "adsiz", _svg(), mime="image/svg+xml")
    for f in (svgz, tall, unnamed):
        assert visual_index.index_file(db, f, storage, embedder) == visual_index.INDEXED
    side = settings.visual_image_max_side
    assert embedder.seen[0] == embedder.seen[2] == (side, side * 2 // 3 + 1)
    assert embedder.seen[1] == (side // 4, side)


def test_svg_without_size_is_measured():
    pytest.importorskip("resvg_py")
    data = (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="100%" height="100%">'
        b'<rect width="50" height="100" fill="red"/></svg>'
    )
    assert visual_index.open_image(data).size == (settings.visual_image_max_side // 2, settings.visual_image_max_side)


def test_svg_does_not_read_linked_files(tmp_path):
    pytest.importorskip("resvg_py")
    picture = tmp_path / "gizli.png"
    picture.write_bytes(_png((100, 100), RED))
    inline = "data:image/png;base64," + __import__("base64").b64encode(_png((100, 100), RED)).decode()

    def svg(href: str) -> bytes:
        return (
            '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="100" '
            f'height="100"><image xlink:href="{href}" width="100" height="100"/></svg>'
        ).encode()

    linked = visual_index.open_image(svg(str(picture)))
    embedded = visual_index.open_image(svg(inline))
    assert linked.getpixel((50, 50)) == (255, 255, 255)
    assert embedded.getpixel((50, 50)) == pytest.approx(RED, abs=2)


@pytest.mark.parametrize(
    ("attributes", "size"),
    [
        ('width="300" height="200"', (300, 200)),
        ('width="2in" height="1in"', (192, 96)),
        ('width="10mm" height="5pt"', (pytest.approx(37.8, abs=0.1), pytest.approx(6.67, abs=0.01))),
        ('width="100%" height="100%" viewBox="0 0 40 30"', (40, 30)),
        ("viewBox='0,0,16,16'", (16, 16)),
        ('width="100%"', None),
    ],
)
def test_svg_size(attributes, size):
    assert visual_index._svg_size(f'<svg xmlns="http://www.w3.org/2000/svg" {attributes}></svg>') == size


@pytest.mark.parametrize(
    "data",
    [
        b"<html><body><svg></svg></body></html>",
        b"<?xml version='1.0'?><rss></rss>",
        b"\x89PNG\r\n\x1a\n",
        gzip.compress(b"<rss/>"),
    ],
)
def test_other_content_is_not_svg(data):
    assert visual_index._svg_text(data) is None


def test_utf16_svg_is_read():
    text = '<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>'
    assert visual_index._svg_text(text.encode("utf-16")) == text


def test_broken_svg_fails(db, user):
    pytest.importorskip("resvg_py")
    storage = FakeStorage()
    f = _add(db, user, storage, "bozuk.svg", b'<svg xmlns="http://www.w3.org/2000/svg" width="10"')
    assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.FAILED


def test_svg_in_documents(db, user):
    """ODF / EPUB'daki SVG'ler okunur (küçükler atlanır); Office SVG'nin PNG kopyasını da sakladığı için Office
    belgelerindeki SVG'ler atlanır."""
    pytest.importorskip("resvg_py")
    odt = io.BytesIO()
    with zipfile.ZipFile(odt, "w") as zf:
        zf.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        zf.writestr("Pictures/buyuk.svg", _svg())
        zf.writestr("Pictures/simge.svg", _svg("16", "16"))
    docx = io.BytesIO()
    with zipfile.ZipFile(docx, "w") as zf:
        zf.writestr("word/media/image1.png", _png((300, 200), BLUE))
        zf.writestr("word/media/image2.svg", _svg())
    storage = FakeStorage()
    odt_file = _add(db, user, storage, "yazi.odt", odt.getvalue())
    docx_file = _add(db, user, storage, "rapor.docx", docx.getvalue())
    for f in (odt_file, docx_file):
        assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.INDEXED
    [odt_row] = _rows(db, odt_file)
    [docx_row] = _rows(db, docx_file)
    assert _color(odt_row) == pytest.approx(RED, abs=2)
    assert _color(docx_row) == pytest.approx(BLUE, abs=2)


# --- Ham fotoğraf (RAW) -----------------------------------------------------------------------------------------------


def _dng(width=96, height=64, color=(200, 40, 40)) -> bytes:
    """Küçük, sıkıştırılmamış, LinearRaw (Photometric 34892) bir DNG: önizlemesi yok, rawpy işleyerek açar."""
    pixels = bytes(color) * (width * height)
    entries = []

    def add(tag, kind, values):
        if kind == 2:
            data, count = values, len(values)
        else:
            flat = [v for item in values for v in (item if isinstance(item, tuple) else (item,))]
            code = {1: "B", 3: "H", 4: "I", 5: "I", 10: "i"}[kind]
            data, count = struct.pack("<" + code * len(flat), *flat), len(values)
        entries.append((tag, kind, count, data))

    one = (1, 1)
    zero = (0, 1)
    add(254, 4, [0])
    add(256, 4, [width])
    add(257, 4, [height])
    add(258, 3, [8, 8, 8])
    add(259, 3, [1])
    add(262, 3, [34892])
    add(273, 4, [0])
    add(274, 3, [1])
    add(277, 3, [3])
    add(278, 4, [height])
    add(279, 4, [len(pixels)])
    add(284, 3, [1])
    add(50706, 1, [1, 4, 0, 0])
    add(50708, 2, b"Arkive Test\0")
    add(50721, 10, [one, zero, zero, zero, one, zero, zero, zero, one])
    add(50728, 5, [one, one, one])
    add(50778, 3, [21])
    entries.sort()
    extra_at = 8 + 2 + 12 * len(entries) + 4
    extra = b""
    fields = []
    for tag, kind, count, data in entries:
        if len(data) <= 4:
            fields.append((tag, kind, count, data.ljust(4, b"\0")))
        else:
            fields.append((tag, kind, count, struct.pack("<I", extra_at + len(extra))))
            extra += data + b"\0" * (len(data) % 2)
    strip_at = extra_at + len(extra)
    ifd = struct.pack("<H", len(fields))
    for tag, kind, count, value in fields:
        ifd += struct.pack("<HHI", tag, kind, count) + (struct.pack("<I", strip_at) if tag == 273 else value)
    return b"II*\0" + struct.pack("<I", 8) + ifd + b"\0\0\0\0" + extra + pixels


def test_raw_photo_is_developed(db, user):
    pytest.importorskip("rawpy")
    storage = FakeStorage()
    embedder = FakeEmbedder()
    named = _add(db, user, storage, "foto.DNG", _dng())
    by_mime = _add(db, user, storage, "adsiz", _dng(), mime="image/x-adobe-dng")
    for f in (named, by_mime):
        assert visual_index.index_file(db, f, storage, embedder) == visual_index.INDEXED
        [row] = _rows(db, f)
        assert row.kind == "image"
        r, g, b = _color(row)
        assert r > b > g
    assert embedder.seen == [(96, 64), (96, 64)]


def test_raw_reader_is_tried_when_pillow_cannot_open():
    pytest.importorskip("rawpy")
    assert visual_index.open_image(_dng()).size == (96, 64)


def test_raw_name_with_other_content_falls_back_to_pillow(db, user):
    storage = FakeStorage()
    f = _add(db, user, storage, "aslinda-jpeg.nef", _jpeg((300, 200), BLUE))
    assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.INDEXED
    assert _color(_rows(db, f)[0]) == pytest.approx(BLUE, abs=3)


class _FakeRaw:
    def __init__(self, thumb, flip):
        self.thumb = thumb
        self.sizes = types.SimpleNamespace(flip=flip)
        self.developed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_thumb(self):
        if self.thumb is None:
            raise self.rawpy.LibRawNoThumbnailError()
        return self.thumb

    def postprocess(self, **kw):
        self.developed = True
        return np.full((400, 600, 3), GREEN, dtype=np.uint8)


@pytest.fixture()
def fake_raw(monkeypatch):
    rawpy = pytest.importorskip("rawpy")
    made: list[_FakeRaw] = []

    def install(thumb, flip=0):
        raw = _FakeRaw(thumb, flip)
        raw.rawpy = rawpy
        made.append(raw)
        monkeypatch.setattr(rawpy, "imread", lambda source: raw)
        return raw

    return rawpy, install


@pytest.mark.parametrize(("flip", "size"), [(0, (800, 600)), (3, (800, 600)), (5, (600, 800)), (6, (600, 800))])
def test_raw_preview_is_used_and_turned(fake_raw, flip, size):
    rawpy, install = fake_raw
    preview = Image.new("RGB", (800, 600), BLUE)
    preview.paste(RED, (0, 0, 400, 300))
    raw = install(rawpy.Thumbnail(rawpy.ThumbFormat.JPEG, _encoded(preview, "JPEG")), flip)
    image = visual_index.open_image(b"ham", raw_first=True)
    assert not raw.developed
    assert image.size == size
    corners = {0: (10, 10), 3: (790, 590), 5: (10, 790), 6: (590, 10)}
    assert image.getpixel(corners[flip]) == pytest.approx(RED, abs=10)


def test_raw_preview_with_its_own_rotation(fake_raw):
    rawpy, install = fake_raw
    preview = Image.new("RGB", (800, 600), BLUE)
    exif = preview.getexif()
    exif[0x0112] = 6
    install(rawpy.Thumbnail(rawpy.ThumbFormat.JPEG, _encoded(preview, "JPEG", exif=exif.tobytes())), flip=6)
    assert visual_index.open_image(b"ham", raw_first=True).size == (600, 800)


def test_small_or_missing_raw_preview_is_developed(fake_raw):
    rawpy, install = fake_raw
    small = install(rawpy.Thumbnail(rawpy.ThumbFormat.JPEG, _jpeg((160, 120), BLUE)))
    assert visual_index.open_image(b"ham", raw_first=True).getpixel((5, 5)) == GREEN
    assert small.developed
    missing = install(None)
    assert visual_index.open_image(b"ham", raw_first=True).size == (600, 400)
    assert missing.developed
    bitmap = install(rawpy.Thumbnail(rawpy.ThumbFormat.BITMAP, np.full((600, 900, 3), RED, dtype=np.uint8)), 6)
    image = visual_index.open_image(b"ham", raw_first=True)
    assert image.size == (600, 900) and image.getpixel((5, 5)) == RED
    assert not bitmap.developed


# --- EMF / WMF --------------------------------------------------------------------------------------------------------


class _FakeMetafileHandler:
    """Windows'taki çizicinin yerine: istenen boyutta yeşil bir resim."""

    def __init__(self):
        self.sizes = []

    def open(self, im):
        pass

    def load(self, im):
        self.sizes.append(im.size)
        return Image.new("RGB", im.size, GREEN)


@pytest.fixture()
def metafile_handler(monkeypatch):
    handler = _FakeMetafileHandler()
    monkeypatch.setattr(WmfImagePlugin.WmfStubImageFile, "_handler", handler)
    return handler


@pytest.mark.parametrize(("name", "size"), [("cizim.emf", (280, 180)), ("cizim.wmf", (166, 166))])
def test_metafile_is_drawn_at_full_size(db, user, metafile_handler, name, size):
    assert Image.open(io.BytesIO(_data(name))).size == size
    storage = FakeStorage()
    f = _add(db, user, storage, name, _data(name))
    assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.INDEXED
    [drawn] = metafile_handler.sizes
    assert max(drawn) == pytest.approx(settings.visual_image_max_side, abs=1)
    assert drawn[0] / drawn[1] == pytest.approx(size[0] / size[1], rel=0.01)
    assert _color(_rows(db, f)[0]) == GREEN


@pytest.mark.skipif(WINDOWS, reason="Windows'ta Pillow EMF / WMF çizebilir")
def test_metafile_is_unsupported_without_windows(db, user, monkeypatch):
    monkeypatch.setattr(WmfImagePlugin.WmfStubImageFile, "_handler", None)
    storage = FakeStorage()
    f = _add(db, user, storage, "cizim.emf", _data("cizim.emf"))
    assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.UNSUPPORTED


def _share(image, color, tolerance=40) -> float:
    """Resimde [color]'a yakın piksellerin oranı."""
    pixels = np.asarray(image.convert("RGB"), dtype=np.int16)
    close = np.all(np.abs(pixels - np.array(color)) <= tolerance, axis=-1)
    return float(close.mean())


@pytest.mark.skipif(not WINDOWS, reason="EMF / WMF'yi Pillow yalnızca Windows'ta çizer")
@pytest.mark.parametrize(
    ("name", "colors"), [("cizim.emf", ((220, 30, 30), (30, 60, 220))), ("cizim.wmf", ((30, 180, 60),))]
)
def test_metafile_is_really_drawn_on_windows(name, colors):
    """cizim.emf mavi kare üstünde kırmızı daire, cizim.wmf beyaz üstünde yeşil üçgendir."""
    image = visual_index.open_image(_data(name))
    assert max(image.size) == pytest.approx(settings.visual_image_max_side, abs=1)
    for color in colors:
        assert _share(image, color) > 0.1


@pytest.mark.parametrize("name", ["cizimli.doc", "cizimli.xls", "cizimli.ppt.gz"])
def test_old_office_drawings(db, user, metafile_handler, name):
    storage = FakeStorage()
    f = _add(db, user, storage, name.removesuffix(".gz"), _data(name))
    assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.INDEXED
    assert [(r.kind, r.position) for r in _rows(db, f)] == [("embedded", 1), ("embedded", 2)]
    assert len(metafile_handler.sizes) == 2


def test_old_office_drawings_are_skipped_when_they_cannot_be_drawn(db, user, monkeypatch):
    monkeypatch.setattr(WmfImagePlugin.WmfStubImageFile, "_handler", None)
    storage = FakeStorage()
    f = _add(db, user, storage, "cizimli.doc", _data("cizimli.doc"))
    assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.EMPTY


def test_drawings_in_new_office_files(db, user, metafile_handler):
    docx = io.BytesIO()
    with zipfile.ZipFile(docx, "w") as zf:
        zf.writestr("word/media/image1.emf", _data("cizim.emf"))
        zf.writestr("word/media/image2.wmf", _data("cizim.wmf"))
        zf.writestr("docProps/thumbnail.wmf", _data("cizim.wmf") + b"\0")
    storage = FakeStorage()
    f = _add(db, user, storage, "rapor.docx", docx.getvalue())
    assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.INDEXED
    assert [(r.kind, r.position) for r in _rows(db, f)] == [("embedded", 1), ("embedded", 2)]


def _metafile_blip(rtype, instance, data, bounds, size_emu, compression=0x00, wbits=zlib.MAX_WBITS):
    if compression == 0x00:
        packer = zlib.compressobj(9, zlib.DEFLATED, wbits)
        saved = packer.compress(data) + packer.flush()
    else:
        saved = data
    header = struct.pack("<I4i2iIBB", len(data), *bounds, *size_emu, len(saved), compression, 0xFE)
    body = b"\x22" * (32 if instance & 1 else 16) + header + saved
    return struct.pack("<HHI", instance << 4, rtype, len(body)) + body


def test_metafile_blips():
    emf = _data("cizim.emf")
    wmf = _data("cizim.wmf")
    left, top, right, bottom, inch = struct.unpack_from("<4hH", wmf, 6)
    bare = wmf[22:]
    size_emu = (round((right - left) * 914400 / inch), round((bottom - top) * 914400 / inch))
    buf = (
        _metafile_blip(0xF01A, 0x3D4, emf, (0, 0, 7424, 4778), (2672640, 1720080))
        + _metafile_blip(0xF01B, 0x217, bare, (left, top, right, bottom), size_emu)
        + _metafile_blip(0xF01B, 0x216, bare, (left, top, right, bottom), size_emu, wbits=-zlib.MAX_WBITS)
        + _metafile_blip(0xF01A, 0x3D5, emf, (0, 0, 1, 1), (1, 1), compression=0xFE)
        + _metafile_blip(0xF01A, 0x3D4, b"\x02" * 100, (0, 0, 1, 1), (1, 1))
        + _metafile_blip(0xF01B, 0x216, bare, (0, 0, 70000, 10), size_emu)
        + _metafile_blip(0xF01C, 0x542, emf, (0, 0, 1, 1), (1, 1))
    )
    assert list(legacy_images.blips(buf)) == [emf, wmf, wmf, emf]


# --- Hareketli resimler ve çok sayfalı TIFF ---------------------------------------------------------------------------


def _animation(fmt: str, durations=(4000, 4000, 4000)) -> bytes:
    frames = [Image.new("RGB", (160, 120), color) for color in (RED, GREEN, BLUE)]
    return _encoded(frames[0], fmt, save_all=True, append_images=frames[1:], duration=list(durations), loop=0)


@pytest.mark.parametrize(("name", "fmt"), [("kedi.gif", "GIF"), ("kedi.png", "PNG"), ("kedi.webp", "WEBP")])
def test_animated_images_are_sampled_like_videos(db, user, monkeypatch, name, fmt):
    monkeypatch.setattr(settings, "visual_video_interval_seconds", 5)
    storage = FakeStorage()
    f = _add(db, user, storage, name, _animation(fmt))
    assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.INDEXED
    rows = _rows(db, f)
    assert [(r.kind, r.position) for r in rows] == [("frame", 0), ("frame", 4)]
    assert _color(rows[0]) == pytest.approx(RED, abs=12)
    assert _color(rows[1]) == pytest.approx(GREEN, abs=12)


def test_animation_without_durations_uses_the_default(monkeypatch):
    monkeypatch.setattr(settings, "visual_video_interval_seconds", 5)
    frames = [Image.new("RGB", (100, 100), (i * 8, 0, 0)) for i in range(30)]
    data = _encoded(frames[0], "PNG", save_all=True, append_images=frames[1:], duration=0)
    [part] = visual_index.extract_parts(data, "image")
    assert (part.kind, part.position) == ("frame", 1)
    assert part.image.getpixel((5, 5)) == (15 * 8, 0, 0)


def test_single_frame_gif_and_multi_picture_jpeg_are_one_image(db, user):
    storage = FakeStorage()
    gif = _add(db, user, storage, "tek.gif", _encoded(Image.new("RGB", (100, 100), RED), "GIF"))
    first, depth = Image.new("RGB", (300, 200), BLUE), Image.new("RGB", (300, 200), (128, 128, 128))
    mpo = _add(db, user, storage, "foto.jpg", _encoded(first, "MPO", save_all=True, append_images=[depth]))
    assert Image.open(io.BytesIO(storage.contents[mpo.storage_key])).n_frames == 2
    for f in (gif, mpo):
        assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.INDEXED
    assert [(r.kind, r.position) for r in _rows(db, gif)] == [("image", None)]
    [row] = _rows(db, mpo)
    assert row.kind == "image"
    assert _color(row) == pytest.approx(BLUE, abs=3)


def test_multi_page_tiff_pages(db, user, monkeypatch):
    pages = [Image.new("RGB", (300, 200), RED), Image.new("RGB", (32, 32), GREEN), Image.new("RGB", (300, 200), BLUE)]
    data = _encoded(pages[0], "TIFF", save_all=True, append_images=pages[1:])
    storage = FakeStorage()
    f = _add(db, user, storage, "taranmis.tiff", data)
    assert visual_index.index_file(db, f, storage, FakeEmbedder()) == visual_index.INDEXED
    rows = _rows(db, f)
    assert [(r.kind, r.position) for r in rows] == [("page", 1), ("page", 3)]
    assert _color(rows[1]) == pytest.approx(BLUE, abs=2)
    monkeypatch.setattr(settings, "visual_max_pages", 1)
    assert [p.position for p in visual_index.extract_parts(data, "image")] == [1]
