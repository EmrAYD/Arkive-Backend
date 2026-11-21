"""Kullanıcının geçerli aboneliğini ve depolama sınırını bulur."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import SubscriptionPlan, User, UserSubscription

FREE_PLAN_NAME = "Free"
PLUS_PLAN_NAME = "Plus"
# subscription_plans tablosunda Free satırı yoksa (ör. tablo elle boşaltılmışsa) kullanılan yedek sınır.
FREE_FALLBACK_STORAGE_LIMIT = 100 * 1024**2  # 100 MB

# Dosya başına boyut sınırı. Toplam sınırın (subscription_plans.storage_limit) aksine veritabanında tutulmaz,
# yükleme başlarken kodda denetlenir. Listede olmayan plan Free gibi davranır.
MAX_FILE_SIZE_BY_PLAN = {
    "Free": 10 * 1024**2,  # 10 MB
    "Plus": 2 * 1024**3,  # 2 GB (toplam sınır: 20 GB, subscription_plans tablosunda)
}


def max_file_size(plan_name: str) -> int:
    return MAX_FILE_SIZE_BY_PLAN.get(plan_name, MAX_FILE_SIZE_BY_PLAN[FREE_PLAN_NAME])


# Yapay zeka özeti sınırları. Veritabanında tutulmaz, özet kaydedilirken kodda denetlenir. Listede olmayan plan Free gibi
# davranır.
#  - SUMMARY_LIMIT_BY_PLAN: en çok kaç dosyanın özeti olabilir (ai_results'taki tamamlanmış özetler); None: sınırsız.
#    Kullanıcı bir özeti silince (ya da kaynak dosyası kalıcı silinince) yeri boşalır.
#  - CLOUD_SUMMARY_PLANS: bulutta (sunucudaki yapay zekayla) özetleyebilen planlar; diğerleri yalnızca telefonda (cihazdaki
#    yapay zekayla) özetler ve özeti PUT /files/{id}/summary ile kaydeder.
SUMMARY_LIMIT_BY_PLAN: dict[str, int | None] = {
    "Free": 3,
    "Plus": None,
}
CLOUD_SUMMARY_PLANS = frozenset({PLUS_PLAN_NAME})

PLUS_REQUIRED_MESSAGE = (
    "Bulutta yapay zeka özeti Plus planına özeldir. Ücretsiz planda dosyalar yalnızca telefonda özetlenir."
)


def summary_limit(plan_name: str) -> int | None:
    return SUMMARY_LIMIT_BY_PLAN.get(plan_name, SUMMARY_LIMIT_BY_PLAN[FREE_PLAN_NAME])


def summary_limit_message(limit: int) -> str:
    return f"Ücretsiz planda en çok {limit} dosya özetlenebilir. Sınırsız özet için Plus'a geçin."


def cloud_summary_allowed(plan_name: str) -> bool:
    return plan_name in CLOUD_SUMMARY_PLANS


def current_plan(db: Session, user: User) -> tuple[str, int]:
    """(plan adı, toplam depolama sınırı - bayt) döner.

    Kural: kullanıcının şu an geçerli (durumu 'active' ve süresi dolmamış) aboneliği varsa o planı,
    yoksa Free planı kullanılır. Birden fazla geçerli abonelik varsa en yüksek sınırlı olan seçilir.
    Her kullanıcı için ayrıca "Free abonelik" satırı açmaya gerek kalmaz.
    """
    now = datetime.now(timezone.utc)
    paid = db.execute(
        select(SubscriptionPlan.name, SubscriptionPlan.storage_limit)
        .join(UserSubscription, UserSubscription.plan_id == SubscriptionPlan.id)
        .where(
            UserSubscription.user_id == user.id,
            UserSubscription.status == "active",
            or_(UserSubscription.end_date.is_(None), UserSubscription.end_date > now),
        )
        .order_by(SubscriptionPlan.storage_limit.desc())
        .limit(1)
    ).first()
    if paid is not None:
        return paid.name, paid.storage_limit

    free = db.execute(
        select(SubscriptionPlan.name, SubscriptionPlan.storage_limit).where(
            SubscriptionPlan.name == FREE_PLAN_NAME
        )
    ).first()
    if free is not None:
        return free.name, free.storage_limit

    return FREE_PLAN_NAME, FREE_FALLBACK_STORAGE_LIMIT


# Deneme aboneliğinin süresi (gün): Plus'a geçiş bir aylıktır, süre dolunca kullanıcı kendiliğinden Free'ye döner.
TEST_SUBSCRIPTION_DAYS = 30


def _active_subscriptions(db: Session, user: User, now: datetime) -> list[UserSubscription]:
    return list(
        db.scalars(
            select(UserSubscription).where(
                UserSubscription.user_id == user.id,
                UserSubscription.status == "active",
                or_(UserSubscription.end_date.is_(None), UserSubscription.end_date > now),
            )
        )
    )


def switch_plan(db: Session, user: User, plan_name: str) -> None:
    """DENEME İÇİN ödeme almadan planı değiştirir (bkz. settings.plan_switch_enabled).

    - Free: kullanıcının geçerli abonelikleri iptal edilir ("cancelled"); abonelik kalmayınca Free geçerlidir.
    - Başka plan (Plus): geçerli abonelikler iptal edilir ve bu plana [TEST_SUBSCRIPTION_DAYS] günlük yeni bir abonelik
      açılır. Zaten o plandaysa bir şey değişmez. Plan tabloda yoksa LookupError.
    Ödeme kaydı (payments) açılmaz: ortada gerçek bir ödeme yok.
    """
    now = datetime.now(timezone.utc)
    active = _active_subscriptions(db, user, now)
    if plan_name == FREE_PLAN_NAME:
        for sub in active:
            sub.status = "cancelled"
        db.commit()
        return
    plan = db.scalar(select(SubscriptionPlan).where(SubscriptionPlan.name == plan_name))
    if plan is None:
        raise LookupError(plan_name)
    if any(sub.plan_id == plan.id for sub in active):
        return
    for sub in active:
        sub.status = "cancelled"
    db.add(
        UserSubscription(
            user_id=user.id,
            plan_id=plan.id,
            status="active",
            start_date=now,
            end_date=now + timedelta(days=TEST_SUBSCRIPTION_DAYS),
        )
    )
    db.commit()
