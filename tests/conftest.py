"""Pytest configuration: make src/ importable without installation.

Revision 4: tmp_path is allocated DIRECTLY under the project directory
(D:\\GEPA-Prompt-Studio-RU\\.test_tmp) — the system temp directory is never
touched (the reviewing environment had Windows rights issues there). This
changes TEST INFRASTRUCTURE ONLY — application logic is untouched.

Uniqueness: each directory combines the sanitized test name, a per-session
counter and a random suffix; no directory of another run is ever deleted
(.test_tmp is gitignored and cleaned manually).

Revision 4.1: the ENTIRE autonomous pytest suite runs with EXTERNAL NETWORK
ACCESS BLOCKED (see _no_external_network). A forgotten mock can never reach
the network on sync or async paths; an attempt is recorded even when the
code under test catches the exception, and the test then fails. Loopback
(socketpair used by Windows asyncio) stays allowed. Live checks remain a
separate, explicitly-run scenario (scripts/live_test_gepa.py).
"""

import itertools
import re
import socket
import sys
import uuid
from pathlib import Path

import httpx
import pytest

SRC = Path(__file__).parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

PROJECT_ROOT = Path(__file__).parent.parent
TEST_TMP_ROOT = PROJECT_ROOT / ".test_tmp"

_case_counter = itertools.count(1)

# Recorded external-network attempts of the CURRENT test (reset per test by
# the autouse fixture). Exposed to tests via the `network_attempts` fixture
# so the blocking itself can be verified; a test that inspects attempts must
# clear the list before finishing (documented in test_revision41.py).
_NETWORK_ATTEMPTS: list = []

_LOCAL_HOSTS: set[str] = set()


def _register_local_hosts() -> None:
    _LOCAL_HOSTS.update({"localhost", "::1", "0.0.0.0", ""})
    hostname = socket.gethostname().lower()
    _LOCAL_HOSTS.update({hostname, hostname.split(".")[0]})


_register_local_hosts()


def _host_of(address) -> str:
    if isinstance(address, (tuple, list)) and address:
        return str(address[0]).lower().strip("[]")
    return str(address).lower().strip("[]")


def _is_local(host: str) -> bool:
    if host in _LOCAL_HOSTS or host.startswith("127."):
        return True
    return host in ("::1", "[::1]")


@pytest.fixture(autouse=True)
def _no_external_network(monkeypatch):
    """Block ALL external network access during every test (rev. 4.1).

    Denied and RECORDED (even if the code under test catches the exception):
    - socket.connect / socket.connect_ex to non-loopback addresses
      (covers sync HTTP and selector-loop async),
    - socket.getaddrinfo for non-local names (DNS is a network attempt too),
    - httpx.HTTPTransport.handle_request and
      httpx.AsyncHTTPTransport.handle_async_request — the actual engines of
      real httpx clients; on Windows the proactor loop connects via C-level
      ConnectEx, bypassing socket.connect, so the transport-level guard is
      what makes async attempts visible.

    Allowed: loopback only (127.*, ::1, localhost, local hostname) — this
    keeps the internal socketpair used by Windows asyncio working.
    httpx.MockTransport (sync and async) is a separate class and is NOT
    affected. Live provider checks are a separate explicitly-run scenario.
    """
    _NETWORK_ATTEMPTS.clear()
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo

    def _deny(kind, target):
        _NETWORK_ATTEMPTS.append((kind, target))
        raise ConnectionAbortedError(
            f"EXTERNAL NETWORK BLOCKED in test suite: {kind} {target!r}. "
            f"If this is a live-check scenario, run scripts/live_test_gepa.py "
            f"explicitly instead."
        )

    def connect(self, address):
        if _is_local(_host_of(address)):
            return real_connect(self, address)
        _deny("socket.connect", address)

    def connect_ex(self, address):
        if _is_local(_host_of(address)):
            return real_connect_ex(self, address)
        _deny("socket.connect_ex", address)

    def getaddrinfo(host, *args, **kwargs):
        if _is_local(_host_of(host)):
            return real_getaddrinfo(host, *args, **kwargs)
        _deny("socket.getaddrinfo", host)

    def http_handle(self, request):
        _deny("httpx.HTTPTransport.handle_request", str(request.url))

    async def http_ahandle(self, request):
        _deny("httpx.AsyncHTTPTransport.handle_async_request", str(request.url))

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", http_handle)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", http_ahandle)
    yield
    if _NETWORK_ATTEMPTS:
        pytest.fail(
            f"Test attempted EXTERNAL network access "
            f"(visible even if the exception was caught): "
            f"{_NETWORK_ATTEMPTS[:5]}"
        )


@pytest.fixture
def network_attempts(_no_external_network) -> list:
    """The recorded external-network attempts of the current test.

    Only for tests that VERIFY the blocking itself: assert the attempt was
    recorded, then clear the list before finishing (otherwise the autouse
    fixture fails the test at teardown).
    """
    return _NETWORK_ATTEMPTS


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
