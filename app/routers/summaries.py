"""AI Sonuçlarım sayfası: kullanıcının özetleri."""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app import ai_results
from app.auth import get_current_user
from app.db import get_db
from app.models import User
from app.schemas import FileOut, SummaryItemOut

router = APIRouter(prefix="/summaries", tags=["summaries"])


@router.get("", response_model=list[SummaryItemOut])
def list_summaries(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> list[SummaryItemOut]:
    """Tamamlanmış özetler, en yenisi önce."""
    return [
        SummaryItemOut(
            id=item.row.id,
            summary=item.row.result or "",
            truncated=ai_results.is_truncated(item.row.result),
            created_at=item.row.date,
            file=FileOut.model_validate(item.file),
        )
        for item in ai_results.list_summaries(db, user)
    ]
