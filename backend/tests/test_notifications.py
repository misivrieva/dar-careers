"""Offline tests for notification eligibility, delivery and tenant isolation."""
from datetime import datetime, timedelta

import pytest

from app.config import get_settings
from app.models import Application, BackgroundTask, Employer, Job, NotificationSettings, Swipe, User
from app.services import notifications
from app.workers import tasks

MONDAY = datetime(2026, 6, 8, 8, 0)


@pytest.fixture
def email_config(monkeypatch):
    config = get_settings()
    monkeypatch.setattr(config, "resend_api_key", "example")
    monkeypatch.setattr(config, "email_from", "DAR Careers <careers@example.com>")
    monkeypatch.setattr(config, "public_origin", "https://careers.example.com")
    monkeypatch.setattr(notifications, "now", lambda: MONDAY)


def _user(db, user_id, **prefs):
    db.add(User(id=user_id))
    db.flush()
    db.add(NotificationSettings(user_id=user_id, verified_email=f"user{user_id}@example.com", **prefs))


def _jobs(db, count):
    db.add(Employer(id="example", name="Employer", provider="greenhouse"))
    db.flush()
    jobs = [
        Job(external_id=f"job-{i}", provider="greenhouse", employer_id="example",
            employer_name="Employer", title=f"Role {i}")
        for i in range(count)
    ]
    db.add_all(jobs)
    db.flush()
    return jobs


def test_digest_max_five_is_tenant_scoped_and_weekly(db, email_config, monkeypatch):
    _user(db, 1, weekly_digest=True)
    _user(db, 2, weekly_digest=False)
    jobs = _jobs(db, 11)
    jobs[5].location_raw = "London"
    jobs[5].workplace_type = "hybrid"
    jobs[6].lifecycle = "closed"
    jobs[7].is_synthetic = True
    for i, job in enumerate(jobs[:10]):
        db.add(Swipe(user_id=1, job_id=job.id, decision="yes", idempotency_key=f"yes-{i}",
                     created_at=MONDAY - timedelta(minutes=20-i)))
    db.add(Swipe(user_id=2, job_id=jobs[10].id, decision="yes", idempotency_key="other"))
    db.add(Application(user_id=1, job_id=jobs[8].id, app_status="applied"))
    db.add(Application(user_id=1, job_id=jobs[9].id, app_status="withdrawn"))
    db.add(Application(user_id=2, job_id=jobs[5].id, app_status="applied"))
    db.commit()

    deliveries = []
    monkeypatch.setattr(notifications, "_send", lambda message, key: deliveries.append((message, key)))
    notifications.schedule_notifications(db, MONDAY)
    notifications.schedule_notifications(db, MONDAY + timedelta(minutes=1))
    assert tasks.drain(notifications.NOTIFICATION_KINDS) == 1
    assert len(deliveries) == 1
    message, key = deliveries[0]
    assert message["to"] == ["user1@example.com"]
    assert key == "weekly-digest-1-2026-06-08"
    assert "London · hybrid" in message["text"]
    for job in jobs[1:6]:
        assert f"/jobs?job={job.id}\n" in message["text"]
    for job in [jobs[0], *jobs[6:]]:
        assert f"{job.title} at" not in message["text"]
    notifications.schedule_notifications(db, MONDAY + timedelta(hours=4))
    assert tasks.drain(notifications.NOTIFICATION_KINDS) == 0


def test_digest_skips_empty_and_disabled_delivery(db, email_config, monkeypatch):
    _user(db, 1, weekly_digest=True)
    db.commit()
    notifications.schedule_notifications(db)
    assert db.query(BackgroundTask).count() == 0

    job, = _jobs(db, 1)
    db.add(Swipe(user_id=1, job_id=job.id, decision="yes", idempotency_key="only"))
    db.commit()
    notifications.schedule_notifications(db)
    prefs = db.get(NotificationSettings, 1)
    prefs.weekly_digest = False
    db.commit()

    monkeypatch.setattr(notifications, "_send", lambda *_: pytest.fail("Opt-out must prevent delivery"))
    assert tasks.drain(notifications.NOTIFICATION_KINDS) == 1


def test_reminder_only_after_three_days_and_once_per_application(db, email_config, monkeypatch):
    _user(db, 1, application_reminders=True)
    _user(db, 2, application_reminders=False)
    jobs = _jobs(db, 7)
    applications = [
        Application(user_id=1, job_id=job.id, app_status="in_progress",
                    started_at=MONDAY - notifications.REMINDER_DELAY)
        for job in jobs
    ]
    applications[1].app_status = "not_applied"
    applications[1].started_at = None
    applications[2].started_at = MONDAY - notifications.REMINDER_DELAY + timedelta(seconds=1)
    applications[6].user_id = 2
    db.add_all(applications)
    db.commit()

    deliveries = []
    monkeypatch.setattr(notifications, "_send", lambda message, key: deliveries.append((message, key)))
    notifications.schedule_notifications(db)
    assert db.query(BackgroundTask).count() == 4

    # Changes that happen after enqueue still prevent delivery.
    applications[3].app_status = "applied"
    applications[4].app_status = "withdrawn"
    jobs[5].lifecycle = "closed"
    db.commit()
    assert tasks.drain(notifications.NOTIFICATION_KINDS) == 4
    assert len(deliveries) == 1
    message, key = deliveries[0]
    assert message["to"] == ["user1@example.com"]
    assert f"/jobs?job={jobs[0].id}" in message["text"]
    assert key == f"application-reminder-1-{applications[0].id}"

    notifications.schedule_notifications(db)
    assert tasks.drain(notifications.NOTIFICATION_KINDS) == 0


def test_provider_retry_uses_the_same_key_and_message(db, email_config, monkeypatch):
    _user(db, 1, weekly_digest=True)
    job, = _jobs(db, 1)
    db.add(Swipe(user_id=1, job_id=job.id, decision="yes", idempotency_key="retry"))
    db.commit()
    notifications.schedule_notifications(db)

    attempts = []

    def send(message, key):
        attempts.append((message, key))
        if len(attempts) == 1:
            raise RuntimeError("provider temporarily unavailable")

    monkeypatch.setattr(notifications, "_send", send)
    assert tasks.drain(notifications.NOTIFICATION_KINDS) == 2
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert db.query(BackgroundTask).one().status == "done"


def test_digest_week_uses_london_time():
    assert notifications._digest_week(datetime(2026, 6, 8, 6, 59)) == "2026-06-01"
    assert notifications._digest_week(datetime(2026, 6, 8, 7, 0)) == "2026-06-08"
    assert notifications._digest_week(datetime(2026, 12, 7, 7, 59)) == "2026-11-30"
    assert notifications._digest_week(datetime(2026, 12, 7, 8, 0)) == "2026-12-07"


def test_preferences_require_verified_recipient_and_are_independent(client, db, email_config):
    path = "/api/notifications/settings"
    assert client.get(path).json() == {
        "weekly_digest": False, "application_reminders": False, "email_available": False,
    }
    assert client.patch(path, json={"weekly_digest": True}).status_code == 409
    notifications.record_verified_email(db, 1, "fixture@example.com")
    db.commit()
    response = client.patch(path, json={"weekly_digest": True})
    assert response.json() == {"weekly_digest": True, "application_reminders": False, "email_available": True}

    notifications.record_verified_email(db, 1, "new-fixture@example.com")
    db.commit()
    assert client.get(path).json() == {"weekly_digest": False, "application_reminders": False, "email_available": True}
    assert client.patch(path, json={"email": "someone@example.com"}).status_code == 422


def test_restart_reactivates_unsent_reminder_on_new_clock(db, email_config, monkeypatch):
    _user(db, 1, application_reminders=True)
    job, = _jobs(db, 1)
    app = Application(user_id=1, job_id=job.id, app_status="in_progress",
                      started_at=MONDAY - notifications.REMINDER_DELAY)
    db.add(app)
    db.commit()
    notifications.schedule_notifications(db)
    app.app_status = "withdrawn"
    db.commit()

    deliveries = []
    monkeypatch.setattr(notifications, "_send", lambda message, key: deliveries.append((message, key)))
    assert tasks.drain(notifications.NOTIFICATION_KINDS) == 1
    assert db.query(BackgroundTask).one().status == "cancelled"
    assert deliveries == []

    app.app_status = "in_progress"
    app.started_at = MONDAY
    db.commit()
    notifications.schedule_notifications(db)
    assert tasks.drain(notifications.NOTIFICATION_KINDS) == 0

    restart_due = MONDAY + notifications.REMINDER_DELAY
    monkeypatch.setattr(notifications, "now", lambda: restart_due)
    notifications.schedule_notifications(db)
    assert tasks.drain(notifications.NOTIFICATION_KINDS) == 1
    db.expire_all()
    assert db.query(BackgroundTask).one().status == "done"
    assert len(deliveries) == 1

    app.started_at = restart_due
    db.commit()
    monkeypatch.setattr(notifications, "now", lambda: restart_due + notifications.REMINDER_DELAY)
    notifications.schedule_notifications(db)
    assert tasks.drain(notifications.NOTIFICATION_KINDS) == 0
