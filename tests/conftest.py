"""Pytest configuration: make src/ importable without installation.

Revision 3: tmp_path is overridden to allocate under the PROJECT directory
(D:\\GEPA-Prompt-Studio-RU\\.test_tmp) because the reviewing environment had
Windows rights issues with the system temp directory. This changes TEST
INFRSTRUCTURE ONLY — application logic is untouched. The directory is
gitignored.
"""

import shutil
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

PROJECT_ROOT = Path(__file__).parent.parent
TEST_TMP_ROOT = PROJECT_ROOT / ".test_tmp"


@pytest.fixture
def tmp_path(tmp_path_factory) -> Path:
    """Project-local temporary directory (D: drive, no C: rights needed)."""
    TEST_TMP_ROOT.mkdir(parents=True, exist_ok=True)
    base = tmp_path_factory.mktemp("case", numbered=True)
    # tmp_path_factory still uses system temp; relocate under the project.
    target = TEST_TMP_ROOT / base.name
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    shutil.move(str(base), str(target))
    return target
