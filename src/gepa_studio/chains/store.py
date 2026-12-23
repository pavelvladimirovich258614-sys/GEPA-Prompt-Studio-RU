"""Chain persistence: the storage INTERFACE (workstream B).

The chains feature codes against this 5-method protocol ONLY. The real
implementation lives in storage/history.py (the ``chains`` table) and is
added by workstream A in parallel — chains_api.py refuses to work (honest
501) until the store object actually implements the protocol, and the
executor never touches storage at all.

Protocol (flat, JSON-serializable dicts):

- save_chain(chain_dict) -> None            — upsert by chain_id;
- get_chain(chain_id) -> dict | None        — the stored dict (extra row
  keys such as ``status`` are allowed and ignored by Chain.from_dict);
- list_chains(task_id=None) -> list[dict]   — BRIEF records, newest first;
  optional task filter;
- delete_chain(chain_id) -> None            — implementations SHOULD raise
  KeyError for an unknown id (callers check existence first);
- update_chain_status(chain_id, status, steps_json, error=None)
  — run-state update: steps and their results (a JSON-serializable list of
  step dicts) go into the row's data; ``status`` is the last run outcome.

Nothing secret ever passes through here: chain dicts hold prompts, states
and result texts only.
"""

from __future__ import annotations

from typing import Any, Optional, Protocol, runtime_checkable

from .model import ORIGIN_MANUAL, ChainStep, utcnow_iso

__all__ = ["ChainStore", "InMemoryChainStore"]


@runtime_checkable
class ChainStore(Protocol):
    """Storage interface for chains (implemented by storage/history.py)."""

    def save_chain(self, chain_dict: dict) -> None: ...

    def get_chain(self, chain_id: str) -> Optional[dict]: ...

    def list_chains(self, task_id: Optional[str] = None) -> list[dict]: ...

    def delete_chain(self, chain_id: str) -> None: ...

    def update_chain_status(
        self, chain_id: str, status: str, steps_json: Any,
        error: Optional[str] = None,
    ) -> None: ...


CHAIN_METHOD_NAMES = (
    "save_chain", "get_chain", "list_chains", "delete_chain",
    "update_chain_status",
)


def missing_chain_methods(store: Any) -> list[str]:
    """Names of the protocol methods the store object does not have."""
    return [
        name for name in CHAIN_METHOD_NAMES
        if not callable(getattr(store, name, None))
    ]


class InMemoryChainStore:
    """In-memory ChainStore (tests and pre-integration usage).

    Stores exactly the dict passed to save_chain (a JSON round-trip copy,
    like a real storage layer would) and answers get_chain with a fresh
    copy, so callers cannot alias the store's internal state.
    """

    def __init__(self) -> None:
        self._chains: dict[str, dict] = {}

    # -- ChainStore protocol ---------------------------------------------------

    def save_chain(self, chain_dict: dict) -> None:
        if not isinstance(chain_dict, dict):
            raise ValueError("chain_dict must be a dict")
        chain_id = str(chain_dict.get("chain_id") or "").strip()
        if not chain_id:
            raise ValueError("chain_dict must contain a non-empty 'chain_id'")
        # Round-trip through JSON: same isolation a real store has.
        import json

        stored = json.loads(json.dumps(chain_dict, ensure_ascii=False))
        previous = self._chains.get(chain_id)
        if previous is not None:
            stored.setdefault("created_at", previous.get("created_at"))
        stored.setdefault("created_at", utcnow_iso())
        self._chains[chain_id] = stored

    def get_chain(self, chain_id: str) -> Optional[dict]:
        import json

        stored = self._chains.get(str(chain_id))
        if stored is None:
            return None
        return json.loads(json.dumps(stored, ensure_ascii=False))

    def list_chains(self, task_id: Optional[str] = None) -> list[dict]:
        items = [
            chain for chain in self._chains.values()
            if task_id is None or chain.get("task_id") == task_id
        ]
        items.sort(key=lambda c: str(c.get("created_at") or ""), reverse=True)
        return [
            {
                "chain_id": chain.get("chain_id"),
                "task_id": chain.get("task_id"),
                "title": chain.get("title"),
                "origin": chain.get("origin") or ORIGIN_MANUAL,
                "status": chain.get("status"),
                "steps_count": len(chain.get("steps") or []),
                "created_at": chain.get("created_at"),
                "updated_at": chain.get("updated_at"),
            }
            for chain in items
        ]

    def delete_chain(self, chain_id: str) -> None:
        key = str(chain_id)
        if key not in self._chains:
            raise KeyError(f"Unknown chain_id: {chain_id!r}")
        del self._chains[key]

    def update_chain_status(
        self, chain_id: str, status: str, steps_json: Any,
        error: Optional[str] = None,
    ) -> None:
        import json

        key = str(chain_id)
        stored = self._chains.get(key)
        if stored is None:
            raise KeyError(f"Unknown chain_id: {chain_id!r}")
        stored["status"] = str(status)
        if steps_json is not None:
            stored["steps"] = json.loads(
                json.dumps(steps_json, ensure_ascii=False)
            )
        stored["error"] = error
        stored.setdefault("updated_at", utcnow_iso())
        stored["updated_at"] = utcnow_iso()

    # -- convenience (NOT part of the protocol) --------------------------------

    def steps_of(self, chain_id: str) -> list[ChainStep]:
        """Parsed steps of a stored chain (convenience for callers)."""
        stored = self.get_chain(chain_id)
        if stored is None:
            raise KeyError(f"Unknown chain_id: {chain_id!r}")
        return [ChainStep.from_dict(item) for item in stored.get("steps") or []]
