"""Test verisi: içinde resim olan eski biçimde Word (.doc), Excel (.xls) ve PowerPoint (.ppt) dosyaları üretir.

Önce python-docx, openpyxl ve python-pptx ile yeni biçimde belgeler yazılır, sonra LibreOffice bunları eski biçime
çevirir. Her belgede üç resim vardır: kırmızı PNG (300x200), mavi JPEG (240x240) ve görsel aramada atlanması gereken
küçük bir simge (16x16).

Üretilenler: resimli.doc, resimli.xls, resimli.ppt.gz (LibreOffice'in .ppt çıktısı büyük olduğu için gzip ile).

Kullanım (LibreOffice gerekir): python make_legacy_images.py CIKTI_KLASORU
"""
import gzip
import io
import os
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
    ppt = os.path.join(out, "resimli.ppt")
    with open(ppt, "rb") as src, gzip.open(ppt + ".gz", "wb", compresslevel=9) as dst:
        dst.write(src.read())
    os.remove(ppt)


if __name__ == "__main__":
    main()
