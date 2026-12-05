"""Test verisi: içinde resim olan eski biçimde Word (.doc), Excel (.xls) ve PowerPoint (.ppt) dosyaları üretir.

Önce python-docx, openpyxl ve python-pptx ile yeni biçimde belgeler yazılır, sonra LibreOffice bunları eski biçime
çevirir. Her belgede üç resim vardır: kırmızı PNG (300x200), mavi JPEG (240x240) ve görsel aramada atlanması gereken
küçük bir simge (16x16).

Üretilenler: resimli.doc, resimli.xls, resimli.ppt.gz (LibreOffice'in .ppt çıktısı büyük olduğu için gzip ile).

Ayrıca çizim (EMF / WMF) içeren eski belgeler: önce iki SVG LibreOffice ile cizim.emf (mavi kare üstünde kırmızı daire,
300x200) ve cizim.wmf (yeşil üçgen, 240x240) dosyalarına çevrilir, sonra bu çizimler düz ODF belgelerine konup
cizimli.doc, cizimli.xls ve cizimli.ppt.gz üretilir.

Kullanım (LibreOffice gerekir): python make_legacy_images.py CIKTI_KLASORU
"""
import base64
import gzip
import io
import os
import shutil
import subprocess
import sys
import tempfile

from PIL import Image

RED = (220, 30, 30)
BLUE = (30, 60, 220)


def _png(size, color) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def _jpeg(size, color) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "JPEG", quality=90)
    return buf.getvalue()


def _pictures():
    return [_png((300, 200), RED), _jpeg((240, 240), BLUE), _png((16, 16), (0, 0, 0))]


def word(path):
    from docx import Document
    from docx.shared import Cm

    d = Document()
    d.add_paragraph("Resimli eski Word belgesi")
    for picture, width in zip(_pictures(), (8, 6, 0.5)):
        d.add_picture(io.BytesIO(picture), width=Cm(width))
    d.save(path)


def excel(path):
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image as SheetImage

    wb = Workbook()
    ws = wb.active
    ws["A1"] = "Resimli eski Excel tablosu"
    for picture, cell in zip(_pictures(), ("B3", "H3", "B20")):
        ws.add_image(SheetImage(io.BytesIO(picture)), cell)
    wb.save(path)


def powerpoint(path):
    from pptx import Presentation
    from pptx.util import Inches

    p = Presentation()
    slide = p.slides.add_slide(p.slide_layouts[6])
    for picture, left in zip(_pictures(), (0.5, 4.5, 8.5)):
        slide.shapes.add_picture(io.BytesIO(picture), Inches(left), Inches(1))
    p.save(path)


SQUARE_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="300" height="200" viewBox="0 0 300 200">'
    '<rect width="300" height="200" fill="#1e3cdc"/><circle cx="150" cy="100" r="60" fill="#dc1e1e"/></svg>'
)
TRIANGLE_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="240" viewBox="0 0 240 240">'
    '<rect width="240" height="240" fill="#ffffff"/><polygon points="120,10 230,230 10,230" fill="#1eb43c"/></svg>'
)
_ODF_NS = (
    'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
    'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
    'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
    'xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0" '
    'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0"'
)


def _frame(data: bytes, x: float, width: float, height: float, anchored: bool) -> str:
    anchor = ' text:anchor-type="as-char"' if anchored else ""
    return (
        f'<draw:frame{anchor} svg:x="{x}cm" svg:y="2cm" svg:width="{width}cm" svg:height="{height}cm"><draw:image>'
        f"<office:binary-data>{base64.b64encode(data).decode()}</office:binary-data></draw:image></draw:frame>"
    )


def _flat_odf(kind: str, emf: bytes, wmf: bytes) -> str:
    """İki çizimi içeren düz (tek XML dosyalık) ODF metni, sunusu ya da tablosu."""
    if kind == "text":
        body = (
            f"<office:text><text:p>Çizimli eski Word belgesi</text:p><text:p>{_frame(emf, 0, 9, 6, True)}</text:p>"
            f"<text:p>{_frame(wmf, 0, 6, 6, True)}</text:p></office:text>"
        )
    elif kind == "presentation":
        body = (
            f'<office:presentation><draw:page draw:name="s1">{_frame(emf, 1, 9, 6, False)}'
            f"{_frame(wmf, 12, 6, 6, False)}</draw:page></office:presentation>"
        )
    else:
        body = (
            f'<office:spreadsheet><table:table table:name="T"><table:shapes>{_frame(emf, 1, 9, 6, False)}'
            f"{_frame(wmf, 12, 6, 6, False)}</table:shapes><table:table-row><table:table-cell/></table:table-row>"
            "</table:table></office:spreadsheet>"
        )
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><office:document {_ODF_NS} office:version="1.3" '
        f'office:mimetype="application/vnd.oasis.opendocument.{kind}"><office:body>{body}</office:body>'
        "</office:document>"
    )


def drawings(out, work, profile):
    """cizim.emf, cizim.wmf ve bu iki çizimi içeren cizimli.doc / .xls / .ppt.gz."""
    made = {}
    for svg, target in ((SQUARE_SVG, "emf"), (TRIANGLE_SVG, "wmf")):
        folder = os.path.join(work, target)
        os.makedirs(folder)
        source = os.path.join(folder, "cizim.svg")
        with open(source, "w", encoding="utf-8") as f:
            f.write(svg)
        convert(source, target, folder, profile)
        path = os.path.join(folder, f"cizim.{target}")
        shutil.copy(path, os.path.join(out, f"cizim.{target}"))
        with open(path, "rb") as f:
            made[target] = f.read()
    for kind, ext, target in (
        ("text", "fodt", "doc:MS Word 97"),
        ("spreadsheet", "fods", "xls:MS Excel 97"),
        ("presentation", "fodp", "ppt:MS PowerPoint 97"),
    ):
        source = os.path.join(work, f"cizimli.{ext}")
        with open(source, "w", encoding="utf-8") as f:
            f.write(_flat_odf(kind, made["emf"], made["wmf"]))
        convert(source, target, out, profile)
    _gzip(os.path.join(out, "cizimli.ppt"))


def _gzip(path):
    with open(path, "rb") as src, gzip.open(path + ".gz", "wb", compresslevel=9) as dst:
        dst.write(src.read())
    os.remove(path)


def convert(source, target_format, out_dir, profile):
    subprocess.run(
        [
            "soffice",
            f"-env:UserInstallation=file://{profile}",
            "--headless",
            "--convert-to",
            target_format,
            "--outdir",
            out_dir,
            source,
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def main():
    out = os.path.abspath(sys.argv[1])
    with tempfile.TemporaryDirectory() as work:
        profile = os.path.join(work, "profil")
        for writer, name, target in (
            (word, "resimli.docx", "doc:MS Word 97"),
            (excel, "resimli.xlsx", "xls:MS Excel 97"),
            (powerpoint, "resimli.pptx", "ppt:MS PowerPoint 97"),
        ):
            source = os.path.join(work, name)
            writer(source)
            convert(source, target, out, profile)
        drawings(out, work, profile)
    _gzip(os.path.join(out, "resimli.ppt"))


if __name__ == "__main__":
    main()
