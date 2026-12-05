"""Resolve verified account identities and serialize job cards."""
from __future__ import annotations

from fastapi import Depends, HTTPException, Request
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import get_settings
from ..database import get_db
from ..models import AccountIdentity, Job, JobMatch, User
from ..security import _is_local_direct


def lock_account_write(db: Session, user_id: int) -> None:
    """Serialize writes with profile deletion before changing account-owned data."""
    count = db.execute(update(User).where(User.id == user_id, User.deleting_data.is_(False))
                       .values(deleting_data=False)).rowcount
    if not count:
        raise HTTPException(409, "Data deletion is in progress.")


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    identity = getattr(request.state, "identity", None)
    google_user_id = getattr(request.state, "google_user_id", None)
    user = db.get(User, google_user_id) if google_user_id else _resolve_user(request, db, identity)
    if user is None:
        raise HTTPException(401, "Sign in to DAR Careers")
    if user.deleting_data and request.url.path not in {"/api/status", "/api/profile", "/api/profile/data"}:
        raise HTTPException(409, "Finish deleting your data from the profile screen.")
    return user


def _resolve_user(request: Request, db: Session, identity: tuple[str, str] | None) -> User:
    if identity:
        return account_user(db, *identity)

    settings = get_settings()
    if settings.require_auth or settings.google_login or settings.cf_access_aud or not _is_local_direct(request):
        raise HTTPException(401, "Sign in to DAR Careers")
    uid = 1
    if settings.local_demo_identity and _is_local_direct(request):
        try:
            uid = int(request.headers.get("x-dar-user", "1"))
        except ValueError:
            raise HTTPException(400, "invalid user header")
        if not 1 <= uid <= 1_000_000:
            raise HTTPException(400, "invalid user")
        if db.query(AccountIdentity).filter_by(user_id=uid).first():
            raise HTTPException(404, "local account unavailable")
    user = db.get(User, uid)
    if user is None:
        user = User(id=uid)
        db.add(user)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            user = db.get(User, uid)
            if user is None:
                raise
    return user


def account_user(db: Session, issuer: str, subject: str) -> User:
    account = db.get(AccountIdentity, (issuer, subject))
    if account is None:
        try:
            with db.begin_nested():
                # Reserve the historical local account before allocating authenticated accounts.
                if db.get(User, 1) is None:
                    db.add(User(id=1))
                    db.flush()
                user = User()
                db.add(user)
                db.flush()
                account = AccountIdentity(issuer=issuer, subject=subject, user_id=user.id)
                db.add(account)
            db.commit()
        except IntegrityError:
            db.rollback()
            account = db.get(AccountIdentity, (issuer, subject))
            if account is None:
                raise
    return db.get(User, account.user_id)


def job_card(db: Session, job: Job, user_id: int, full: bool = False) -> dict:
    m = db.query(JobMatch).filter_by(user_id=user_id, job_id=job.id).one_or_none()
    salary = None
    if job.salary_disclosed:
        salary = {"min": job.salary_min, "max": job.salary_max, "currency": job.salary_currency, "period": job.salary_period}
    d = {
        "id": job.id, "title": job.title, "employer": job.employer_name, "employer_id": job.employer_id, "provider": job.provider,
        "location": job.location_raw, "workplace_type": job.workplace_type, "remote_eligibility": job.remote_eligibility,
        "office_days": job.office_days_per_week, "employment_type": job.employment_type, "salary": salary,
        "seniority": job.seniority, "source_url": job.source_url, "application_url": job.application_url,
        "published_at": job.published_at.isoformat() if job.published_at else None,
        "last_seen_at": job.last_seen_at.isoformat() if job.last_seen_at else None,
        "lifecycle": job.lifecycle, "active": job.active, "is_synthetic": job.is_synthetic,
        "role_family": (job.features or {}).get("role_family"), "on_call": job.on_call_required,
        "field_provenance": job.field_provenance,
        "match": None,
    }
    if m:
        d["match"] = {"score": m.score, "eligibility": m.eligibility, "explanation": m.explanation, "concerns": m.concerns,
                      "missing_info": m.missing_info, "uncertain": m.uncertain_fields, "breakdown": m.breakdown,
                      "semantic": m.semantic, "notes": [r["detail"] for r in (m.eligibility_reasons or []) if r.get("code") == "note"]}
    if full:
        d["description_html"] = job.description_html
        d["description_text"] = job.description_text
        d["also_seen_at"] = job.also_seen_at
    return d
