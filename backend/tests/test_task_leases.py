from datetime import timedelta


def test_worker_only_reclaims_expired_leases(db):
    from app.models import BackgroundTask, now
    from app.workers.tasks import _claim, enqueue_task, run_task

    task = enqueue_task(db, None, "test", {})
    db.commit()
    first = _claim(("test",))
    assert first is not None
    assert _claim(("test",)) is None
    db.refresh(task)
    task.lease_until = now() - timedelta(seconds=1)
    db.commit()

    second = _claim(("test",))
    assert second is not None and second[0] == first[0] and second[1] != first[1]
    run_task(*first)
    db.expire_all()
    assert db.get(BackgroundTask, task.id).claim_token == second[1]
    run_task(*second)
    db.expire_all()
    assert task.status == "done"


def test_deletion_waits_for_worker_and_retries_file_cleanup(client, db, monkeypatch):
    from app.config import get_settings
    from app.routes import profile
    from app.workers.tasks import _claim, enqueue_task, run_task

    assert client.get("/api/status").status_code == 200
    enqueue_task(db, 1, "test", {})
    db.commit()
    claim = _claim(("test",))
    assert client.delete("/api/profile/data").status_code == 409
    run_task(*claim)

    folder = get_settings().storage_path / "uploads" / "1"
    folder.mkdir(parents=True)
    (folder / "old.txt").write_text("synthetic")
    remove = profile.shutil.rmtree

    def fail_once(path):
        if path == folder:
            raise PermissionError("file busy")
        remove(path)

    with monkeypatch.context() as patch:
        patch.setattr(profile.shutil, "rmtree", fail_once)
        assert client.delete("/api/profile/data").status_code == 503
        assert client.post("/api/consent", json={"llm_consent": True}).status_code == 409
    assert client.delete("/api/profile/data").status_code == 200
    assert not folder.exists()
