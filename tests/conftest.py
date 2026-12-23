"""Pytest configuration: make src/ importable without installation.

Revision 4: tmp_path is allocated DIRECTLY under the project directory
(D:\\GEPA-Prompt-Studio-RU\\.test_tmp) — the system temp directory is never
touched (the reviewing environment had Windows rights issues there). This
changes TEST INFRASTRUCTURE ONLY — application logic is untouched.

Uniqueness: each directory combines the sanitized test name, a per-session
counter and a random suffix; no directory of another run is ever deleted
(.test_tmp is gitignored and cleaned manually).
"""

import itertools
import re
import sys
import uuid
from pathlib import Path

import pytest

SRC = Path(__file__).parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

PROJECT_ROOT = Path(__file__).parent.parent
TEST_TMP_ROOT = PROJECT_ROOT / ".test_tmp"

_case_counter = itertools.count(1)


@pytest.fixture
def tmp_path(request) -> Path:
    """Project-local temporary directory, created directly on D:.

    No tmp_path_factory.mktemp() call — the system temp directory is not
    used at all. Never deletes anything outside this very directory.
    """
    TEST_TMP_ROOT.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", request.node.name)[:60]
    target = TEST_TMP_ROOT / f"{slug}-{next(_case_counter):04d}-{uuid.uuid4().hex[:8]}"
    target.mkdir(parents=True)
    return target
