from sqlalchemy import create_engine, inspect, text

from app.migrations import upgrade


def test_upgrade_existing_database_preserves_local_data(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY, display_name VARCHAR(120))")
        conn.exec_driver_sql("INSERT INTO users VALUES (1, 'Existing local account')")
        conn.exec_driver_sql("CREATE TABLE background_tasks (id INTEGER PRIMARY KEY, status VARCHAR(20))")
        conn.exec_driver_sql("INSERT INTO background_tasks VALUES (7, 'running')")
        conn.exec_driver_sql("CREATE TABLE applications (id INTEGER PRIMARY KEY, app_status VARCHAR(20))")
        conn.exec_driver_sql("INSERT INTO applications VALUES (9, 'not_applied')")

    upgrade(engine)
    upgrade(engine)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT id, display_name, deleting_data FROM users")).one() == (
            1, "Existing local account", False,
        )
        assert conn.execute(text("SELECT status, claim_token, lease_until FROM background_tasks")).one() == (
            "running", None, None,
        )
        assert conn.execute(text("SELECT version FROM dar_schema_migrations")).scalars().all() == [1, 2, 3]
        assert inspect(conn).has_table("account_identities")

        assert {"saved_jobs", "role_notes", "notification_settings"} <= set(inspect(conn).get_table_names())
        assert conn.execute(text("SELECT id, app_status, started_at FROM applications")).one() == (
            9, "not_applied", None,
        )
