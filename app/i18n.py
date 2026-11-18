"""Sunucu mesajlarının dili (Türkçe / İngilizce).

Uygulama her istekte seçili dilini `Accept-Language` başlığıyla bildirir (`tr` ya da `en`). [LanguageMiddleware] bunu
isteğin bağlamına yazar; hata yanıtları ([translate_http_exception]) bu dilde döner. Mesajlar kodda Türkçe yazılır
(asıl metin); İngilizceleri bu dosyadaki tablodadır. Tabloda olmayan bir mesaj Türkçe kalır; testler
(tests/test_i18n.py) koddaki her hata mesajının burada karşılığı olduğunu denetler.

Özetin kendi dili ayrıdır: istemci onu istekte (`language` alanı) gönderir; bkz. app.summarize.summary_language.
"""
from __future__ import annotations

import contextvars
import re
from collections.abc import Callable

DEFAULT_LANGUAGE = "tr"
SUPPORTED = ("tr", "en")

_language: contextvars.ContextVar[str] = contextvars.ContextVar("request_language", default=DEFAULT_LANGUAGE)


def current() -> str:
    """İsteğin dili ("tr" / "en")."""
    return _language.get()


def normalize(language: str | None) -> str | None:
    """"en-US", "EN" gibi değerleri desteklenen bir dile çevirir; desteklenmiyorsa None."""
    if not language:
        return None
    base = language.strip().split("-")[0].split("_")[0].lower()
    return base if base in SUPPORTED else None


def parse_accept_language(header: str | None) -> str:
    """`Accept-Language` başlığından desteklenen ilk dili seçer (ağırlıklara göre). Yoksa Türkçe."""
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
    """İsteğin dilini (`Accept-Language`) bağlama yazar. Saf ASGI ara katmanı: bağlam değişkeni uç noktalara,
    iş parçacığı havuzunda çalışan eş zamanlı uçlara ve hata işleyicilerine de geçer."""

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


# ---- İngilizce karşılıklar -------------------------------------------------------------------------------------------

# Sabit mesajlar: Türkçe metin -> İngilizce metin.
_EN: dict[str, str] = {
    # Kimlik doğrulama
    "Kimlik doğrulama gerekli": "Authentication required",
    "Kimlik doğrulama servisine şu anda ulaşılamıyor": "The authentication service can't be reached right now",
    "Geçersiz veya süresi dolmuş token": "Invalid or expired token",
    # Depolama
    "Dosya depolama şu anda kullanılamıyor": "File storage is unavailable right now",
    "Dosya depolama yapılandırılmamış (S3_ACCESS_KEY / S3_SECRET_KEY)": "File storage isn't configured (S3_ACCESS_KEY / S3_SECRET_KEY)",
    "Dosya depolama yapılandırılmamış": "File storage isn't configured",
    "Depolama alanınız yetersiz.": "You don't have enough storage.",
    # Dosyalar
    "Dosya bulunamadı": "File not found",
    "Bu klasöre dosya yüklenemez (AI sonuçları klasörlerine yükleme yapılamaz)":
        "Files can't be uploaded to this folder (uploads aren't allowed in AI results folders)",
    "Bu yükleme tamamlanamaz": "This upload can't be completed",
    "Dosya henüz depolamaya ulaşmamış": "The file hasn't reached storage yet",
    "Yüklenen dosyanın boyutu bildirilenle uyuşmuyor": "The uploaded file's size doesn't match the declared size",
    "Dosya henüz hazır değil": "The file isn't ready yet",
    "Yapay zeka sonuçları yalnızca AI Sonuçlarım klasörlerine taşınabilir":
        "AI results can only be moved to My AI Results folders",
    "Dosya bu klasöre taşınamaz (AI sonuçları klasörlerine dosya konulamaz)":
        "The file can't be moved to this folder (files can't be placed in AI results folders)",
    # Klasörler
    "Klasör bulunamadı": "Folder not found",
    "Bu konumda aynı adlı bir klasör zaten var": "A folder with the same name already exists here",
    "Alt klasörün konumu üst klasörünün konumuyla aynı olmalı":
        "A subfolder must be in the same location as its parent folder",
    "Yapay zekâ sonuçları klasörleri taşınamaz": "AI results folders can't be moved",
    "Klasör bu klasöre taşınamaz (AI sonuçları klasörlerine klasör konulamaz)":
        "The folder can't be moved to this folder (folders can't be placed in AI results folders)",
    "Klasör kendi içine taşınamaz": "A folder can't be moved into itself",
    "Klasör çöp kutusunda bulunamadı": "Folder not found in the trash",
    # Plan
    "Plan değiştirme kapalı.": "Plan switching is turned off.",
    "Bulutta yapay zeka özeti Plus planına özeldir. Ücretsiz planda dosyalar yalnızca telefonda özetlenir.":
        "AI summaries in the cloud are exclusive to the Plus plan. On the free plan, files are summarized only on the phone.",
    # Özet
    "Yapay zeka sonuçları yeniden özetlenemez.": "AI results can't be summarized again.",
    "Dosya özetlenemeyecek kadar büyük.": "The file is too large to summarize.",
    "Bulut yapay zeka yapılandırılmamış.": "Cloud AI isn't configured.",
    "Özet kaydedilemedi (depolama hatası). Tekrar deneyin.": "The summary couldn't be saved (storage error). Try again.",
    "Bu dosyanın özeti yok": "This file has no summary",
    "İstemci ayrıldı; özetleme sunucuda sürüyor.": "The client left; summarizing continues on the server.",
    "Bu dosya için süren bir özetleme yok.": "There is no summary in progress for this file.",
    "Özetleme iptal edildi.": "Summarizing was cancelled.",
    "Özetleme sırasında beklenmeyen bir hata oluştu.": "An unexpected error occurred while summarizing.",
    "Bu dosya türü özetlenemiyor. Metin, PDF ve Word (DOCX, DOC) dosyaları özetlenebilir.":
        "This file type can't be summarized. Text, PDF and Word (DOCX, DOC) files can be summarized.",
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
}


def _files(n: str) -> str:
    return "1 file" if n == "1" else f"{n} files"


# Değişken içeren mesajlar: (Türkçe kalıp, İngilizce üretici).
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
    """Türkçe mesajı [language] diline (verilmezse isteğin diline) çevirir. Karşılığı yoksa olduğu gibi döner."""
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
    """Bu mesajın İngilizcesi var mı (testler için)."""
    return translate(message, "en") != message


def translate_detail(detail):
    """HTTP hata gövdesindeki `detail`: düz metin ya da {"code", "message"} sözlüğü; ikisi de çevrilir."""
    if isinstance(detail, str):
        return translate(detail)
    if isinstance(detail, dict) and isinstance(detail.get("message"), str):
        return {**detail, "message": translate(detail["message"])}
    return detail


# ---- Uygulamanın ürettiği dosya adları ---------------------------------------------------------------------------------

def restored_suffix(n: int, language: str | None = None) -> str:
    """Geri yüklenen öğe aynı adlı bir öğeyle çakışınca adına eklenen ek: " (geri yüklendi)", " (restored 2)"."""
    if (language or current()) == "en":
        return " (restored)" if n == 1 else f" (restored {n})"
    return " (geri yüklendi)" if n == 1 else f" (geri yüklendi {n})"
