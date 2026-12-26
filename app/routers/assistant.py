"""Asistan: uygulamadaki sohbet ekranının dosya soruları (son yüklenenler, PDF'ler, resimler, özetlenmiş belgeler...)
ve görsel arama ("köpek olan fotoğraflar").

Soruyu uygulama çözümler; bu uçlar yalnızca yapılandırılmış sorguyu çalıştırır. Hiçbir şey dışarı gönderilmez.
"""
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app import assistant, visual_search
from app.auth import get_current_user
from app.db import get_db
from app.models import User
from app.schemas import (
    AssistantFileOut,
    AssistantFilesOut,
    AssistantVisualFileOut,
    AssistantVisualOut,
    FileOut,
    VisualMatchOut,
)
from app.storage import Storage, get_optional_storage

router = APIRouter(prefix="/assistant", tags=["assistant"])


@router.get("/files", response_model=AssistantFilesOut)
def assistant_files(
    kind: list[assistant.Kind] = Query(default=[], description="Türler (birden çok olabilir); document bütün belge türleri"),
    has_summary: bool | None = Query(default=None, description="true: özeti olanlar, false: olmayanlar"),
    favorite: bool | None = Query(default=None),
    since: datetime | None = Query(default=None, description="Bu andan (dahil) sonra yüklenenler"),
    until: datetime | None = Query(default=None, description="Bu andan önce yüklenenler"),
    q: str | None = Query(default=None, max_length=200, description="Adında ya da içinde bu kelimeler geçenler"),
    sort: assistant.Sort = Query(default="newest"),
    limit: int = Query(default=10, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AssistantFilesOut:
    """Sorguya uyan hazır dosyalar (çöptekiler hariç): sayısı, toplam boyutu ve sıralanmış ilk [limit] tanesi."""
    found = assistant.find_files(db, user, assistant.FileQuery(
        kinds=list(kind), has_summary=has_summary, favorite=favorite, since=since, until=until, text=q,
        sort=sort, limit=limit,
    ))
    path_of = assistant.folder_paths(db, user)
    return AssistantFilesOut(
        total=found.total,
        total_size=found.total_size,
        files=[AssistantFileOut(file=FileOut.model_validate(f), path=path_of(f.folder_id)) for f in found.files],
    )


@router.get("/visual", response_model=AssistantVisualOut)
def assistant_visual(
    q: str = Query(min_length=1, max_length=200, description="Görselde aranan şey, ör. köpek"),
    kind: list[assistant.Kind] = Query(default=[], description="Türler (birden çok olabilir); document bütün belge türleri"),
    has_summary: bool | None = Query(default=None),
    favorite: bool | None = Query(default=None),
    since: datetime | None = Query(default=None),
    until: datetime | None = Query(default=None),
    limit: int = Query(default=10, ge=1, le=50),
    verify: bool = Query(default=True, description="İlk adaylar görsel okuyabilen modele sorulsun mu"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    storage: Storage | None = Depends(get_optional_storage),
) -> AssistantVisualOut:
    """Görselleri sorguya en çok benzeyen dosyalar, her dosyanın en benzer parçasıyla (resim, PDF sayfası, belgedeki
    resim, video karesi). Doğrulama açıksa modelin "yok" dediği adaylar çıkarılır. Görsel arama kapalıysa 503."""
    filters = assistant.FileQuery(
        kinds=list(kind), has_summary=has_summary, favorite=favorite, since=since, until=until,
    )
    try:
        found = visual_search.search(db, user, q.strip(), filters, limit, storage=storage, verify=verify)
    except visual_search.VisualSearchUnavailable as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, e.message) from e
    path_of = assistant.folder_paths(db, user)
    return AssistantVisualOut(
        files=[
            AssistantVisualFileOut(
                file=FileOut.model_validate(h.file),
                path=path_of(h.file.folder_id),
                match=VisualMatchOut(kind=h.kind, position=h.position, score=round(h.score, 4), verified=h.verified),
            )
            for h in found.hits
        ],
        checked=found.checked,
        rejected=found.rejected,
        pending=found.pending,
    )
