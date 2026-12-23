"""SQLite history storage (contract B §4.1).

Public API:

- HistoryStore — SQLite store of prepared tasks and experiment runs
  (WAL, thread-safe, atomic transactions);
- export_run — public export of one run as Markdown / JSON / plain text
  (whitelisted fields only: no secrets, no connection internals);
- HistoryCorruptedError — raised when stored JSON blobs cannot be parsed.

The store never receives or keeps secret material (API keys, secret header
values); callers persist only public dicts.
"""

from .export import SUPPORTED_FORMATS, UnsupportedExportFormat, export_run, public_run_view
from .history import HistoryCorruptedError, HistoryStore, make_request_preview

__all__ = [
    "HistoryStore",
    "HistoryCorruptedError",
    "make_request_preview",
    "export_run",
    "public_run_view",
    "SUPPORTED_FORMATS",
    "UnsupportedExportFormat",
]
