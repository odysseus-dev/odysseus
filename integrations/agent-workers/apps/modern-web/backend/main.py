"""Tasks API. PostgreSQL connection settings come from the standard PG* environment."""

from contextlib import asynccontextmanager
from typing import Annotated

import psycopg
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from pydantic import BaseModel, StrictBool, StringConstraints, model_validator
from starlette.concurrency import run_in_threadpool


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


def connect():
    return psycopg.connect(connect_timeout=5, row_factory=dict_row)


def initialize():
    try:
        with connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                    title text NOT NULL CHECK (char_length(title) BETWEEN 1 AND 180),
                    completed boolean NOT NULL DEFAULT false
                )
            """)
    except psycopg.Error:
        raise RuntimeError("Could not initialize the tasks database.") from None


@asynccontextmanager
async def lifespan(app: FastAPI):
    await run_in_threadpool(initialize)
    yield


app = FastAPI(title="Tasks", lifespan=lifespan)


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
        rows = db.execute("SELECT id, title, completed FROM tasks ORDER BY id DESC")
        return [Task(**row) for row in rows]


@app.post("/api/tasks", status_code=201)
def create_task(data: NewTask) -> Task:
    with connect() as db:
        row = db.execute(
            "INSERT INTO tasks (title) VALUES (%s) RETURNING id, title, completed",
            (data.title,),
        ).fetchone()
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
        return Task(**row)


@app.delete("/api/tasks/{id}", status_code=204)
def delete_task(id: int) -> Response:
    with connect() as db:
        if db.execute("DELETE FROM tasks WHERE id = %s", (id,)).rowcount == 0:
            raise HTTPException(404, "Task not found.")
    return Response(status_code=204)
