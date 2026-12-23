"""SQLite history storage (contract B §4.1) — tasks and experiment runs.

Design notes:

- stdlib ``sqlite3`` only. One shared connection opened with
  ``check_same_thread=False`` and guarded by a ``threading.Lock``: the
  FastAPI request threads and the run-manager worker thread share one store.
- WAL journal mode + ``busy_timeout``: readers do not block the writer.
- Every mutation is a single committed transaction (atomic; either the whole
  snapshot/row update is visible or none of it).
- The store NEVER holds API keys, secret header values or their derivatives:
  callers persist only public dicts (``params`` may carry connection IDs and
  budget numbers, never secret material).
- A corrupted JSON blob inside a row raises :class:`HistoryCorruptedError`
  instead of silently degrading to an empty value (data-loss prevention,
  same spirit as the connections/secrets stores).
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

__all__ = ["HistoryStore", "HistoryCorruptedError", "make_request_preview"]


class HistoryCorruptedError(RuntimeError):
    """A stored JSON blob cannot be parsed; the row is not silently dropped."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    status TEXT NOT NULL,
    raw_request TEXT NOT NULL,
    state_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    task_id TEXT,
    mode TEXT,
    status TEXT,
    demo INTEGER NOT NULL DEFAULT 0,
    params_json TEXT,
    result_json TEXT,
    seed_prompt_text TEXT,
    best_prompt_text TEXT,
    error TEXT,
    created_at TEXT,
    finished_at TEXT,
    cost_json TEXT
);
"""

#: Fields accepted by save_run()/update_run() (semantic names; "params",
#: "result" and "cost" are dicts serialized to JSON automatically).
_RUN_FIELD_COLUMNS = {
    "task_id": "task_id",
    "mode": "mode",
    "status": "status",
    "demo": "demo",
    "params": "params_json",
    "result": "result_json",
    "cost": "cost_json",
    "params_json": "params_json",
    "result_json": "result_json",
    "cost_json": "cost_json",
    "seed_prompt_text": "seed_prompt_text",
    "best_prompt_text": "best_prompt_text",
    "error": "error",
    "created_at": "created_at",
    "finished_at": "finished_at",
}

PREVIEW_LIMIT = 140


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _loads_json(text: Optional[str], *, what: str) -> Any:
    """Parse a stored JSON blob; a malformed blob RAISES (never silently {})."""
    if text is None or text == "":
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise HistoryCorruptedError(
            f"Stored {what} is corrupted (invalid JSON): {exc}"
        ) from exc


def make_request_preview(raw_request: str, limit: int = PREVIEW_LIMIT) -> str:
    """One-line preview of a raw request for list views."""
    collapsed = " ".join((raw_request or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


class HistoryStore:
    """Persistent history of prepared tasks and experiment runs."""

    def __init__(self, path: str | Path):
        # ``path`` may be a data directory (recommended: <data_dir>/studio.db
        # is created) or a direct path to the .db file.
        target = Path(path)
        if target.suffix == "" or target.is_dir():
            target = target / "studio.db"
        target.parent.mkdir(parents=True, exist_ok=True)
        self.path = target
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(target), check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------

    def save_task_snapshot(self, state_dict: dict) -> None:
        """Upsert a serialized preparation state (full snapshot).

        ``created_at`` of the first insert is preserved on later updates.
        """
        if not isinstance(state_dict, dict):
            raise ValueError("state_dict must be a dict (serialized task state)")
        task_id = state_dict.get("task_id")
        if not task_id or not isinstance(task_id, str):
            raise ValueError("state_dict must contain a non-empty 'task_id'")
        status = str(state_dict.get("status") or "")
        spec = state_dict.get("spec") or {}
        raw_request = str(spec.get("raw_request") or "")
        now = _utcnow()
        state_json = _dump(state_dict)
        with self._lock:
            self._conn.execute(
                "INSERT INTO tasks "
                "(task_id, created_at, updated_at, status, raw_request, state_json) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(task_id) DO UPDATE SET "
                "updated_at=excluded.updated_at, status=excluded.status, "
                "raw_request=excluded.raw_request, state_json=excluded.state_json",
                (task_id, now, now, status, raw_request, state_json),
            )
            self._conn.commit()

    def get_task(self, task_id: str) -> Optional[dict]:
        """Full task row; ``None`` when unknown."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        if row is None:
            return None
        return self._task_from_row(row)

    def list_tasks(self) -> list[dict]:
        """Brief task records, newest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT task_id, created_at, updated_at, status, raw_request "
                "FROM tasks ORDER BY created_at DESC, rowid DESC"
            ).fetchall()
        return [
            {
                "task_id": row["task_id"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "status": row["status"],
                "request_preview": make_request_preview(row["raw_request"]),
            }
            for row in rows
        ]

    def _task_from_row(self, row: sqlite3.Row) -> dict:
        state = _loads_json(row["state_json"], what=f"state of task '{row['task_id']}'")
        return {
            "task_id": row["task_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "status": row["status"],
            "raw_request": row["raw_request"],
            "state": state,
            "request_preview": make_request_preview(row["raw_request"]),
        }

    # ------------------------------------------------------------------
    # Runs
    # ------------------------------------------------------------------

    def save_run(self, run_dict: dict) -> None:
        """Upsert a run record (dict with semantic keys, JSON values as dicts)."""
        if not isinstance(run_dict, dict):
            raise ValueError("run_dict must be a dict")
        run_id = run_dict.get("run_id")
        if not run_id or not isinstance(run_id, str):
            raise ValueError("run_dict must contain a non-empty 'run_id'")
        values = {
            "run_id": run_id,
            "task_id": run_dict.get("task_id"),
            "mode": run_dict.get("mode"),
            "status": run_dict.get("status"),
            "demo": 1 if run_dict.get("demo") else 0,
            "params_json": _dump(run_dict["params"]) if isinstance(run_dict.get("params"), dict) else None,
            "result_json": _dump(run_dict["result"]) if isinstance(run_dict.get("result"), dict) else None,
            "cost_json": _dump(run_dict["cost"]) if isinstance(run_dict.get("cost"), dict) else None,
            "seed_prompt_text": run_dict.get("seed_prompt_text"),
            "best_prompt_text": run_dict.get("best_prompt_text"),
            "error": run_dict.get("error"),
            "created_at": run_dict.get("created_at") or _utcnow(),
            "finished_at": run_dict.get("finished_at"),
        }
        with self._lock:
            self._conn.execute(
                "INSERT INTO runs "
                "(run_id, task_id, mode, status, demo, params_json, result_json, "
                " seed_prompt_text, best_prompt_text, error, created_at, finished_at, cost_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(run_id) DO UPDATE SET "
                "task_id=excluded.task_id, mode=excluded.mode, status=excluded.status, "
                "demo=excluded.demo, params_json=excluded.params_json, "
                "result_json=excluded.result_json, seed_prompt_text=excluded.seed_prompt_text, "
                "best_prompt_text=excluded.best_prompt_text, error=excluded.error, "
                "finished_at=excluded.finished_at, cost_json=excluded.cost_json",
                (
                    values["run_id"], values["task_id"], values["mode"], values["status"],
                    values["demo"], values["params_json"], values["result_json"],
                    values["seed_prompt_text"], values["best_prompt_text"], values["error"],
                    values["created_at"], values["finished_at"], values["cost_json"],
                ),
            )
            self._conn.commit()

    def update_run(self, run_id: str, **fields) -> None:
        """Update selected fields of one run; unknown run raises KeyError.

        Accepted fields: task_id, mode, status, demo, params, result, cost,
        params_json, result_json, cost_json, seed_prompt_text,
        best_prompt_text, error, created_at, finished_at.
        """
        if not fields:
            return
        unknown = set(fields) - set(_RUN_FIELD_COLUMNS)
        if unknown:
            raise ValueError(f"Unknown run fields: {sorted(unknown)}")
        columns: list[str] = []
        values: list[Any] = []
        for name, value in fields.items():
            column = _RUN_FIELD_COLUMNS[name]
            if name == "demo":
                value = 1 if value else 0
            elif name in ("params", "result", "cost"):
                value = _dump(value) if value is not None else None
            columns.append(f"{column} = ?")
            values.append(value)
        values.append(run_id)
        with self._lock:
            cursor = self._conn.execute(
                f"UPDATE runs SET {', '.join(columns)} WHERE run_id = ?", values
            )
            self._conn.commit()
            if cursor.rowcount == 0:
                raise KeyError(f"Unknown run_id: {run_id!r}")

    def get_run(self, run_id: str) -> Optional[dict]:
        """Full run row with parsed JSON fields; ``None`` when unknown."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        if row is None:
            return None
        return self._run_from_row(row)

    def list_runs(self, task_id: Optional[str] = None) -> list[dict]:
        """Brief run records, newest first; optional filter by task."""
        query = (
            "SELECT run_id, task_id, mode, status, demo, created_at, finished_at "
            "FROM runs"
        )
        params: tuple = ()
        if task_id is not None:
            query += " WHERE task_id = ?"
            params = (task_id,)
        query += " ORDER BY created_at DESC, rowid DESC"
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [
            {
                "run_id": row["run_id"],
                "task_id": row["task_id"],
                "mode": row["mode"],
                "status": row["status"],
                "demo": bool(row["demo"]),
                "created_at": row["created_at"],
                "finished_at": row["finished_at"],
            }
            for row in rows
        ]

    def _run_from_row(self, row: sqlite3.Row) -> dict:
        parsed: dict[str, Any] = {}
        for column, what in (
            ("params_json", f"params of run '{row['run_id']}'"),
            ("result_json", f"result of run '{row['run_id']}'"),
            ("cost_json", f"cost of run '{row['run_id']}'"),
        ):
            parsed[column] = _loads_json(row[column], what=what)
        return {
            "run_id": row["run_id"],
            "task_id": row["task_id"],
            "mode": row["mode"],
            "status": row["status"],
            "demo": bool(row["demo"]),
            "params": parsed["params_json"],
            "result": parsed["result_json"],
            "seed_prompt_text": row["seed_prompt_text"],
            "best_prompt_text": row["best_prompt_text"],
            "error": row["error"],
            "created_at": row["created_at"],
            "finished_at": row["finished_at"],
            "cost": parsed["cost_json"],
        }
