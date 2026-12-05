"""Durable background tasks stored in SQLite, executed by an in-process worker thread.

- Tasks survive restarts: anything left 'running' at startup is re-queued (interrupted work is retried).
- Idempotency keys prevent duplicate tasks.
- Discovery runs and application generation execute on separate threads so neither blocks the other.
"""
from __future__ import annotations

import logging
import threading
from time import monotonic
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..config import get_settings
from ..database import SessionLocal
from ..models import BackgroundTask, User, now
from ..services.notifications import NOTIFICATION_KINDS, deliver_notification, schedule_notifications

log = logging.getLogger("dar.worker")
MAX_TASK_ATTEMPTS = 3


def enqueue_task(db: Session, user_id: int | None, kind: str, payload: dict, idem: str | None = None) -> BackgroundTask:
    if idem:
        existing = db.query(BackgroundTask).filter_by(idempotency_key=idem).one_or_none()
        if existing:
            return existing
    t = BackgroundTask(user_id=user_id, kind=kind, payload=payload, status="queued", idempotency_key=idem)
    try:
        with db.begin_nested():
            db.add(t)
            db.flush()
    except IntegrityError:
        if not idem:
            raise
        return db.query(BackgroundTask).filter_by(idempotency_key=idem).one()
    return t


def _deadline():
    return now() + timedelta(seconds=get_settings().worker_lease_s)


def _claim(kinds: tuple[str, ...]) -> tuple[int, str] | None:
    with SessionLocal() as db:
        claimable = (
            BackgroundTask.kind.in_(kinds),
            or_(
                BackgroundTask.status == "queued",
                (BackgroundTask.status == "running")
                & or_(BackgroundTask.lease_until.is_(None), BackgroundTask.lease_until < now()),
            ),
            or_(BackgroundTask.user_id.is_(None), BackgroundTask.user_id.in_(
                select(User.id).where(User.deleting_data.is_(False))
            )),
        )
        candidate = select(BackgroundTask.id).where(*claimable).order_by(BackgroundTask.id).limit(1).scalar_subquery()
        token = uuid4().hex
        task_id = db.execute(
            update(BackgroundTask).where(BackgroundTask.id == candidate, *claimable)
            .values(status="running", attempts=BackgroundTask.attempts + 1, claim_token=token, lease_until=_deadline())
            .returning(BackgroundTask.id)
        ).scalar_one_or_none()
        db.commit()
        return (task_id, token) if task_id is not None else None


def _renew(task_id: int, token: str, stop: threading.Event) -> None:
    interval = get_settings().worker_lease_s / 3
    while not stop.wait(interval):
        try:
            with SessionLocal() as db:
                renewed = db.execute(update(BackgroundTask).where(
                    BackgroundTask.id == task_id, BackgroundTask.claim_token == token,
                    BackgroundTask.status == "running",
                ).values(lease_until=_deadline())).rowcount
                db.commit()
                if not renewed:
                    return
        except Exception:
            log.exception("could not renew task %s", task_id)


def run_task(task_id: int, token: str) -> None:
    stop = threading.Event()
    heartbeat = threading.Thread(target=_renew, args=(task_id, token, stop), daemon=True)
    heartbeat.start()
    try:
        with SessionLocal() as db:
            try:
                t = db.get(BackgroundTask, task_id)
                if t is None or t.claim_token != token or t.status != "running":
                    return
                finished_status = "done"
                if t.kind == "generate_application":
                    from ..services.applications import generate

                    generate(db, t.payload["application_id"], task_id=task_id, claim_token=token)
                elif t.kind == "discovery":
                    from ..agents.orchestrator import run_discovery

                    run_discovery(db, t.user_id, t.payload.get("trigger", "more_jobs_requested"), t.payload.get("session_id"))
                elif t.kind == "refresh":
                    from ..services.catalogue import refresh_boards
                    from ..services.discovery import rank_employers

                    refresh_boards(db, [e.id for e in rank_employers(db, t.user_id, get_settings().agent_max_boards)])
                elif t.kind in NOTIFICATION_KINDS and not deliver_notification(db, t):
                    finished_status = "cancelled"
                result = db.execute(update(BackgroundTask).where(
                    BackgroundTask.id == task_id, BackgroundTask.claim_token == token,
                ).values(status=finished_status, error=None, claim_token=None, lease_until=None))
                if result.rowcount:
                    db.commit()
                else:
                    db.rollback()
            except Exception as e:
                db.rollback()
                log.exception("task %s failed", task_id)
                t = db.get(BackgroundTask, task_id)
                if t is None or t.claim_token != token:
                    return
                t.error = f"{type(e).__name__}: {str(e)[:500]}"
                t.status = "queued" if t.attempts < MAX_TASK_ATTEMPTS else "failed"
                t.claim_token = t.lease_until = None
                if t.kind == "generate_application":
                    from ..models import Application

                    app = db.get(Application, t.payload["application_id"])
                    if app and app.prep_status == "generating":
                        app.prep_status = "failed" if t.status == "failed" else "pending"
                        app.error = t.error
                db.commit()
                stop.wait(1)
    finally:
        stop.set()
        heartbeat.join()


class Worker:
    def __init__(self):
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        self._stop.clear()
        for name, kinds in (("apps", ("generate_application",)), ("agent", ("discovery", "refresh"))):
            th = threading.Thread(target=self._loop, args=(kinds,), name=f"dar-worker-{name}", daemon=True)
            th.start()
            self._threads.append(th)
        if get_settings().notifications_enabled:
            th = threading.Thread(target=self._notification_loop, name="dar-worker-email", daemon=True)
            th.start()
            self._threads.append(th)

    def _notification_loop(self) -> None:
        next_scan = 0.0
        while not self._stop.is_set():
            try:
                if monotonic() >= next_scan:
                    next_scan = monotonic() + 60
                    with SessionLocal() as db:
                        schedule_notifications(db)
                claim = _claim(NOTIFICATION_KINDS)
                if claim:
                    run_task(*claim)
            except Exception:
                log.exception("email worker iteration failed")
            self._stop.wait(get_settings().worker_poll_s)

    def stop(self) -> None:
        self._stop.set()

    def _loop(self, kinds: tuple[str, ...]) -> None:
        poll = get_settings().worker_poll_s
        while not self._stop.is_set():
            try:
                claim = _claim(kinds)
            except Exception:
                log.exception("claim failed")
                claim = None
            if claim is None:
                self._stop.wait(poll)
                continue
            try:
                run_task(*claim)
            except Exception:
                log.exception("could not finalize task %s", claim[0])


def drain(kinds: tuple[str, ...] = ("generate_application", "discovery", "refresh"), max_tasks: int = 50) -> int:
    """Synchronously run queued tasks (tests and CLI)."""
    n = 0
    while n < max_tasks:
        claim = _claim(kinds)
        if claim is None:
            break
        run_task(*claim)
        n += 1
    return n


def main() -> None:
    from ..database import init_engine

    init_engine()
    worker = Worker()
    worker.start()
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        worker.stop()
        for thread in worker._threads:
            thread.join()


if __name__ == "__main__":
    main()
