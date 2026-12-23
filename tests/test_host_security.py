"""Host header security for the local studio app (defect fix 2026-12-24).

The app binds to 127.0.0.1 ONLY, and the Host header of EVERY request —
reads (GET, static files) included — must name the loopback. Before the fix
the CSRF guard checked Origin/Referer only for mutating methods, so a GET
with a foreign Host was served (200): a hostile web page (DNS-rebinding
style) could read local studio data from the victim's browser.

Requirements (contract .dev_contracts2.md, defect 1):
- Host is mandatory (HTTP/1.1) on all routes; hostname must be exactly
  127.0.0.1 or localhost (case-insensitive);
- the PORT is NOT compared with the configured port (dynamic ports valid);
- foreign Host → 403 with a Russian message, for reads and mutations;
- Origin/Referer + X-Studio-Request for mutations keep working as before.

TestClient imitates the real app exactly: base_url http://127.0.0.1:8765
(as test_app_api.make_client). The check is NOT weakened for TestClient.
"""

import pytest
from fastapi.testclient import TestClient

from gepa_studio.app import create_app
from gepa_studio.secrets import FileSecretStore

PORT = 8765
FOREIGN_HOST = "review.example.invalid:8765"


def make_client(tmp_path, *, demo: bool = True,
                app_port: int = PORT, client_port: int = PORT):
    """App + TestClient like the real local UI (loopback Host header)."""
    data_dir = tmp_path / ".gepa_studio"
    app = create_app(
        data_dir=data_dir, demo_mode=demo, port=app_port,
        secret_store=FileSecretStore(data_dir / "secrets.json"),
    )
    client = TestClient(app, base_url=f"http://127.0.0.1:{client_port}")
    return client, data_dir


# ---------------------------------------------------------------------------
# Negative: foreign Host on READS (the core defect — was 200 before the fix)
# ---------------------------------------------------------------------------

class TestForeignHostReadsRejected:
    @pytest.mark.parametrize("path", [
        "/api/state",
        "/api/tasks",
        "/api/connections",
        "/",  # static index
    ])
    def test_foreign_host_read_403(self, tmp_path, path):
        client, _ = make_client(tmp_path, demo=True)
        response = client.get(path, headers={"Host": FOREIGN_HOST})
        assert response.status_code == 403
        detail = response.json()["detail"]
        assert isinstance(detail, str) and detail
        assert "Host" in detail  # the rejection reason is the host header

    def test_foreign_host_state_body_contains_no_data(self, tmp_path):
        # The 403 response must not leak the state payload either.
        client, _ = make_client(tmp_path, demo=True)
        response = client.get("/api/state", headers={"Host": FOREIGN_HOST})
        assert response.status_code == 403
        assert "GEPA-Prompt-Studio-RU" not in response.text


# ---------------------------------------------------------------------------
# Negative: foreign Host on MUTATIONS (must stay rejected, Host-level reason)
# ---------------------------------------------------------------------------

class TestForeignHostMutationsRejected:
    def test_foreign_host_task_create_403(self, tmp_path):
        """Core reproduction: a mutation with a foreign Host AND the correct
        X-Studio-Request header must be rejected. Before the fix it succeeded
        (only Origin/Referer were checked), so the task was created."""
        client, _ = make_client(tmp_path, demo=True)
        response = client.post(
            "/api/tasks",
            json={"raw_request": "Проверка чужого Host на мутации."},
            headers={"X-Studio-Request": "1", "Host": FOREIGN_HOST},
        )
        assert response.status_code == 403
        # Nothing was created.
        assert client.get("/api/tasks").json()["tasks"] == []

    def test_foreign_host_connection_create_403(self, tmp_path):
        client, _ = make_client(tmp_path, demo=False)
        response = client.post(
            "/api/connections",
            json={"name": "Чужой Host", "base_url": "https://x.invalid/v1"},
            headers={"X-Studio-Request": "1", "Host": FOREIGN_HOST},
        )
        assert response.status_code == 403
        assert client.get("/api/connections").json()["connections"] == []

    def test_foreign_host_even_with_valid_origin_403(self, tmp_path):
        """Host check is independent: a valid Origin + X-Studio-Request do
        not rescue a request whose Host is foreign."""
        client, _ = make_client(tmp_path, demo=True)
        response = client.post(
            "/api/tasks",
            json={"raw_request": "Проверка комбинации заголовков."},
            headers={
                "X-Studio-Request": "1",
                "Origin": f"http://127.0.0.1:{PORT}",
                "Host": FOREIGN_HOST,
            },
        )
        assert response.status_code == 403

    def test_valid_host_foreign_origin_still_403(self, tmp_path):
        """The Origin/Referer logic for mutations is unchanged."""
        client, _ = make_client(tmp_path, demo=True)
        response = client.post(
            "/api/tasks",
            json={"raw_request": "Проверка Origin."},
            headers={"X-Studio-Request": "1", "Origin": "http://evil.example.com"},
        )
        assert response.status_code == 403


# ---------------------------------------------------------------------------
# Negative: Host is mandatory (HTTP/1.1)
# ---------------------------------------------------------------------------

class TestHostMandatory:
    def test_empty_host_403(self, tmp_path):
        """HTTP/1.1 requires Host. TestClient cannot fully omit the header
        (the transport always sends the base_url authority), so an EMPTY
        Host value is the closest faithful imitation of a missing header."""
        client, _ = make_client(tmp_path, demo=True)
        response = client.get("/api/state", headers={"Host": ""})
        assert response.status_code == 403


# ---------------------------------------------------------------------------
# Positive: loopback hosts, any port
# ---------------------------------------------------------------------------

class TestLoopbackHostsAllowed:
    @pytest.mark.parametrize("host", [
        "127.0.0.1:8765",
        "127.0.0.1",           # no port (default scheme port)
        "localhost:8765",
        "localhost",
        "LOCALHOST:8765",      # case-insensitive
        "127.0.0.1:8899",      # port different from the configured one
    ])
    def test_loopback_host_200(self, tmp_path, host):
        client, _ = make_client(tmp_path, demo=True)
        response = client.get("/api/state", headers={"Host": host})
        assert response.status_code == 200
        assert response.json()["app"] == "GEPA-Prompt-Studio-RU"

    def test_dynamic_port_full_flow(self, tmp_path):
        """A launcher may bind a dynamic port: the configured port and the
        Host port need not match, and the same-port Origin is accepted."""
        client, _ = make_client(tmp_path, demo=True,
                                app_port=8765, client_port=8899)
        state = client.get("/api/state")
        assert state.status_code == 200  # Host 127.0.0.1:8899 accepted
        created = client.post(
            "/api/tasks",
            json={"raw_request": "Проверка динамического порта."},
            headers={"X-Studio-Request": "1", "Origin": "http://127.0.0.1:8899"},
        )
        assert created.status_code == 200
        task_id = created.json()["task_id"]
        assert client.get(f"/api/tasks/{task_id}").status_code == 200


# ---------------------------------------------------------------------------
# Negative: only the EXACT loopback names are allowed
# ---------------------------------------------------------------------------

class TestHostNamesExact:
    @pytest.mark.parametrize("host", [
        "review.example.invalid:8765",
        "127.0.0.2:8765",         # a neighbour loopback address is NOT allowed
        "sub.localhost:8765",     # only exact names, not subdomains
        "127.0.0.1.evil.com:8765",
        "example.com",            # no port, foreign host
    ])
    def test_non_loopback_host_403(self, tmp_path, host):
        client, _ = make_client(tmp_path, demo=True)
        response = client.get("/api/state", headers={"Host": host})
        assert response.status_code == 403


# ---------------------------------------------------------------------------
# F3 (review 2026-12-24): malformed Host values must be rejected BEFORE any
# (lenient) URL parsing — a real browser never sends a Host with whitespace,
# userinfo ('@') or non-ASCII characters, and strip/urlsplit would silently
# normalize such values into an allowed one.
# ---------------------------------------------------------------------------

class TestMalformedHostRejected:
    @pytest.mark.parametrize("host", [
        "evil@127.0.0.1",            # userinfo — urlsplit hides it in .username
        "evil.com@127.0.0.1:8765",
        "127.0.0.1\t",               # trailing tab — stripped away otherwise
        " 127.0.0.1",                # leading space — stripped away otherwise
        "127.0.0.1 ",                # trailing space
        "127.0.0.1\t evil.com",      # internal whitespace
    ])
    def test_host_with_specials_403(self, tmp_path, host):
        client, _ = make_client(tmp_path, demo=True)
        response = client.get("/api/state", headers={"Host": host})
        assert response.status_code == 403

    def test_host_non_ascii_403(self, tmp_path):
        # httpx refuses non-ASCII str header values, so send raw bytes —
        # the server decodes them and must still reject.
        client, _ = make_client(tmp_path, demo=True)
        response = client.get("/api/state",
                              headers={"Host": b"127.0.0.1\xc3\xa9"})
        assert response.status_code == 403


# ---------------------------------------------------------------------------
# F2 (review 2026-12-24): Origin/Referer with a MALFORMED port raised
# ValueError in _same_origin (parts.port accessed outside try) → 500;
# a malformed source must simply be rejected with 403.
# ---------------------------------------------------------------------------

class TestWeirdOriginPort:
    def test_origin_malformed_port_403(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        response = client.post(
            "/api/tasks",
            json={"raw_request": "Проверка Origin с некорректным портом."},
            headers={"X-Studio-Request": "1",
                     "Origin": "http://127.0.0.1:8765.evil.com"},
        )
        assert response.status_code == 403
        # Nothing was created.
        assert client.get("/api/tasks").json()["tasks"] == []

    def test_referer_malformed_port_403(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        response = client.post(
            "/api/tasks",
            json={"raw_request": "Проверка Referer с некорректным портом."},
            headers={"X-Studio-Request": "1",
                     "Referer": "http://127.0.0.1:8765.evil.com/page"},
        )
        assert response.status_code == 403

    def test_origin_port_out_of_range_403(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        response = client.post(
            "/api/tasks",
            json={"raw_request": "Проверка Origin с портом вне диапазона."},
            headers={"X-Studio-Request": "1",
                     "Origin": "http://127.0.0.1:99999"},
        )
        assert response.status_code == 403
