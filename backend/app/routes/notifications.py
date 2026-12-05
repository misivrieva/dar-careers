"""Per-account email consent settings."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from ..config import get_settings
from ..database import get_db
from ..models import NotificationSettings, User
from .deps import current_user

router = APIRouter(prefix="/api/notifications")


class PreferencesPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    weekly_digest: bool | None = None
    application_reminders: bool | None = None


def _preferences(settings: NotificationSettings | None) -> dict[str, bool]:
    return {
        "email_available": settings is not None and get_settings().notifications_enabled,
        "weekly_digest": bool(settings and settings.weekly_digest),
        "application_reminders": bool(settings and settings.application_reminders),
    }


@router.get("/settings")
def get_preferences(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return _preferences(db.get(NotificationSettings, user.id))


@router.patch("/settings")
def patch_preferences(body: PreferencesPatch, user: User = Depends(current_user), db: Session = Depends(get_db)):
    settings = db.get(NotificationSettings, user.id)
    changes = body.model_dump(exclude_none=True)
    if any(changes.values()) and not _preferences(settings)["email_available"]:
        raise HTTPException(409, "Email is unavailable for this account.")
    if settings:
        for name, value in changes.items():
            setattr(settings, name, value)
        db.commit()
    return _preferences(settings)
