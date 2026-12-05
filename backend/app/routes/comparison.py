"""Role comparison and candidate-owned notes."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..agents import memory
from ..database import get_db
from ..models import Job, RoleNote, User, now
from ..services import matching, role_notes
from .deps import current_user, job_card, lock_account_write

router = APIRouter(prefix="/api/jobs")
PREFERENCE_KEY = "role_comparison_preferences"


class NoteEdit(BaseModel):
    text: str = Field(max_length=12_000)
    expected_updated_at: str | None = None


class OrganiseRequest(BaseModel):
    expected_updated_at: str | None = None


class InterpretationEdit(role_notes.NoteSections):
    expected_updated_at: str | None = None


class RememberRequest(BaseModel):
    preference: role_notes.NoteItem


def _job(db: Session, job_id: int) -> Job:
    job = db.get(Job, job_id)
    if job is None:
        raise HTTPException(404, "Role not found.")
    return job


def _version(note: RoleNote | None) -> str | None:
    return note.updated_at.isoformat() if note else None


def _check_version(note: RoleNote | None, expected: str | None) -> None:
    if expected is not None and _version(note) != expected:
        raise HTTPException(409, "This note changed. Reload it before updating.")


def _note_payload(note: RoleNote | None, remembered: list[str]) -> dict:
    return {
        "text": note.text if note else "",
        "organised": note.organised if note else None,
        "updated_at": _version(note),
        "remembered_preferences": remembered,
    }


def _remembered(db: Session, user_id: int) -> list[str]:
    value = memory.get_soft_preferences(db, user_id).get(PREFERENCE_KEY)
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


@router.get("/compare")
def compare_jobs(left: Annotated[int, Query(gt=0)], right: Annotated[int | None, Query(gt=0)] = None,
                 user: User = Depends(current_user), db: Session = Depends(get_db)):
    if left == right:
        raise HTTPException(422, "Choose two different roles to compare.")
    preferences = memory.get_soft_preferences(db, user.id)
    remembered = _remembered(db, user.id)
    requirements = memory.get_requirements(db, user.id)
    roles = []
    for job_id in (left,) if right is None else (left, right):
        job = _job(db, job_id)
        note = db.get(RoleNote, (user.id, job_id))
        eligibility = matching.evaluate_eligibility(matching.job_view(job), requirements)
        roles.append({
            **job_card(db, job, user.id, full=True),
            "note": _note_payload(note, remembered),
            "comparison_eligibility": {
                "status": eligibility.status, "violations": eligibility.violations, "uncertain": eligibility.uncertain,
            },
        })
    return {"roles": roles, "requirements": requirements, "preferences": preferences}


@router.get("/{job_id}/notes")
def read_note(job_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    _job(db, job_id)
    return _note_payload(db.get(RoleNote, (user.id, job_id)), _remembered(db, user.id))


@router.put("/{job_id}/notes")
def save_note(job_id: int, body: NoteEdit, user: User = Depends(current_user), db: Session = Depends(get_db)):
    lock_account_write(db, user.id)
    _job(db, job_id)
    note = db.get(RoleNote, (user.id, job_id))
    _check_version(note, body.expected_updated_at)
    if note is None:
        note = RoleNote(user_id=user.id, job_id=job_id, text=body.text, updated_at=now())
        db.add(note)
    elif body.text != note.text:
        note.text = body.text
        note.organised = None
        note.updated_at = now()
    db.commit()
    return _note_payload(note, _remembered(db, user.id))


@router.post("/{job_id}/notes/organise")
def organise_note(job_id: int, body: OrganiseRequest | None = None,
                  user: User = Depends(current_user), db: Session = Depends(get_db)):
    job = _job(db, job_id)
    uid = user.id
    note = db.get(RoleNote, (uid, job_id))
    if note is None or not note.text.strip():
        raise HTTPException(422, "Save a note before organising it.")
    _check_version(note, body.expected_updated_at if body else None)

    text, version, title, consent = note.text, _version(note), job.title, user.llm_consent
    # Release the read transaction before the external request.
    db.rollback()
    result = role_notes.organise(text, title, consent=consent)

    lock_account_write(db, uid)
    current = db.get(RoleNote, (uid, job_id), populate_existing=True)
    _check_version(current, version)
    current.organised = result.model_dump()
    current.updated_at = now()
    db.commit()
    return _note_payload(current, _remembered(db, uid))


@router.put("/{job_id}/notes/organised")
def edit_organised_note(job_id: int, body: InterpretationEdit,
                        user: User = Depends(current_user), db: Session = Depends(get_db)):
    lock_account_write(db, user.id)
    note = db.get(RoleNote, (user.id, job_id))
    if note is None or note.organised is None:
        raise HTTPException(404, "Organise a note before editing its interpretation.")
    _check_version(note, body.expected_updated_at)
    note.organised = role_notes.OrganisedNote(
        **body.model_dump(exclude={"expected_updated_at"}), method="edited",
    ).model_dump()
    note.updated_at = now()
    db.commit()
    return _note_payload(note, _remembered(db, user.id))


@router.post("/{job_id}/notes/remember")
def remember_preference(job_id: int, body: RememberRequest,
                        user: User = Depends(current_user), db: Session = Depends(get_db)):
    lock_account_write(db, user.id)
    note = db.get(RoleNote, (user.id, job_id))
    if note is None or note.organised is None or body.preference not in note.organised["possible_preferences"]:
        raise HTTPException(422, "Choose a suggested preference from this role's current interpretation.")

    remembered = _remembered(db, user.id)
    if body.preference not in remembered:
        remembered = [*remembered, body.preference]
        memory.set_soft_preference(db, user.id, PREFERENCE_KEY, remembered, source="confirmed role note")
    db.commit()
    return {"remembered_preferences": remembered}


@router.post("/compare/forget")
def forget_preference(body: RememberRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    lock_account_write(db, user.id)
    remembered = _remembered(db, user.id)
    if body.preference in remembered:
        remembered = [item for item in remembered if item != body.preference]
        memory.set_soft_preference(db, user.id, PREFERENCE_KEY, remembered, source="confirmed role note")
    db.commit()
    return {"remembered_preferences": remembered}
