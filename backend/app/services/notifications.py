"""Schedule and deliver opt-in email through the existing durable task queue."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import String, and_, cast, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import get_settings
from ..models import Application, BackgroundTask, Job, NotificationSettings, Swipe, User, now

WEEKLY_DIGEST = "weekly_digest"
APPLICATION_REMINDER = "application_reminder"
NOTIFICATION_KINDS = (WEEKLY_DIGEST, APPLICATION_REMINDER)
DIGEST_LIMIT = 5
REMINDER_DELAY = timedelta(days=3)
# Resend retains idempotency keys for 24 hours. Leave room for clock drift.
RETRY_WINDOW = timedelta(hours=23)
UK = ZoneInfo("Europe/London")


def record_verified_email(db: Session, user_id: int, email: object) -> None:
    """Use only the verified Google claim. A new address needs fresh consent."""
    if not isinstance(email, str) or not 3 <= len(email) <= 254 or email.count("@") != 1:
        return
    if any(char.isspace() or char in '<>,;:' for char in email):
        return
    local, domain = email.split("@")
    if not local or "." not in domain:
        return
    settings = db.get(NotificationSettings, user_id)
    if settings is None:
        try:
            with db.begin_nested():
                db.add(NotificationSettings(user_id=user_id, verified_email=email))
                db.flush()
            return
        except IntegrityError:
            settings = db.get(NotificationSettings, user_id)
            if settings is None:
                raise
    if settings.verified_email != email:
        settings.verified_email = email
        settings.weekly_digest = False
        settings.application_reminders = False


def _digest_week(current: datetime) -> str:
    """Latest Monday at 08:00 London time, including BST."""
    local = current.replace(tzinfo=timezone.utc).astimezone(UK)
    monday = local.date() - timedelta(days=local.weekday())
    if local.weekday() == 0 and local.time() < time(8):
        monday -= timedelta(days=7)
    return monday.isoformat()


def _digest_jobs(db: Session, user_id: int) -> list[Job]:
    decisions = (
        select(Swipe.job_id, func.max(Swipe.id).label("latest_id"))
        .where(Swipe.user_id == user_id, Swipe.undone.is_(False), Swipe.superseded.is_(False))
        .group_by(Swipe.job_id).subquery()
    )
    return list(db.scalars(
        select(Job).join(decisions, Job.id == decisions.c.job_id)
        .join(Swipe, Swipe.id == decisions.c.latest_id)
        .outerjoin(Application, and_(Application.job_id == Job.id, Application.user_id == user_id))
        .where(
            Swipe.decision == "yes",
            Job.active.is_(True),
            Job.lifecycle == "open",
            Job.is_synthetic.is_(False),
            or_(Application.id.is_(None), Application.app_status.in_(("not_applied", "in_progress"))),
        )
        .order_by(Swipe.created_at.desc(), Swipe.id.desc()).limit(DIGEST_LIMIT)
    ))


def _reminders(user_id: int, current: datetime):
    return (
        select(Application.id, Job)
        .join(Job, Job.id == Application.job_id)
        .where(
            Application.user_id == user_id,
            Application.app_status == "in_progress",
            Application.started_at <= current - REMINDER_DELAY,
            Job.active.is_(True),
            Job.lifecycle == "open",
            Job.is_synthetic.is_(False),
        )
    )


def _queue_notification(db: Session, user_id: int, kind: str, payload: dict, key: str) -> None:
    from ..workers.tasks import enqueue_task

    # A task cancelled before its first delivery attempt can be reactivated
    # if the same application becomes eligible again on a new three-day clock.
    restored = db.execute(
        update(BackgroundTask).where(BackgroundTask.idempotency_key == key, BackgroundTask.status == "cancelled")
        .values(status="queued", attempts=0, payload=payload, error=None)
    )
    if not restored.rowcount:
        enqueue_task(db, user_id, kind, payload, idem=key)


def schedule_notifications(db: Session, current: datetime | None = None) -> None:
    if not get_settings().notifications_enabled:
        return
    current = current or now()
    week = _digest_week(current)
    recipients = db.scalars(
        select(NotificationSettings).join(User, NotificationSettings.user_id == User.id)
        .where(User.deleting_data.is_(False),
               or_(NotificationSettings.weekly_digest.is_(True), NotificationSettings.application_reminders.is_(True)))
    ).all()
    for prefs in recipients:
        user_id = prefs.user_id
        if prefs.weekly_digest:
            digest_key = f"weekly-digest-{user_id}-{week}"
            scheduled = db.scalar(select(BackgroundTask.id).where(
                BackgroundTask.idempotency_key == digest_key, BackgroundTask.status != "cancelled",
            ))
            if scheduled is None and _digest_jobs(db, user_id):
                _queue_notification(db, user_id, WEEKLY_DIGEST, {"week": week}, digest_key)
        if prefs.application_reminders:
            sent_or_queued = select(BackgroundTask.idempotency_key).where(
                BackgroundTask.user_id == user_id, BackgroundTask.kind == APPLICATION_REMINDER,
                BackgroundTask.status != "cancelled", BackgroundTask.idempotency_key.is_not(None),
            )
            reminder_key = f"application-reminder-{user_id}-" + cast(Application.id, String)
            eligible = _reminders(user_id, current).where(reminder_key.not_in(sent_or_queued))
            for application_id, _ in db.execute(eligible):
                _queue_notification(db, user_id, APPLICATION_REMINDER, {"application_id": application_id},
                                    f"application-reminder-{user_id}-{application_id}")
    db.commit()


def _message(db: Session, task: BackgroundTask, current: datetime) -> dict | None:
    config = get_settings()
    prefs = db.get(NotificationSettings, task.user_id)
    if not config.notifications_enabled or not prefs:
        return None

    if task.kind == WEEKLY_DIGEST:
        if not prefs.weekly_digest or task.payload["week"] != _digest_week(current):
            return None
        jobs = _digest_jobs(db, task.user_id)
        if not jobs:
            return None
        subject = "Your DAR Careers weekly shortlist"
        intro = "You said yes to these roles and haven't marked them as applied."
    else:
        if not prefs.application_reminders:
            return None
        row = db.execute(
            _reminders(task.user_id, current).where(Application.id == task.payload["application_id"])
        ).one_or_none()
        if row is None:
            return None
        jobs = [row[1]]
        subject = "A reminder about your DAR application"
        intro = "It's been three days since you started this application. You can pick it up in DAR when you're ready."

    items = []
    for job in jobs:
        location = " ".join((job.location_raw or "").split())
        details = [detail for detail in (location, job.workplace_type) if detail]
        lines = [f"{job.title} at {job.employer_name}"]
        if details:
            lines.append(" · ".join(details))
        lines.append(f"{config.public_origin}/jobs?job={job.id}")
        items.append("\n".join(lines))
    footer = f"Manage your DAR email preferences: {config.public_origin}/preferences"
    return {"from": config.email_from, "to": [prefs.verified_email], "subject": subject,
            "text": "\n\n".join([intro, *items, footer])}


def _send(message: dict, key: str) -> None:
    config = get_settings()
    try:
        response = httpx.post("https://api.resend.com/emails", json=message, headers={
            "Authorization": f"Bearer {config.resend_api_key}", "Idempotency-Key": key,
        }, timeout=10.0)
    except httpx.RequestError as exc:
        # Keep email addresses, payloads and provider responses out of task errors.
        raise RuntimeError("Email provider could not be reached") from exc
    if not response.is_success:
        raise RuntimeError(f"Email provider returned HTTP {response.status_code}")


def deliver_notification(db: Session, task: BackgroundTask, current: datetime | None = None) -> bool:
    """Return whether a delivery was attempted. Keep attempted tasks permanently deduplicated."""
    current = current or now()
    first_attempt = task.payload.get("first_attempt")
    if task.user_id is None or not task.idempotency_key:
        return bool(first_attempt)
    message = _message(db, task, current)
    if message is None:
        return bool(first_attempt)
    fingerprint = hashlib.sha256(json.dumps(message, sort_keys=True).encode()).hexdigest()
    if first_attempt:
        if datetime.fromisoformat(first_attempt) + RETRY_WINDOW <= current:
            return True
        # The provider requires identical bodies for retries with the same key.
        if task.payload["fingerprint"] != fingerprint:
            return True
    else:
        task.payload = {**task.payload, "first_attempt": current.isoformat(), "fingerprint": fingerprint}
        db.commit()

    _send(message, task.idempotency_key)
    return True
