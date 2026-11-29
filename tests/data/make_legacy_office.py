"""Test verisi: LibreOffice ile eski biçimde Excel (.xls) ve PowerPoint (.ppt) dosyaları üretir.

Üretilenler: tablo.xls, parolali.xls (parola: parola123), sunu.ppt.gz (sunu.ppt gzip ile sıkıştırılmış; LibreOffice'in
.ppt çıktısı ~450 KB olduğu için). LibreOffice .ppt'yi parolayla kaydedemez.

Kullanım (LibreOffice ve onun Python'u gerekir): python3 make_legacy_office.py CIKTI_KLASORU
"""
import gzip
import os
import subprocess
import sys
import time

import uno
from com.sun.star.beans import PropertyValue

PASSWORD = "parola123"


def prop(name, value):
    p = PropertyValue()
    p.Name, p.Value = name, value
    return p


def connect():
    process = subprocess.Popen(
        ["soffice", "--headless", "--invisible", "--norestore", "--accept=socket,host=127.0.0.1,port=2099;urp;"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    local = uno.getComponentContext()
    resolver = local.ServiceManager.createInstanceWithContext("com.sun.star.bridge.UnoUrlResolver", local)
    for _ in range(60):
        try:
            ctx = resolver.resolve("uno:socket,host=127.0.0.1,port=2099;urp;StarOffice.ComponentContext")
            return process, ctx.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", ctx)
        except Exception:  # noqa: BLE001
            time.sleep(0.5)
    raise SystemExit("LibreOffice'e bağlanılamadı")


def excel(desktop, path, password=None):
    doc = desktop.loadComponentFromURL("private:factory/scalc", "_blank", 0, (prop("Hidden", True),))
    sheet = doc.Sheets.getByIndex(0)
    sheet.Name = "Satışlar"
    for r, row in enumerate([["Ürün", "Adet", "Tarih"], ["Kırmızı kalem", 3, None], ["Defter", 0.1, None]]):
        for c, value in enumerate(row):
            cell = sheet.getCellByPosition(c, r)
            if isinstance(value, str):
                cell.String = value
            elif value is not None:
                cell.Value = value
    date = sheet.getCellByPosition(2, 1)
    date.Formula = "=DATE(2026;11;28)"
    formats, locale = doc.NumberFormats, uno.createUnoStruct("com.sun.star.lang.Locale")
    key = formats.queryKey("YYYY-MM-DD", locale, False)
    date.NumberFormat = key if key != -1 else formats.addNew("YYYY-MM-DD", locale)
    sheet.getCellByPosition(2, 2).Formula = "=B2*B3"
    doc.Sheets.insertNewByName("Notlar", 1)
    doc.Sheets.getByName("Notlar").getCellByPosition(0, 0).String = "Kasım sonu sayımı"
    extra = [prop("Password", password)] if password else []
    doc.storeToURL(uno.systemPathToFileUrl(path), tuple([prop("FilterName", "MS Excel 97")] + extra))
    doc.close(True)


def powerpoint(desktop, path):
    doc = desktop.loadComponentFromURL("private:factory/simpress", "_blank", 0, (prop("Hidden", True),))
    pages = doc.DrawPages
    while pages.Count < 2:
        pages.insertNewByIndex(pages.Count - 1)
    slides = [
        ("Veri Yapıları", "Dördüncü hafta", "Giriş slaytı"),
        ("Yığınlar", "LIFO düzeni\npush ve pop işlemleri", "Örnek kodu tahtada göster"),
    ]
    for i, (title, body, note) in enumerate(slides):
        page = pages.getByIndex(i)
        page.Layout = 1
        page.getByIndex(0).String = title
        page.getByIndex(1).String = body
        notes = page.NotesPage
        for k in range(notes.Count):
            if notes.getByIndex(k).ShapeType == "com.sun.star.presentation.NotesShape":
                notes.getByIndex(k).String = note
    doc.storeToURL(uno.systemPathToFileUrl(path), (prop("FilterName", "MS PowerPoint 97"),))
    doc.close(True)


def main():
    out = os.path.abspath(sys.argv[1])
    process, desktop = connect()
    try:
        excel(desktop, os.path.join(out, "tablo.xls"))
        excel(desktop, os.path.join(out, "parolali.xls"), PASSWORD)
        ppt = os.path.join(out, "sunu.ppt")
        powerpoint(desktop, ppt)
        with open(ppt, "rb") as src, gzip.open(ppt + ".gz", "wb", compresslevel=9) as dst:
            dst.write(src.read())
        os.remove(ppt)
    finally:
        try:
            desktop.terminate()
        except Exception:  # noqa: BLE001
            pass
        process.wait(timeout=30)


if __name__ == "__main__":
    main()
