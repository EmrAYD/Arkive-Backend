import enum
import uuid
from datetime import datetime

from decimal import Decimal

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
    exists,
    func,
    text,
)
from sqlalchemy.orm import Mapped, aliased, column_property, mapped_column

from app.db import Base

VECTOR_DIMENSIONS = 768
"""Görsel arama vektörlerinin boyutu (EmbeddingGemma 2)."""


class User(Base):
    """Kullanıcılar. firebase_uid, Firebase kullanıcısıyla bağlantıyı kurar."""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    firebase_uid: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    email: Mapped[str | None] = mapped_column(String(320), index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    used_storage: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default="0"
    )
    trash_retention_days: Mapped[int] = mapped_column(
        Integer, default=30, server_default="30"
    )

    __table_args__ = (
        CheckConstraint(
            "trash_retention_days BETWEEN 1 AND 365", name="ck_users_trash_retention_days"
        ),
    )


class FolderLocation(str, enum.Enum):
    """Klasörün görüneceği sayfa."""

    home = "home"


class Folder(Base):
    """Klasörler. parent_id boşsa klasör sayfanın en üstündedir."""

    __tablename__ = "folders"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )

    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("folders.id", ondelete="CASCADE"), index=True
    )

    name: Mapped[str] = mapped_column(String(255))

    location: Mapped[str] = mapped_column(String(16))

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    color: Mapped[str | None] = mapped_column(String(20))
    emoji: Mapped[str | None] = mapped_column(String(64))
    favorite: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)

    __table_args__ = (
        CheckConstraint("location IN ('home', 'ai_results')", name="ck_folders_location"),
        Index(
            "uq_folders_root_name",
            "user_id",
            "location",
            "name",
            unique=True,
            postgresql_where=text("parent_id IS NULL AND deleted_at IS NULL"),
            sqlite_where=text("parent_id IS NULL AND deleted_at IS NULL"),
        ),
        Index(
            "uq_folders_child_name",
            "parent_id",
            "name",
            unique=True,
            postgresql_where=text("parent_id IS NOT NULL AND deleted_at IS NULL"),
            sqlite_where=text("parent_id IS NOT NULL AND deleted_at IS NULL"),
        ),
    )


class File(Base):
    """Dosyalar. İçerik depolamada, bilgiler burada tutulur; folder_id boşsa dosya en üsttedir."""

    __tablename__ = "files"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    folder_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("folders.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    size: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(16), default="uploading", server_default="uploading")
    storage_key: Mapped[str] = mapped_column(String(512), unique=True)
    mime_type: Mapped[str | None] = mapped_column(String(255))
    favorite: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    content_hash: Mapped[str | None] = mapped_column(String(64), index=True)

    __table_args__ = (
        CheckConstraint("size >= 0", name="ck_files_size"),
        CheckConstraint(
            "status IN ('uploading', 'ready', 'failed', 'deleted')", name="ck_files_status"
        ),
    )


class SubscriptionPlan(Base):
    """Abonelik planları. storage_limit toplam depolama sınırıdır (bayt)."""

    __tablename__ = "subscription_plans"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    storage_limit: Mapped[int] = mapped_column(BigInteger)

    __table_args__ = (
        CheckConstraint("price >= 0", name="ck_subscription_plans_price"),
        CheckConstraint("storage_limit > 0", name="ck_subscription_plans_storage_limit"),
    )


class UserSubscription(Base):
    """Hangi kullanıcının hangi plana abone olduğu."""

    __tablename__ = "user_subscriptions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    plan_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("subscription_plans.id", ondelete="RESTRICT"), index=True
    )
    start_date: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    end_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default="active", server_default="active")

    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'expired', 'cancelled')", name="ck_user_subscriptions_status"
        ),
        CheckConstraint(
            "end_date IS NULL OR end_date > start_date", name="ck_user_subscriptions_dates"
        ),
    )


class Payment(Base):
    """Ödemeler. Ödemesi olan abonelik silinemez."""

    __tablename__ = "payments"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_subscription_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user_subscriptions.id", ondelete="RESTRICT"), index=True
    )
    provider_payment_id: Mapped[str] = mapped_column(String(255), unique=True)
    price: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    date: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")

    __table_args__ = (
        CheckConstraint("price >= 0", name="ck_payments_price"),
        CheckConstraint(
            "status IN ('pending', 'paid', 'failed', 'refunded')", name="ck_payments_status"
        ),
    )


class AIResult(Base):
    """Dosya özetleri. Özet içeriğe bağlıdır; aynı içerikli dosyalar tek özeti paylaşır."""

    __tablename__ = "ai_results"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    file_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("files.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    result: Mapped[str | None] = mapped_column(Text)
    date: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    content_hash: Mapped[str | None] = mapped_column(String(64), index=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'processing', 'done', 'failed')", name="ck_ai_results_status"
        ),
    )


class FileText(Base):
    """Arama için dosyadan çıkarılan metin. [folded] aramaya uygun hali; [content] ile harf harf aynı uzunluktadır.

    [words] sade metindeki kelimeler (her biri bir kez). PostgreSQL'de bundan `search_vector` (tsvector) sütunu üretilir
    ve GIN dizinine konur (migration 0024); bu sütun yalnızca PostgreSQL'de vardır, modelde yoktur.
    """

    __tablename__ = "file_texts"

    file_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("files.id", ondelete="CASCADE"), primary_key=True
    )
    status: Mapped[str] = mapped_column(String(16))
    content: Mapped[str] = mapped_column(Text, default="", server_default="")
    folded: Mapped[str] = mapped_column(Text, default="", server_default="")
    words: Mapped[str] = mapped_column(Text, default="", server_default="")
    truncated: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    indexed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('indexed', 'empty', 'encrypted', 'unsupported', 'too_large', 'failed')",
            name="ck_file_texts_status",
        ),
    )


class FileVector(Base):
    """Görsel arama için dosyanın bir parçasının vektörü: resim, PDF sayfası, belgedeki resim ya da video karesi.

    [kind] parçanın türüdür (image, page, embedded, frame). Dosyada vektöre çevrilecek bir şey yoksa ya da dosya
    okunamadıysa [embedding] boş tek bir kayıt dosyanın durumunu tutar (empty, too_large, encrypted, unsupported,
    failed); böylece dosya yeniden denenmez. [position] PDF sayfası (1'den), belgedeki resmin sırası (1'den) ya da
    videodaki saniyedir. PostgreSQL'de [embedding] pgvector'ın `vector(768)` türündedir ve HNSW dizinindedir (migration
    0025); SQLite'ta (testler) JSON olarak saklanır.
    """

    __tablename__ = "file_vectors"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    file_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("files.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    position: Mapped[int | None] = mapped_column(Integer)
    embedding: Mapped[list[float] | None] = mapped_column(
        Vector(VECTOR_DIMENSIONS).with_variant(JSON(), "sqlite")
    )

    __table_args__ = (
        CheckConstraint(
            "kind IN ('image', 'page', 'embedded', 'frame', 'empty', 'too_large', 'encrypted', 'unsupported', 'failed')",
            name="ck_file_vectors_kind",
        ),
        Index(
            "ix_file_vectors_embedding",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )


_result_owner = aliased(File)
File.has_summary = column_property(
    exists()
    .where(
        AIResult.content_hash == File.content_hash,
        AIResult.status == "done",
        _result_owner.id == AIResult.file_id,
        _result_owner.user_id == File.user_id,
    )
    .correlate_except(AIResult, _result_owner)
)


class Share(Base):
    """Dosya paylaşımları."""

    __tablename__ = "shares"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    file_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("files.id", ondelete="CASCADE"), index=True
    )
    shared_by: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    shared_with: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    permission: Mapped[str] = mapped_column(String(8), default="view", server_default="view")

    __table_args__ = (
        CheckConstraint("permission IN ('view', 'edit')", name="ck_shares_permission"),
        CheckConstraint("shared_by <> shared_with", name="ck_shares_not_self"),
        UniqueConstraint("file_id", "shared_with", name="uq_shares_file_shared_with"),
    )
