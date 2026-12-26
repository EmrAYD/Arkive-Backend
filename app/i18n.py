"""Sunucu mesajlarının dili. Uygulama dilini Accept-Language ile bildirir; mesajlar kodda Türkçedir ve gerekince
İngilizceye çevrilir.
"""
from __future__ import annotations

import contextvars
import re
from collections.abc import Callable

DEFAULT_LANGUAGE = "tr"
SUPPORTED = ("tr", "en")

_language: contextvars.ContextVar[str] = contextvars.ContextVar("request_language", default=DEFAULT_LANGUAGE)


def current() -> str:
    """İsteğin dili."""
    return _language.get()


def normalize(language: str | None) -> str | None:
    """"en-US" gibi değerleri desteklenen dile çevirir; desteklenmiyorsa None."""
    if not language:
        return None
    base = language.strip().split("-")[0].split("_")[0].lower()
    return base if base in SUPPORTED else None


def parse_accept_language(header: str | None) -> str:
    """Accept-Language başlığından desteklenen ilk dili seçer; yoksa Türkçe."""
    if not header:
        return DEFAULT_LANGUAGE
    choices: list[tuple[float, int, str]] = []
    for index, part in enumerate(header.split(",")):
        piece = part.strip()
        if not piece:
            continue
        tag, _, params = piece.partition(";")
        weight = 1.0
        match = re.search(r"q=([0-9.]+)", params)
        if match:
            try:
                weight = float(match.group(1))
            except ValueError:
                weight = 0.0
        language = normalize(tag)
        if language and weight > 0:
            choices.append((-weight, index, language))
    return min(choices)[2] if choices else DEFAULT_LANGUAGE


class LanguageMiddleware:
    """İsteğin dilini bağlama yazan ASGI ara katmanı."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        header = None
        for name, value in scope.get("headers") or []:
            if name == b"accept-language":
                header = value.decode("latin-1")
                break
        token = _language.set(parse_accept_language(header))
        try:
            await self.app(scope, receive, send)
        finally:
            _language.reset(token)


_EN: dict[str, str] = {
    "Kimlik doğrulama gerekli": "Authentication required",
    "Kimlik doğrulama servisine şu anda ulaşılamıyor": "The authentication service can't be reached right now",
    "Geçersiz veya süresi dolmuş token": "Invalid or expired token",
    "Dosya depolama şu anda kullanılamıyor": "File storage is unavailable right now",
    "Dosya depolama yapılandırılmamış (S3_ACCESS_KEY / S3_SECRET_KEY)": "File storage isn't configured (S3_ACCESS_KEY / S3_SECRET_KEY)",
    "Dosya depolama yapılandırılmamış": "File storage isn't configured",
    "Depolama alanınız yetersiz.": "You don't have enough storage.",
    "Dosya bulunamadı": "File not found",
    "Bu yükleme tamamlanamaz": "This upload can't be completed",
    "Dosya henüz depolamaya ulaşmamış": "The file hasn't reached storage yet",
    "Yüklenen dosyanın boyutu bildirilenle uyuşmuyor": "The uploaded file's size doesn't match the declared size",
    "Dosya henüz hazır değil": "The file isn't ready yet",
    "Klasör bulunamadı": "Folder not found",
    "Bu konumda aynı adlı bir klasör zaten var": "A folder with the same name already exists here",
    "Alt klasörün konumu üst klasörünün konumuyla aynı olmalı":
        "A subfolder must be in the same location as its parent folder",
    "Klasör kendi içine taşınamaz": "A folder can't be moved into itself",
    "Klasör çöp kutusunda bulunamadı": "Folder not found in the trash",
    "Plan değiştirme kapalı.": "Plan switching is turned off.",
    "Bulutta yapay zeka özeti Plus planına özeldir. Ücretsiz planda dosyalar yalnızca telefonda özetlenir.":
        "AI summaries in the cloud are exclusive to the Plus plan. On the free plan, files are summarized only on the phone.",
    "Dosya özetlenemeyecek kadar büyük.": "The file is too large to summarize.",
    "Bulut yapay zeka yapılandırılmamış.": "Cloud AI isn't configured.",
    "Bu dosyanın özeti yok": "This file has no summary",
    "İstemci ayrıldı; özetleme sunucuda sürüyor.": "The client left; summarizing continues on the server.",
    "Bu dosya için süren bir özetleme yok.": "There is no summary in progress for this file.",
    "Özetleme iptal edildi.": "Summarizing was cancelled.",
    "Özetleme sırasında beklenmeyen bir hata oluştu.": "An unexpected error occurred while summarizing.",
    "Bu dosya türü özetlenemiyor. Metin, PDF, Word (DOCX, DOC), Excel (XLSX, XLS), PowerPoint (PPTX, PPT) ve ses "
    "dosyaları özetlenebilir.":
        "This file type can't be summarized. Text, PDF, Word (DOCX, DOC), Excel (XLSX, XLS), PowerPoint (PPTX, PPT) and "
        "audio files can be summarized.",
    "Ses özetleme bu sunucuda kurulu değil (Whisper).": "Audio summaries aren't set up on this server (Whisper).",
    "Ses dosyası okunamadı (bozuk ya da desteklenmeyen biçimde).":
        "Couldn't read the audio file (it may be corrupt or in an unsupported format).",
    "Ses kaydında konuşma bulunamadı.": "No speech was found in the recording.",
    "Ses yazıya çevrilemedi. Lütfen sonra tekrar deneyin.":
        "The recording couldn't be transcribed. Please try again later.",
    "Excel dosyası okunamadı (bozuk olabilir).": "Couldn't read the Excel file (it may be corrupt).",
    "PowerPoint sunusu okunamadı (bozuk olabilir).": "Couldn't read the PowerPoint presentation (it may be corrupt).",
    "Şifreli Excel dosyası okunamadı (bozuk ya da desteklenmeyen şifreleme).":
        "Couldn't read the encrypted Excel file (corrupt or unsupported encryption).",
    "Şifreli PowerPoint sunusu okunamadı (bozuk ya da desteklenmeyen şifreleme).":
        "Couldn't read the encrypted PowerPoint presentation (corrupt or unsupported encryption).",
    "PDF okunamadı (bozuk olabilir).": "Couldn't read the PDF (it may be corrupt).",
    "Şifreli PDF özetlenemez.": "Encrypted PDFs can't be summarized.",
    "PDF sayfaları okunamadı (bozuk olabilir).": "Couldn't read the PDF pages (it may be corrupt).",
    "Dosya parolalı. Özetlemek için parolayı girin.": "The file is password-protected. Enter the password to summarize it.",
    "Parola yanlış.": "Wrong password.",
    "Bu parolalı .doc dosyasının şifreleme yöntemi desteklenmiyor.":
        "The encryption method of this password-protected .doc file isn't supported.",
    "Şifreli .doc dosyası okunamadı (bozuk olabilir ya da şifreleme yöntemi desteklenmiyor).":
        "Couldn't read the encrypted .doc file (it may be corrupt, or its encryption method isn't supported).",
    "Şifreli Word belgesi okunamadı (bozuk ya da desteklenmeyen şifreleme).":
        "Couldn't read the encrypted Word document (corrupt or unsupported encryption).",
    "Word belgesi okunamadı (bozuk olabilir).": "Couldn't read the Word document (it may be corrupt).",
    "Word belgesi okunamadı (bozuk olabilir ya da desteklenmeyen biçimde).":
        "Couldn't read the Word document (it may be corrupt or in an unsupported format).",
    "Dosyadan okunabilir metin çıkarılamadı (taranmış ya da yalnızca görsellerden oluşuyor olabilir).":
        "No readable text could be extracted from the file (it may be scanned or made up only of images).",
    "Bulut yapay zeka yapılandırılmamış (LLM_BASE_URL / LLM_MODEL).": "Cloud AI isn't configured (LLM_BASE_URL / LLM_MODEL).",
    "Yapay zeka sunucusundan yanıt alınamadı. Lütfen sonra tekrar deneyin.":
        "No response from the AI server. Please try again later.",
    "Yapay zeka sunucusu boş yanıt verdi.": "The AI server returned an empty response.",
    "Görsel arama kapalı.": "Visual search is turned off.",
    "Görsel arama modeli yüklenemedi; biraz sonra tekrar deneyin.":
        "The visual search model couldn't be loaded; please try again a little later.",
}


def _files(n: str) -> str:
    return "1 file" if n == "1" else f"{n} files"


_EN_PATTERNS: list[tuple[re.Pattern[str], Callable[[re.Match[str]], str]]] = [
    (
        re.compile(r"Dosya çok büyük\. (.+) planında dosya başına en fazla (\d+) MB yüklenebilir\."),
        lambda m: f"The file is too large. On the {m.group(1)} plan you can upload at most {m.group(2)} MB per file.",
    ),
    (
        re.compile(r"Ücretsiz planda en çok (\d+) dosya özetlenebilir\. Sınırsız özet için Plus'a geçin\."),
        lambda m: f"On the free plan, at most {_files(m.group(1))} can be summarized. Go Plus for unlimited summaries.",
    ),
    (re.compile(r"(.+) planı tanımlı değil\."), lambda m: f"The {m.group(1)} plan isn't defined."),
]


def translate(message: str, language: str | None = None) -> str:
    """Türkçe mesajı istenen dile çevirir; karşılığı yoksa olduğu gibi döner."""
    language = language or current()
    if language != "en" or not isinstance(message, str):
        return message
    if message in _EN:
        return _EN[message]
    for pattern, build in _EN_PATTERNS:
        match = pattern.fullmatch(message)
        if match:
            return build(match)
    return message


def has_translation(message: str) -> bool:
    """Mesajın İngilizcesi var mı."""
    return translate(message, "en") != message


def translate_detail(detail):
    """Hata gövdesindeki detail'i çevirir."""
    if isinstance(detail, str):
        return translate(detail)
    if isinstance(detail, dict) and isinstance(detail.get("message"), str):
        return {**detail, "message": translate(detail["message"])}
    return detail


def restored_suffix(n: int, language: str | None = None) -> str:
    """Geri yüklenen öğe aynı adlı bir öğeyle çakışınca adına eklenen ek."""
    if (language or current()) == "en":
        return " (restored)" if n == 1 else f" (restored {n})"
    return " (geri yüklendi)" if n == 1 else f" (geri yüklendi {n})"
