"""Task CRUD, Valkey read cache and a durable task-summary queue."""

import os
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Literal

import psycopg
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, StrictBool, StringConstraints, TypeAdapter, model_validator
from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry
from starlette.concurrency import run_in_threadpool

from database import connect, initialize, invalidate_tasks


Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1,
                                         max_length=180, pattern=r"^[^\x00]+$")]


class NewTask(BaseModel, extra="forbid"):
    title: Title


class Task(NewTask):
    id: int
    completed: bool


class TaskUpdate(BaseModel, extra="forbid"):
    title: Title | None = None
    completed: StrictBool | None = None

    @model_validator(mode="after")
    def check_changes(self):
        if not self.model_fields_set or any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("Provide a title, a completion flag, or both. Values cannot be null.")
        return self


class ReportRequest(BaseModel, extra="forbid"):
    """Only the built-in task summary can be queued. Its input is an empty object."""


class Report(BaseModel):
    id: int
    status: Literal["queued", "processing", "ready", "failed"]
    created_at: datetime
    total: int | None
    completed: int | None


cache = Redis(host=os.getenv("VALKEY_HOST", "cache"), password=os.environ["VALKEY_PASSWORD"],
              socket_connect_timeout=0.4, socket_timeout=0.4, retry=Retry(NoBackoff(), 0))
task_list = TypeAdapter(list[Task])


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        await run_in_threadpool(initialize)
    except psycopg.Error:
        raise RuntimeError("Could not initialize the database.") from None
    try:
        yield
    finally:
        cache.close()


app = FastAPI(title="Internal tools", lifespan=lifespan)


@app.exception_handler(psycopg.Error)
async def database_error(request: Request, error: psycopg.Error):
    return JSONResponse(status_code=503, content={"detail": "Database unavailable."})


@app.get("/api/health")
def health():
    with connect() as db:
        db.execute("SELECT 1").fetchone()
    return {"status": "ok"}


@app.get("/api/tasks")
def list_tasks() -> list[Task]:
    with connect() as db:
        revision = db.execute("SELECT version FROM task_revision").fetchone()["version"]
        key = f"tasks:{revision}"
        try:
            cached = cache.get(key)
            if cached is not None:
                return task_list.validate_json(cached)
        except (RedisError, OSError, ValueError):
            pass
        rows = db.execute("SELECT id, title, completed FROM tasks ORDER BY id DESC")
        tasks = [Task(**row) for row in rows]
    try:
        cache.set(key, task_list.dump_json(tasks), ex=60)
    except (RedisError, OSError):
        pass
    return tasks


@app.post("/api/tasks", status_code=201)
def create_task(data: NewTask) -> Task:
    with connect() as db:
        row = db.execute(
            "INSERT INTO tasks (title) VALUES (%s) RETURNING id, title, completed",
            (data.title,),
        ).fetchone()
        invalidate_tasks(db)
        return Task(**row)


@app.patch("/api/tasks/{id}")
def update_task(id: int, data: TaskUpdate) -> Task:
    with connect() as db:
        row = db.execute("""
            UPDATE tasks
               SET title = COALESCE(%s, title), completed = COALESCE(%s, completed)
             WHERE id = %s
         RETURNING id, title, completed
        """, (data.title, data.completed, id)).fetchone()
        if row is None:
            raise HTTPException(404, "Task not found.")
        invalidate_tasks(db)
        return Task(**row)


@app.delete("/api/tasks/{id}", status_code=204)
def delete_task(id: int) -> Response:
    with connect() as db:
        if db.execute("DELETE FROM tasks WHERE id = %s", (id,)).rowcount == 0:
            raise HTTPException(404, "Task not found.")
        invalidate_tasks(db)
    return Response(status_code=204)


@app.get("/api/reports")
def list_reports() -> list[Report]:
    with connect() as db:
        rows = db.execute("SELECT id, status, created_at, total, completed FROM reports ORDER BY id DESC")
        return [Report(**row) for row in rows]


@app.post("/api/reports", status_code=202)
def enqueue_report(data: ReportRequest) -> Report:
    with connect() as db:
        row = db.execute("""
            INSERT INTO reports DEFAULT VALUES
            RETURNING id, status, created_at, total, completed
        """).fetchone()
        return Report(**row)
