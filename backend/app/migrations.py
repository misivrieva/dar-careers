"""Versioned upgrades for databases created before migration tracking."""
from sqlalchemy import inspect, text

from .models import AccountIdentity, LoginSession, NotificationSettings, RoleNote, SavedJob


def upgrade(engine) -> None:
    with engine.begin() as conn:
        if engine.dialect.name == "sqlite":
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        elif engine.dialect.name == "postgresql":
            conn.exec_driver_sql("SELECT pg_advisory_xact_lock(104217)")
        conn.exec_driver_sql("CREATE TABLE IF NOT EXISTS dar_schema_migrations (version INTEGER PRIMARY KEY)")
        versions = set(conn.execute(text("SELECT version FROM dar_schema_migrations")).scalars())
        if 1 not in versions:
            schema = inspect(conn)
            upgrades = {
                "users": {"deleting_data": "BOOLEAN NOT NULL DEFAULT FALSE"},
                "background_tasks": {"claim_token": "VARCHAR(32)", "lease_until": "TIMESTAMP"},
            }
            for table, columns in upgrades.items():
                if schema.has_table(table):
                    existing = {column["name"] for column in schema.get_columns(table)}
                    for name, definition in columns.items():
                        if name not in existing:
                            conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
            AccountIdentity.metadata.create_all(conn)
            conn.exec_driver_sql("INSERT INTO dar_schema_migrations (version) VALUES (1)")
        if 2 not in versions:
            LoginSession.__table__.create(conn, checkfirst=True)
            conn.exec_driver_sql("INSERT INTO dar_schema_migrations (version) VALUES (2)")
        if 3 not in versions:
            schema = inspect(conn)
            if "started_at" not in {column["name"] for column in schema.get_columns("applications")}:
                conn.exec_driver_sql("ALTER TABLE applications ADD COLUMN started_at TIMESTAMP")
            for model in (SavedJob, RoleNote, NotificationSettings):
                model.__table__.create(conn, checkfirst=True)
            conn.exec_driver_sql("INSERT INTO dar_schema_migrations (version) VALUES (3)")
