from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.config import settings
from app.db import get_db
from app.models import User
from app import ai_results
from app.plans import cloud_summary_allowed, current_plan, max_file_size, summary_limit, switch_plan
from app.schemas import MeOut, MeUpdate, PlanChange, UserOut

router = APIRouter(tags=["me"])


def _me_out(db: Session, user: User) -> MeOut:
    plan_name, storage_limit = current_plan(db, user)
    return MeOut(
        **UserOut.model_validate(user).model_dump(),
        plan_name=plan_name,
        storage_limit=storage_limit,
        max_file_size=max_file_size(plan_name),
        trash_retention_days=user.trash_retention_days,
        summary_count=ai_results.count_summaries(db, user),
        summary_limit=summary_limit(plan_name),
        cloud_summary=cloud_summary_allowed(plan_name),
    )


@router.get("/me", response_model=MeOut)
def read_me(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> MeOut:
    """Giriş yapmış kullanıcının profili ve depolama durumu. İlk çağrıda kullanıcı veritabanına eklenir."""
    return _me_out(db, user)


@router.patch("/me", response_model=MeOut)
def update_me(
    body: MeUpdate, user: User = Depends(get_current_user), db: Session = Depends(get_db)
) -> MeOut:
    """Kullanıcı ayarlarını günceller. Çöp kutusu süresi kısaltılırsa, süresi dolan öğeler bir sonraki
    temizlikte (en geç bir saat içinde ya da çöp kutusu açılınca) kalıcı silinir."""
    if body.trash_retention_days is not None:
        user.trash_retention_days = body.trash_retention_days
    db.commit()
    return _me_out(db, user)


@router.post("/me/plan", response_model=MeOut)
def change_plan(
    body: PlanChange, user: User = Depends(get_current_user), db: Session = Depends(get_db)
) -> MeOut:
    """DENEME İÇİN: ödeme almadan planı değiştirir (Plus'a geç / Free'ye dön). Plus aboneliği 30 günlüktür.
    Ayar kapalıysa (PLAN_SWITCH_ENABLED=false) 403; plan tabloda tanımlı değilse 404.

    Free'ye dönen kullanıcının dosyaları silinmez; kullanım yeni sınırı aşıyorsa yer açana kadar dosya yükleyemez."""
    if not settings.plan_switch_enabled:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Plan değiştirme kapalı.")
    try:
        switch_plan(db, user, body.plan)
    except LookupError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{body.plan} planı tanımlı değil.")
    return _me_out(db, user)
