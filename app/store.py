from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any


class JobStore:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.upload_dir = data_dir / "uploads"
        self.result_dir = data_dir / "results"
        self.db_path = data_dir / "jobs.sqlite3"
        self._lock = threading.RLock()
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        self.result_dir.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _initialize(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    request_json TEXT NOT NULL,
                    upload_name TEXT,
                    upstream_id TEXT,
                    result_filename TEXT,
                    error TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )

    def create(self, request: dict[str, Any], upload_name: str | None = None) -> str:
        job_id = uuid.uuid4().hex
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO jobs "
                "(id,status,request_json,upload_name,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?)",
                (job_id, "pending", json.dumps(request, separators=(",", ":")), upload_name, now, now),
            )
        return job_id

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["request"] = json.loads(item.pop("request_json"))
        return item

    def update(self, job_id: str, **values: object) -> None:
        allowed = {"status", "upstream_id", "result_filename", "error"}
        fields = {key: value for key, value in values.items() if key in allowed}
        if not fields:
            return
        fields["updated_at"] = time.time()
        assignments = ",".join(f"{key}=?" for key in fields)
        with self._lock, self._connect() as conn:
            conn.execute(
                f"UPDATE jobs SET {assignments} WHERE id=?",  # noqa: S608 - keys are allowlisted
                (*fields.values(), job_id),
            )

    def active_ids(self) -> list[str]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM jobs "
                "WHERE status IN ('pending','submitting','in_progress') ORDER BY created_at"
            ).fetchall()
        return [str(row["id"]) for row in rows]

    def active_count(self) -> int:
        return len(self.active_ids())

    def cleanup(self, older_than: float) -> int:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id,upload_name,result_filename FROM jobs "
                "WHERE updated_at < ? AND status NOT IN ('pending','submitting','in_progress')",
                (older_than,),
            ).fetchall()
            for row in rows:
                for directory, key in (
                    (self.upload_dir, "upload_name"),
                    (self.result_dir, "result_filename"),
                ):
                    value = row[key]
                    if value:
                        (directory / Path(str(value)).name).unlink(missing_ok=True)
            conn.execute(
                "DELETE FROM jobs WHERE updated_at < ? "
                "AND status NOT IN ('pending','submitting','in_progress')",
                (older_than,),
            )
        return len(rows)
