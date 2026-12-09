"""Durable job state in SQLite. Every completed step is committed before the next one starts."""
from __future__ import annotations

import json
import secrets
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(
  id TEXT PRIMARY KEY, created REAL, status TEXT, problem TEXT, config_path TEXT, meta TEXT);
CREATE TABLE IF NOT EXISTS tasks(
  job_id TEXT, id TEXT, idx INTEGER, data TEXT, PRIMARY KEY(job_id, id));
CREATE TABLE IF NOT EXISTS steps(
  n INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, task_id TEXT, phase TEXT, round INTEGER,
  model TEXT, status TEXT, started REAL, finished REAL, output TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS events(
  n INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, job_id TEXT, kind TEXT, detail TEXT);
"""


class Store:
    def __init__(self, path: Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    # jobs -----------------------------------------------------------------
    def new_job(self, problem: str, config_path: str, meta: dict) -> str:
        job_id = time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)
        self.db.execute(
            "INSERT INTO jobs VALUES (?,?,?,?,?,?)",
            (job_id, time.time(), "new", problem, config_path, json.dumps(meta)),
        )
        self.db.commit()
        return job_id

    def job(self, job_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["meta"] = json.loads(out["meta"] or "{}")
        return out

    def jobs(self) -> list:
        rows = self.db.execute("SELECT id FROM jobs ORDER BY created").fetchall()
        return [self.job(r["id"]) for r in rows]

    def set_job(self, job_id: str, status: str | None = None, **meta) -> None:
        job = self.job(job_id)
        merged = {**job["meta"], **meta}
        self.db.execute(
            "UPDATE jobs SET status=?, meta=? WHERE id=?",
            (status or job["status"], json.dumps(merged), job_id),
        )
        self.db.commit()

    # tasks ----------------------------------------------------------------
    def add_tasks(self, job_id: str, tasks: list) -> None:
        for idx, task in enumerate(tasks):
            self.db.execute(
                "INSERT INTO tasks VALUES (?,?,?,?)", (job_id, task["id"], idx, json.dumps(task))
            )
        self.db.commit()

    def tasks(self, job_id: str) -> list:
        rows = self.db.execute(
            "SELECT data FROM tasks WHERE job_id=? ORDER BY idx", (job_id,)
        ).fetchall()
        return [json.loads(r["data"]) for r in rows]

    def task(self, job_id: str, task_id: str) -> dict:
        row = self.db.execute(
            "SELECT data FROM tasks WHERE job_id=? AND id=?", (job_id, task_id)
        ).fetchone()
        return json.loads(row["data"])

    def update_task(self, job_id: str, task_id: str, **fields) -> dict:
        task = self.task(job_id, task_id)
        task.update(fields)
        self.db.execute(
            "UPDATE tasks SET data=? WHERE job_id=? AND id=?", (json.dumps(task), job_id, task_id)
        )
        self.db.commit()
        return task

    # steps ----------------------------------------------------------------
    def step_begin(self, job_id: str, task_id: str, phase: str, rnd: int, model: str) -> int:
        cur = self.db.execute(
            "INSERT INTO steps(job_id, task_id, phase, round, model, status, started) VALUES (?,?,?,?,?,?,?)",
            (job_id, task_id, phase, rnd, model, "running", time.time()),
        )
        self.db.commit()
        return cur.lastrowid

    def step_end(self, n: int, status: str, output: str = "", error: str = "") -> None:
        self.db.execute(
            "UPDATE steps SET status=?, finished=?, output=?, error=? WHERE n=?",
            (status, time.time(), output, error, n),
        )
        self.db.commit()

    def steps(self, job_id: str) -> list:
        rows = self.db.execute("SELECT * FROM steps WHERE job_id=? ORDER BY n", (job_id,)).fetchall()
        return [dict(r) for r in rows]

    # events ---------------------------------------------------------------
    def event(self, job_id: str, kind: str, **detail) -> None:
        self.db.execute(
            "INSERT INTO events(ts, job_id, kind, detail) VALUES (?,?,?,?)",
            (time.time(), job_id, kind, json.dumps(detail)),
        )
        self.db.commit()

    def events(self, job_id: str) -> list:
        rows = self.db.execute("SELECT * FROM events WHERE job_id=? ORDER BY n", (job_id,)).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["detail"] = json.loads(item["detail"] or "{}")
            out.append(item)
        return out
