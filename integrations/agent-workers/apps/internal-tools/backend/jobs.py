"""Run with python -u jobs.py. Each queued report captures one task-count snapshot."""

import time

import psycopg

from database import connect, initialize


MAX_ATTEMPTS = 3


def claim(db):
    # A processing row becomes eligible again if the previous worker disappeared.
    # The transaction commits before counting so the UI can show processing.
    with db.transaction():
        job = db.execute("""
            SELECT id, attempts FROM reports
             WHERE status IN ('queued', 'processing') AND available_at <= now()
             ORDER BY available_at, id
             LIMIT 1 FOR UPDATE SKIP LOCKED
        """).fetchone()
        if job is None:
            return None
        if job["attempts"] >= MAX_ATTEMPTS:
            db.execute("UPDATE reports SET status = 'failed' WHERE id = %s", (job["id"],))
            return None
        return db.execute("""
            UPDATE reports
               SET status = 'processing', attempts = attempts + 1,
                   available_at = now() + interval '60 seconds'
             WHERE id = %s
         RETURNING id, attempts
        """, (job["id"],)).fetchone()


def summarize(db, job):
    # Both counts use one snapshot. The attempt number keeps an old worker
    # from overwriting the result if a newer attempt has taken over.
    with db.transaction():
        db.execute("SET LOCAL statement_timeout = '20s'")
        db.execute("""
            UPDATE reports
               SET status = 'ready',
                   (total, completed) = (
                       SELECT count(*), count(*) FILTER (WHERE completed) FROM tasks
                   )
             WHERE id = %(id)s AND attempts = %(attempts)s AND status = 'processing'
        """, job)


def process_one(db):
    job = claim(db)
    if job is None:
        return False
    try:
        summarize(db, job)
    except psycopg.Error:
        # If the connection was lost, the lease still ensures eventual recovery.
        with db.transaction():
            db.execute("""
                UPDATE reports
                   SET status = CASE WHEN attempts >= %s THEN 'failed' ELSE 'queued' END,
                       available_at = now() + attempts * interval '2 seconds'
                 WHERE id = %s AND attempts = %s AND status = 'processing'
            """, (MAX_ATTEMPTS, job["id"], job["attempts"]))
        print(f"Report {job['id']} failed on attempt {job['attempts']}.")
    return True


def run():
    while True:
        try:
            initialize()
            with connect() as db:
                while True:
                    if not process_one(db):
                        time.sleep(1)
        except psycopg.Error:
            print("Database unavailable. Retrying in 3 seconds.")
            time.sleep(3)


if __name__ == "__main__":
    run()
