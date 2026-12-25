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
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

__all__ = [
    "HistoryStore",
    "HistoryCorruptedError",
    "make_request_preview",
    "PROMPT_VERSION_SOURCES",
]


class HistoryCorruptedError(RuntimeError):
    """A stored JSON blob cannot be parsed; the row is not silently dropped."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    status TEXT NOT NULL,
    raw_request TEXT NOT NULL,
    state_json TEXT NOT NULL,
    schema_version INTEGER NOT NULL DEFAULT 1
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
CREATE TABLE IF NOT EXISTS prompt_versions (
    version_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    version_number INTEGER NOT NULL,
    text TEXT NOT NULL,
    source TEXT NOT NULL,
    note TEXT,
    parent_version_id TEXT,
    task_signature TEXT,
    created_at TEXT NOT NULL,
    schema_version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_prompt_versions_task
    ON prompt_versions (task_id, version_number);
CREATE TABLE IF NOT EXISTS chains (
    chain_id TEXT PRIMARY KEY,
    task_id TEXT,
    title TEXT,
    origin TEXT,
    status TEXT,
    data_json TEXT NOT NULL,
    schema_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

#: Allowed prompt-version sources (workstream A, task A2). ``template`` and
#: ``model`` are written by prompt generation, ``experiment`` by experiment
#: runs, ``manual`` by the user, ``restore`` when an old version is copied
#: forward as a new one. The version history is APPEND-ONLY: no row is ever
#: rewritten or deleted by saving.
PROMPT_VERSION_SOURCES = frozenset(
    {"template", "model", "manual", "experiment", "restore"}
)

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
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        """Idempotent additive migration (workstream A).

        Only ADDS what is missing: the ``schema_version`` column of ``tasks``
        for databases created before it existed. Existing rows and their
        state_json blobs are never rewritten; the new column materializes
        with its default value 1. Safe to run on every open (CREATE TABLE IF
        NOT EXISTS in _SCHEMA covers the prompt_versions table).
        """
        columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(tasks)").fetchall()
        }
        if columns and "schema_version" not in columns:
            self._conn.execute(
                "ALTER TABLE tasks ADD COLUMN "
                "schema_version INTEGER NOT NULL DEFAULT 1"
            )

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
                "(task_id, created_at, updated_at, status, raw_request, "
                " state_json, schema_version) "
                "VALUES (?, ?, ?, ?, ?, ?, 1) "
                "ON CONFLICT(task_id) DO UPDATE SET "
                "updated_at=excluded.updated_at, status=excluded.status, "
                "raw_request=excluded.raw_request, state_json=excluded.state_json, "
                "schema_version=1",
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
            "schema_version": row["schema_version"],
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

    # ------------------------------------------------------------------
    # Prompt versions (workstream A, task A2)
    # ------------------------------------------------------------------

    def save_prompt_version(
        self,
        task_id: str,
        text: str,
        *,
        source: str,
        note: Optional[str] = None,
        parent_version_id: Optional[str] = None,
        task_signature: Optional[str] = None,
        created_at: Optional[str] = None,
    ) -> dict:
        """Append ONE new version row for the task; returns the stored row.

        Append-only contract: a save NEVER rewrites or deletes an existing
        version. ``version_number`` is continuous within the task (MAX+1,
        assigned inside the same locked transaction as the INSERT, so
        concurrent saves cannot take the same number). ``created_at`` of
        past rows is never touched.
        """
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be a non-empty string")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text must be a non-empty string")
        if source not in PROMPT_VERSION_SOURCES:
            raise ValueError(
                f"source must be one of {sorted(PROMPT_VERSION_SOURCES)}, "
                f"got {source!r}"
            )
        if note is not None and not isinstance(note, str):
            raise ValueError("note must be a string or None")
        if task_signature is not None and not isinstance(task_signature, str):
            raise ValueError("task_signature must be a string or None")
        if parent_version_id is not None and not isinstance(parent_version_id, str):
            raise ValueError("parent_version_id must be a string or None")
        version_id = uuid.uuid4().hex
        with self._lock:
            if parent_version_id is not None:
                parent = self._conn.execute(
                    "SELECT task_id FROM prompt_versions WHERE version_id = ?",
                    (parent_version_id,),
                ).fetchone()
                if parent is None:
                    raise ValueError(
                        f"Unknown parent_version_id: {parent_version_id!r}"
                    )
                if parent["task_id"] != task_id:
                    raise ValueError(
                        "parent_version_id belongs to a different task"
                    )
            row = self._conn.execute(
                "SELECT COALESCE(MAX(version_number), 0) FROM prompt_versions "
                "WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            version_number = int(row[0]) + 1
            self._conn.execute(
                "INSERT INTO prompt_versions "
                "(version_id, task_id, version_number, text, source, note, "
                " parent_version_id, task_signature, created_at, schema_version) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
                (
                    version_id, task_id, version_number, text, source, note,
                    parent_version_id, task_signature,
                    created_at or _utcnow(),
                ),
            )
            self._conn.commit()
        return self.get_prompt_version(version_id)

    def get_prompt_version(self, version_id: str) -> Optional[dict]:
        """Full version row; ``None`` when unknown."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM prompt_versions WHERE version_id = ?", (version_id,)
            ).fetchone()
        if row is None:
            return None
        return self._version_from_row(row)

    def list_prompt_versions(self, task_id: str) -> list[dict]:
        """All versions of one task, ascending by version_number."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM prompt_versions WHERE task_id = ? "
                "ORDER BY version_number ASC, rowid ASC",
                (task_id,),
            ).fetchall()
        return [self._version_from_row(row) for row in rows]

    def delete_prompt_version(self, version_id: str) -> bool:
        """Hard-delete one prompt version inside a single transaction.

        Returns True when a row was removed, False for an unknown id.
        The table has no foreign keys; runs/chains store version ids as
        JSON references and keep working after the row is gone (readers
        treat a missing version as «версия удалена»). Version numbers of
        remaining rows are never renumbered; the next saved version gets
        MAX(version_number)+1.
        """
        if not isinstance(version_id, str) or not version_id.strip():
            return False
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM prompt_versions WHERE version_id = ?",
                (version_id,),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    @staticmethod
    def _version_from_row(row: sqlite3.Row) -> dict:
        return {
            "version_id": row["version_id"],
            "task_id": row["task_id"],
            "version_number": int(row["version_number"]),
            "text": row["text"],
            "source": row["source"],
            "note": row["note"],
            "parent_version_id": row["parent_version_id"],
            "task_signature": row["task_signature"],
            "created_at": row["created_at"],
            "schema_version": int(row["schema_version"]),
        }

    # ------------------------------------------------------------------
    # Chains (workstream B persistence; table + methods owned by A per §B)
    # ------------------------------------------------------------------
    # These five methods implement B's ChainStore protocol (see
    # gepa_studio/chains/store.py): flat, JSON-serializable dicts, upsert
    # by chain_id, brief list records, KeyError for unknown ids on
    # delete/status updates, and HistoryCorruptedError for a damaged
    # data_json (never a silently emptied chain).

    def save_chain(self, chain_dict: dict) -> None:
        """Upsert one chain dict (B's ChainStore protocol)."""
        if not isinstance(chain_dict, dict):
            raise ValueError("chain_dict must be a dict")
        chain_id = str(chain_dict.get("chain_id") or "").strip()
        if not chain_id:
            raise ValueError("chain_dict must contain a non-empty 'chain_id'")
        task_id = chain_dict.get("task_id")
        if task_id is not None and not isinstance(task_id, str):
            raise ValueError("chain task_id must be a string or None")
        title = chain_dict.get("title")
        if title is not None and not isinstance(title, str):
            raise ValueError("chain title must be a string or None")
        origin = chain_dict.get("origin")
        if origin is not None and not isinstance(origin, str):
            raise ValueError("chain origin must be a string or None")
        status = chain_dict.get("status") or "pending"
        if not isinstance(status, str):
            raise ValueError("chain status must be a string")
        schema_version = chain_dict.get("schema_version")
        if not isinstance(schema_version, int) or isinstance(schema_version, bool):
            schema_version = 1
        now = _utcnow()
        created_at = chain_dict.get("created_at")
        data_json = _dump(chain_dict)
        with self._lock:
            previous = self._conn.execute(
                "SELECT created_at FROM chains WHERE chain_id = ?", (chain_id,)
            ).fetchone()
            # Same created_at resolution as B's in-memory reference store:
            # the dict's own value wins, then the stored one, then now.
            if not isinstance(created_at, str) or not created_at:
                created_at = previous["created_at"] if previous is not None else now
            self._conn.execute(
                "INSERT INTO chains "
                "(chain_id, task_id, title, origin, status, data_json, "
                " schema_version, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(chain_id) DO UPDATE SET "
                "task_id=excluded.task_id, title=excluded.title, "
                "origin=excluded.origin, status=excluded.status, "
                "data_json=excluded.data_json, "
                "schema_version=excluded.schema_version, "
                "updated_at=excluded.updated_at",
                (
                    chain_id, task_id, title, origin, status, data_json,
                    schema_version, created_at, now,
                ),
            )
            self._conn.commit()

    def get_chain(self, chain_id: str) -> Optional[dict]:
        """The stored chain dict (column values merged over data_json)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM chains WHERE chain_id = ?", (chain_id,)
            ).fetchone()
        if row is None:
            return None
        data = _loads_json(
            row["data_json"], what=f"data of chain '{row['chain_id']}'"
        )
        if not isinstance(data, dict):
            raise HistoryCorruptedError(
                f"Stored data of chain '{row['chain_id']}' is corrupted "
                "(expected a JSON object)"
            )
        # Authoritative column values win over the stored dict; extra keys
        # (e.g. "status") are allowed and ignored by Chain.from_dict.
        data.update({
            "chain_id": row["chain_id"],
            "task_id": row["task_id"],
            "title": row["title"],
            "origin": row["origin"],
            "status": row["status"],
            "schema_version": int(row["schema_version"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        })
        return data

    def list_chains(self, task_id: Optional[str] = None) -> list[dict]:
        """BRIEF chain records, newest first; optional task filter."""
        query = (
            "SELECT chain_id, task_id, title, origin, status, data_json, "
            "created_at, updated_at FROM chains"
        )
        params: tuple = ()
        if task_id is not None:
            query += " WHERE task_id = ?"
            params = (task_id,)
        query += " ORDER BY created_at DESC, rowid DESC"
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        items: list[dict] = []
        for row in rows:
            data = _loads_json(
                row["data_json"], what=f"data of chain '{row['chain_id']}'"
            )
            steps = data.get("steps") if isinstance(data, dict) else None
            items.append({
                "chain_id": row["chain_id"],
                "task_id": row["task_id"],
                "title": row["title"],
                "origin": row["origin"],
                "status": row["status"],
                "steps_count": len(steps) if isinstance(steps, list) else 0,
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            })
        return items

    def delete_chain(self, chain_id: str) -> None:
        """Delete one chain; unknown id raises KeyError (B's protocol)."""
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM chains WHERE chain_id = ?", (chain_id,)
            )
            self._conn.commit()
            if cursor.rowcount == 0:
                raise KeyError(f"Unknown chain_id: {chain_id!r}")

    def update_chain_status(
        self, chain_id: str, status: str, steps_json: Any,
        error: Optional[str] = None,
    ) -> None:
        """Run-state update (B's protocol): steps/results into data_json.

        Mirrors the in-memory reference store: ``status`` is stringified,
        ``steps`` is replaced only when ``steps_json`` is not None, ``error``
        is always set (None clears it), ``updated_at`` is refreshed.
        """
        now = _utcnow()
        with self._lock:
            row = self._conn.execute(
                "SELECT data_json FROM chains WHERE chain_id = ?", (chain_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown chain_id: {chain_id!r}")
            data = _loads_json(
                row["data_json"], what=f"data of chain '{chain_id}'"
            )
            if not isinstance(data, dict):
                raise HistoryCorruptedError(
                    f"Stored data of chain '{chain_id}' is corrupted "
                    "(expected a JSON object)"
                )
            data["status"] = str(status)
            if steps_json is not None:
                data["steps"] = steps_json
            data["error"] = error
            data["updated_at"] = now
            self._conn.execute(
                "UPDATE chains SET status = ?, data_json = ?, updated_at = ? "
                "WHERE chain_id = ?",
                (str(status), _dump(data), now, chain_id),
            )
            self._conn.commit()
