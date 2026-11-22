import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app import trash as trash_logic
from app.db import get_db
from app.models import Folder, FolderLocation, User
from app.schemas import FolderCreate, FolderOut, FolderUpdate

router = APIRouter(prefix="/folders", tags=["folders"])


def get_owned_folder(db: Session, user: User, folder_id: uuid.UUID) -> Folder:
    """Klasörü döner; başkasınınki için 404."""
    folder = db.scalar(
        select(Folder).where(
            Folder.id == folder_id, Folder.user_id == user.id, Folder.deleted_at.is_(None)
        )
    )
    if folder is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Klasör bulunamadı")
    return folder


def _name_taken(
    db: Session,
    user_id: uuid.UUID,
    parent_id: uuid.UUID | None,
    location: str,
    name: str,
    exclude_id: uuid.UUID | None = None,
) -> bool:
    """Aynı yerde aynı adlı klasör var mı; büyük/küçük harf fark etmez."""
    query = select(func.count()).select_from(Folder).where(
        Folder.user_id == user_id,
        Folder.deleted_at.is_(None),
        func.lower(Folder.name) == name.lower(),
    )
    if parent_id is None:
        query = query.where(Folder.parent_id.is_(None), Folder.location == location)
    else:
        query = query.where(Folder.parent_id == parent_id)
    if exclude_id is not None:
        query = query.where(Folder.id != exclude_id)
    return db.scalar(query) > 0


_DUPLICATE_NAME = "Bu konumda aynı adlı bir klasör zaten var"


@router.post("", response_model=FolderOut, status_code=status.HTTP_201_CREATED)
def create_folder(
    body: FolderCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Folder:
    """Yeni klasör oluşturur."""
    if body.parent_id is not None:
        parent = get_owned_folder(db, user, body.parent_id)
        if body.location is not None and body.location.value != parent.location:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Alt klasörün konumu üst klasörünün konumuyla aynı olmalı",
            )
        location = parent.location
    else:
        location = (body.location or FolderLocation.home).value

    if _name_taken(db, user.id, body.parent_id, location, body.name):
        raise HTTPException(status.HTTP_409_CONFLICT, _DUPLICATE_NAME)

    folder = Folder(
        user_id=user.id,
        parent_id=body.parent_id,
        name=body.name,
        location=location,
        color=body.color,
        emoji=body.emoji,
        favorite=body.favorite,
    )
    db.add(folder)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, _DUPLICATE_NAME)
    return folder


@router.get("", response_model=list[FolderOut])
def list_folders(
    parent_id: uuid.UUID | None = Query(
        default=None, description="Verilirse bu klasörün alt klasörleri listelenir"
    ),
    location: FolderLocation = Query(
        default=FolderLocation.home,
        description="parent_id verilmediğinde: hangi sayfanın kök klasörleri",
    ),
    favorite: bool = Query(
        default=False,
        description="true ise derinliğinden bağımsız TÜM favori klasörler listelenir (diğer filtreler yok sayılır)",
    ),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[Folder]:
    """Bir seviyedeki klasörler ya da tüm favoriler."""
    query = select(Folder).where(Folder.user_id == user.id, Folder.deleted_at.is_(None))
    if favorite:
        query = query.where(Folder.favorite.is_(True))
    elif parent_id is not None:
        get_owned_folder(db, user, parent_id)
        query = query.where(Folder.parent_id == parent_id)
    else:
        query = query.where(Folder.parent_id.is_(None), Folder.location == location.value)
    return list(db.scalars(query.order_by(func.lower(Folder.name))))


@router.get("/{folder_id}", response_model=FolderOut)
def get_folder(
    folder_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Folder:
    return get_owned_folder(db, user, folder_id)


@router.patch("/{folder_id}", response_model=FolderOut)
def update_folder(
    folder_id: uuid.UUID,
    body: FolderUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Folder:
    """Klasörün adını, rengini, favori durumunu ya da yerini günceller."""
    folder = get_owned_folder(db, user, folder_id)
    sent = body.model_fields_set

    new_name = body.name if "name" in sent else folder.name
    new_parent_id = body.parent_id if "parent_id" in sent else folder.parent_id
    moving = "parent_id" in sent and new_parent_id != folder.parent_id

    if moving:
        if new_parent_id is not None:
            target = get_owned_folder(db, user, new_parent_id)
            cursor: Folder | None = target
            while cursor is not None:
                if cursor.id == folder.id:
                    raise HTTPException(
                        status.HTTP_400_BAD_REQUEST,
                        "Klasör kendi içine taşınamaz",
                    )
                cursor = (
                    db.get(Folder, cursor.parent_id) if cursor.parent_id is not None else None
                )

    if new_name != folder.name or moving:
        if _name_taken(
            db, user.id, new_parent_id, folder.location, new_name, exclude_id=folder.id
        ):
            raise HTTPException(status.HTTP_409_CONFLICT, _DUPLICATE_NAME)
        folder.name = new_name
        folder.parent_id = new_parent_id
    if "color" in sent:
        folder.color = body.color
    if "emoji" in sent:
        folder.emoji = body.emoji
    if "favorite" in sent:
        folder.favorite = body.favorite

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, _DUPLICATE_NAME)
    return folder


@router.delete("/{folder_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_folder(
    folder_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """Klasörü içindekilerle birlikte çöp kutusuna atar."""
    folder = get_owned_folder(db, user, folder_id)
    trash_logic.trash_folder(db, folder)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
