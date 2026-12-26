import re
import unicodedata
import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models import FolderLocation


def _require_sent(model: BaseModel, **not_null: str) -> None:
    """Güncellemelerde en az bir alan gönderilmeli; [not_null] alanlar null olamaz."""
    sent = model.model_fields_set
    if not sent:
        raise ValueError("Güncellenecek en az bir alan gönderilmeli")
    for field, message in not_null.items():
        if field in sent and getattr(model, field) is None:
            raise ValueError(message)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str | None
    created_at: datetime
    used_storage: int


class MeOut(UserOut):
    """/me yanıtı."""

    plan_name: str
    storage_limit: int
    max_file_size: int
    trash_retention_days: int
    summary_count: int = 0
    summary_limit: int | None = None
    cloud_summary: bool = False


class PlanChange(BaseModel):
    """Deneme için plan değiştirme isteği."""

    plan: Literal["Free", "Plus"]


class MeUpdate(BaseModel):
    """Kullanıcı ayarları."""

    trash_retention_days: int | None = Field(default=None, ge=1, le=365)

    @model_validator(mode="after")
    def _at_least_one_field(self):
        _require_sent(self, trash_retention_days="trash_retention_days boş (null) olamaz")
        return self


_COLOR_RE = re.compile(r"#[0-9A-Fa-f]{6}")


def _clean_name(value: str, label: str) -> str:
    """Adı doğrular."""
    name = value.strip()
    if not 1 <= len(name) <= 255:
        raise ValueError(f"{label} 1-255 karakter olmalı")
    if "/" in name or "\\" in name:
        raise ValueError(f"{label} '/' veya '\\' içeremez")
    return name


def _clean_folder_name(value: str | None) -> str | None:
    return None if value is None else _clean_name(value, "Klasör adı")


def _clean_color(value: str | None) -> str | None:
    """Rengi "#RRGGBB" biçiminde saklar; boşsa renk yok."""
    if value is None:
        return None
    color = value.strip()
    if not _COLOR_RE.fullmatch(color):
        raise ValueError("Renk '#RRGGBB' biçiminde olmalı (ör. #1E88E5)")
    return color.upper()


_EMOJI_MAX_CHARS = 16


def _clean_emoji(value: str | None) -> str | None:
    """Klasör emojisini doğrular; boş ya da null emoji yok demektir."""
    if value is None:
        return None
    emoji = value.strip()
    if not emoji:
        return None
    if len(emoji) > _EMOJI_MAX_CHARS:
        raise ValueError(f"Emoji en fazla {_EMOJI_MAX_CHARS} karakter olabilir")
    if any(unicodedata.category(ch) in ("Cc", "Zs", "Zl", "Zp") for ch in emoji):
        raise ValueError("Emoji boşluk ya da denetim karakteri içeremez")
    if emoji.isascii():
        raise ValueError("Geçerli bir emoji olmalı")
    return emoji


class FolderCreate(BaseModel):
    """Klasör oluşturma isteği."""

    name: str
    parent_id: uuid.UUID | None = None
    location: FolderLocation | None = None
    color: str | None = None
    emoji: str | None = None
    favorite: bool = False

    _check_name = field_validator("name")(_clean_folder_name)
    _check_color = field_validator("color")(_clean_color)
    _check_emoji = field_validator("emoji")(_clean_emoji)


class FolderUpdate(BaseModel):
    """Klasör güncelleme. Gönderilmeyen alan değişmez; color ya da emoji için null göndermek onu siler."""

    name: str | None = None
    color: str | None = None
    emoji: str | None = None
    favorite: bool | None = None
    parent_id: uuid.UUID | None = None

    _check_name = field_validator("name")(_clean_folder_name)
    _check_color = field_validator("color")(_clean_color)
    _check_emoji = field_validator("emoji")(_clean_emoji)

    @model_validator(mode="after")
    def _at_least_one_field(self):
        _require_sent(self, name="Klasör adı boş (null) olamaz", favorite="favorite true ya da false olmalı")
        return self


class FolderOut(BaseModel):
    """Klasör bilgisi."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    parent_id: uuid.UUID | None
    name: str
    location: FolderLocation
    color: str | None
    emoji: str | None
    favorite: bool
    created_at: datetime


_MIME_RE = re.compile(r"[A-Za-z0-9!#$&^_.+-]{1,127}/[A-Za-z0-9!#$&^_.+-]{1,127}")


def _clean_file_name(value: str) -> str:
    return _clean_name(value, "Dosya adı")


class FileInitRequest(BaseModel):
    """Yükleme başlatma isteği."""

    name: str
    size: int = Field(gt=0, description="Bayt cinsinden gerçek dosya boyutu")
    mime_type: str = "application/octet-stream"
    folder_id: uuid.UUID | None = None

    _check_name = field_validator("name")(_clean_file_name)

    @field_validator("mime_type", mode="before")
    @classmethod
    def _check_mime(cls, value):
        """Türü küçük harfe çevirip denetler; boşsa bilinmiyor demektir."""
        if value is None or (isinstance(value, str) and not value.strip()):
            return "application/octet-stream"
        if not isinstance(value, str):
            raise ValueError("Geçersiz dosya türü")
        mime = value.strip().lower()
        if not _MIME_RE.fullmatch(mime):
            raise ValueError("Geçersiz dosya türü")
        return mime


class FileUpdate(BaseModel):
    """Dosya güncelleme. Gönderilmeyen alan değişmez; folder_id null ise dosya en üste taşınır."""

    name: str | None = None
    favorite: bool | None = None
    folder_id: uuid.UUID | None = None

    @field_validator("name")
    @classmethod
    def _check_name(cls, value):
        return None if value is None else _clean_file_name(value)

    @model_validator(mode="after")
    def _at_least_one_field(self):
        _require_sent(self, name="Dosya adı boş (null) olamaz", favorite="favorite true ya da false olmalı")
        return self


class FileOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    folder_id: uuid.UUID | None
    name: str
    size: int
    mime_type: str | None
    favorite: bool
    status: str
    created_at: datetime
    has_summary: bool = False


class SummaryOut(BaseModel):
    """Dosyanın özeti. [truncated] yalnızca ilk bölümün özetlendiğini söyler."""

    summary: str
    truncated: bool = False
    created_at: datetime


class SummaryItemOut(SummaryOut):
    """AI Sonuçlarım'daki bir özet."""

    id: uuid.UUID
    file: FileOut


class SummarizeIn(BaseModel):
    """Bulut özeti isteği. Parola yalnızca bu istek süresince bellekte kalır."""

    password: str | None = Field(default=None, max_length=256, repr=False)
    join_only: bool = False
    language: str | None = Field(default=None, max_length=8)


class SummaryIn(BaseModel):
    """Telefonda çıkan özetin kaydı."""

    summary: str

    @field_validator("summary")
    @classmethod
    def _clean(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Özet boş olamaz")
        if len(value) > 5_000:
            raise ValueError("Özet çok uzun")
        return value


class FileInitResponse(BaseModel):
    file: FileOut
    upload_url: str
    upload_headers: dict[str, str]
    expires_in: int


class DownloadUrlResponse(BaseModel):
    url: str
    expires_in: int


class TrashFileOut(BaseModel):
    id: uuid.UUID
    name: str
    size: int
    mime_type: str | None
    deleted_at: datetime
    purge_at: datetime
    days_left: int


class TrashFolderOut(BaseModel):
    id: uuid.UUID
    name: str
    color: str | None
    emoji: str | None
    file_count: int
    size: int
    deleted_at: datetime
    purge_at: datetime
    days_left: int


class TrashFolderContents(BaseModel):
    """Çöpteki bir klasörün içi."""

    retention_days: int
    folder: TrashFolderOut
    folders: list[TrashFolderOut]
    files: list[TrashFileOut]


class TrashOut(BaseModel):
    retention_days: int
    files: list[TrashFileOut]
    folders: list[TrashFolderOut]


class TrashIds(BaseModel):
    """Çöp kutusunda işlem yapılacak öğeler."""

    file_ids: list[uuid.UUID] = Field(default_factory=list, max_length=1000)
    folder_ids: list[uuid.UUID] = Field(default_factory=list, max_length=1000)

    @model_validator(mode="after")
    def _not_empty(self):
        if not self.file_ids and not self.folder_ids:
            raise ValueError("En az bir öğe belirtilmeli")
        return self


class TrashCount(BaseModel):
    count: int


class SearchHitOut(BaseModel):
    """Arama sonucu: bir dosya ya da klasör.

    [path] bulunduğu klasörün yolu (kökten). [name_ranges] adda, [snippet_ranges] metin parçasında aranan
    kelimelerin geçtiği yerlerdir: [başlangıç, bitiş) çiftleri.
    """

    type: Literal["file", "folder"]
    file: FileOut | None = None
    folder: FolderOut | None = None
    path: list[str] = []
    name_ranges: list[list[int]] = []
    snippet: str | None = None
    snippet_ranges: list[list[int]] = []


class AssistantFileOut(BaseModel):
    """Asistanın bulduğu bir dosya ve bulunduğu klasörün yolu (kökten; en üstteki dosyada boş)."""

    file: FileOut
    path: list[str] = []


class VisualMatchOut(BaseModel):
    """Dosyanın sorguya en benzer görsel parçası.

    [kind]: image (resmin kendisi), page (PDF sayfası, [position] sayfa no), embedded (belgedeki resim, [position]
    sıra), frame (video ya da hareketli resim karesi, [position] saniye). [score] kosinüs benzerliği. [verified] true
    ise model görselde gördü; null ise modele sorulmadı ya da cevap alınamadı.
    """

    kind: str
    position: int | None
    score: float
    verified: bool | None


class AssistantVisualFileOut(BaseModel):
    file: FileOut
    path: list[str] = []
    match: VisualMatchOut


class AssistantVisualOut(BaseModel):
    """Görsel aramanın sonucu. [checked] modelin baktığı aday, [rejected] "yok" dediği aday, [pending] görselleri henüz
    taranmamış dosya sayısı."""

    files: list[AssistantVisualFileOut]
    checked: int
    rejected: int
    pending: int


class AssistantFilesOut(BaseModel):
    """Sorguya uyan dosyaların sayısı, toplam boyutu (bayt) ve ilk [limit] tanesi."""

    total: int
    total_size: int
    files: list[AssistantFileOut]
