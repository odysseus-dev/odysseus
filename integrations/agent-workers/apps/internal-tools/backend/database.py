"""The API and the report worker share one PostgreSQL database."""

from uuid import uuid4

import psycopg
from psycopg.rows import dict_row


def connect():
    # libpq reads PGHOST, PGUSER, PGPASSWORD and PGDATABASE.
    return psycopg.connect(connect_timeout=5, row_factory=dict_row)


def initialize():
    with connect() as db:
        # Both processes can start together on a brand new volume.
        db.execute("SELECT pg_advisory_xact_lock(621471)")
        db.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                title text NOT NULL CHECK (char_length(title) BETWEEN 1 AND 180),
                completed boolean NOT NULL DEFAULT false
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS task_revision (
                singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
                version uuid NOT NULL
            )
        """)
        db.execute("INSERT INTO task_revision (version) VALUES (%s) ON CONFLICT DO NOTHING",
                   (uuid4(),))
        db.execute("""
            CREATE TABLE IF NOT EXISTS reports (
                id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                status text NOT NULL DEFAULT 'queued'
                    CHECK (status IN ('queued', 'processing', 'ready', 'failed')),
                created_at timestamptz NOT NULL DEFAULT now(),
                available_at timestamptz NOT NULL DEFAULT now(),
                attempts integer NOT NULL DEFAULT 0,
                total bigint,
                completed bigint
            )
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS reports_pending ON reports (available_at, id)
            WHERE status IN ('queued', 'processing')
        """)


def invalidate_tasks(db):
    # Change the cache key atomically with each edit. Even during a Valkey
    # outage, a previously cached list cannot become current again.
    db.execute("UPDATE task_revision SET version = %s", (uuid4(),))
