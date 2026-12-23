"""Connections CRUD API (defect fix 2026-12-24): auth_header_name support,
strict bodies (extra="forbid") and PATCH null semantics.

Reproductions (must fail on the pre-fix HEAD):
- POST /api/connections with auth_type=custom_header + auth_header_name →
  400: the body schema had no auth_header_name field, so the value was
  silently dropped and the store validation demanded it back;
- PATCH {"max_cost_usd": null} → 400 «Нечего обновлять»: the update loop
  skipped null values instead of clearing the optional field;
- unknown body fields were silently ignored instead of answered 400.

Secrets policy (unchanged): secret values go only through the SecretStore
and never appear in any response.
"""

import json

import pytest
from fastapi.testclient import TestClient

from gepa_studio.app import create_app
from gepa_studio.connections import ConnectionStore
from gepa_studio.secrets import FileSecretStore

PORT = 8765
SECRET_KEY = "sk-CONNECTIONS-TEST-5555"
COMPANY_SECRET = "company-secret-9876"


def make_client(tmp_path, *, demo: bool = False):
    data_dir = tmp_path / ".gepa_studio"
    app = create_app(
        data_dir=data_dir, demo_mode=demo, port=PORT,
        secret_store=FileSecretStore(data_dir / "secrets.json"),
    )
    return TestClient(app, base_url=f"http://127.0.0.1:{PORT}"), data_dir


def sec_post(client, url, payload=None):
    return client.post(url, json=payload, headers={
        "X-Studio-Request": "1", "Origin": f"http://127.0.0.1:{PORT}",
    })


def sec_patch(client, url, payload):
    return client.patch(url, json=payload, headers={
        "X-Studio-Request": "1", "Origin": f"http://127.0.0.1:{PORT}",
    })


def sec_raw_post(client, url, body_text):
    """POST a RAW JSON body (stdlib json.dumps allows NaN/Infinity literals
    that httpx's json= encoder forbids — exactly how a crafted request
    reaches the server)."""
    return client.post(url, content=body_text, headers={
        "X-Studio-Request": "1", "Origin": f"http://127.0.0.1:{PORT}",
        "Content-Type": "application/json",
    })


def sec_raw_patch(client, url, body_text):
    return client.patch(url, content=body_text, headers={
        "X-Studio-Request": "1", "Origin": f"http://127.0.0.1:{PORT}",
        "Content-Type": "application/json",
    })


def base_body(**overrides):
    body = {
        "name": "Подключение для теста",
        "base_url": "https://api.example.com/v1",
        "default_model": "test-model",
    }
    body.update(overrides)
    return body


def store_for(data_dir):
    """Legacy construction (root only) — works before AND after the fix:
    for data_dir = <tmp>/.gepa_studio the root form resolves to data_dir.
    The explicit FileSecretStore must match the app's store (DPAPI refuses
    to read a plaintext file)."""
    return ConnectionStore(
        root=data_dir.parent,
        secret_store=FileSecretStore(data_dir / "secrets.json"),
    )


# ---------------------------------------------------------------------------
# custom_header: auth_header_name in create and responses (reproduction A)
# ---------------------------------------------------------------------------

class TestCustomHeaderAuth:
    def test_create_custom_header_with_header_name(self, tmp_path):
        client, data_dir = make_client(tmp_path)
        created = sec_post(client, "/api/connections", base_body(
            auth_type="custom_header",
            auth_header_name="X-Company-Key",
            secret_headers={"X-Company-Key": COMPANY_SECRET},
        ))
        assert created.status_code == 201
        item = created.json()
        assert item["auth_type"] == "custom_header"
        assert item["auth_header_name"] == "X-Company-Key"
        # The secret VALUE never comes back.
        assert COMPANY_SECRET not in created.text

        listed = client.get("/api/connections").json()["connections"]
        assert listed[0]["auth_type"] == "custom_header"
        assert listed[0]["auth_header_name"] == "X-Company-Key"
        assert COMPANY_SECRET not in json.dumps(listed)

        # The value is resolvable only via the SecretStore; the header NAME
        # is stored in the connection config itself.
        store = store_for(data_dir)
        assert store.get_secret_headers(item["id"]) == {"X-Company-Key": COMPANY_SECRET}
        assert store.get(item["id"]).auth_header_name == "X-Company-Key"

    def test_create_custom_header_without_name_400(self, tmp_path):
        client, _ = make_client(tmp_path)
        created = sec_post(client, "/api/connections", base_body(
            auth_type="custom_header",
        ))
        assert created.status_code == 400
        assert "custom_header" in created.json()["detail"]


# ---------------------------------------------------------------------------
# All four auth types create correctly
# ---------------------------------------------------------------------------

class TestAllAuthTypes:
    @pytest.mark.parametrize("case", [
        pytest.param({"auth_type": "bearer", "api_key": SECRET_KEY}, id="bearer"),
        pytest.param({"auth_type": "x_api_key", "api_key": SECRET_KEY}, id="x_api_key"),
        pytest.param({
            "auth_type": "custom_header",
            "auth_header_name": "X-Company-Key",
            "secret_headers": {"X-Company-Key": COMPANY_SECRET},
        }, id="custom_header"),
        pytest.param({"auth_type": "none"}, id="none"),
    ])
    def test_auth_type_create(self, tmp_path, case):
        client, data_dir = make_client(tmp_path)
        created = sec_post(client, "/api/connections", base_body(**case))
        assert created.status_code == 201
        item = created.json()
        assert item["auth_type"] == case["auth_type"]
        if "auth_header_name" in case:
            assert item["auth_header_name"] == case["auth_header_name"]
        else:
            assert item["auth_header_name"] is None
        assert item["has_api_key"] is ("api_key" in case)
        # Secret values are never returned.
        assert SECRET_KEY not in created.text
        assert COMPANY_SECRET not in created.text


# ---------------------------------------------------------------------------
# Unknown fields → 400 (extra="forbid"), not silent ignoring
# ---------------------------------------------------------------------------

class TestUnknownFieldsRejected:
    def test_create_unknown_field_400(self, tmp_path):
        client, _ = make_client(tmp_path)
        created = sec_post(client, "/api/connections",
                           base_body(bogus_field="значение"))
        assert created.status_code == 400
        detail = created.json()["detail"]
        assert isinstance(detail, str) and detail
        # Nothing was created.
        assert client.get("/api/connections").json()["connections"] == []

    def test_patch_unknown_field_400(self, tmp_path):
        client, _ = make_client(tmp_path)
        connection_id = sec_post(client, "/api/connections", base_body()).json()["id"]
        response = sec_patch(client, f"/api/connections/{connection_id}",
                             {"bogus_field": 1})
        assert response.status_code == 400
        detail = response.json()["detail"]
        assert isinstance(detail, str) and detail


# ---------------------------------------------------------------------------
# PATCH null semantics (reproduction B)
# ---------------------------------------------------------------------------

class TestPatchNullSemantics:
    def test_patch_max_cost_null_clears(self, tmp_path):
        """Reproduction: PATCH null used to answer 400 «Нечего обновлять»
        instead of clearing the limit."""
        client, _ = make_client(tmp_path)
        connection_id = sec_post(client, "/api/connections",
                                 base_body(max_cost_usd=5.0)).json()["id"]
        assert client.get("/api/connections").json()["connections"][0]["max_cost_usd"] == 5.0

        cleared = sec_patch(client, f"/api/connections/{connection_id}",
                            {"max_cost_usd": None})
        assert cleared.status_code == 200
        assert cleared.json()["max_cost_usd"] is None
        # Still cleared after a fresh read (persistence).
        again = client.get("/api/connections").json()["connections"][0]
        assert again["max_cost_usd"] is None

    def test_patch_set_then_clear_all_optional_fields(self, tmp_path):
        client, data_dir = make_client(tmp_path)
        connection_id = sec_post(client, "/api/connections", base_body(
            max_cost_usd=2.0, max_calls=10, price_input_per_1m=0.5,
            price_output_per_1m=1.5, temperature=0.7, max_tokens=2048,
            context_window=8192, max_retries=5,
        )).json()["id"]

        values = {
            "max_cost_usd": 3.5, "max_calls": 7, "price_input_per_1m": 0.1,
            "price_output_per_1m": 0.2, "temperature": 0.1, "max_tokens": 256,
            "context_window": 1024, "max_retries": 1,
        }
        for field, value in values.items():
            updated = sec_patch(client, f"/api/connections/{connection_id}",
                                {field: value})
            assert updated.status_code == 200, field

        for field in values:
            cleared = sec_patch(client, f"/api/connections/{connection_id}",
                                {field: None})
            assert cleared.status_code == 200, field

        # Cleared values are None in the store (the public item exposes only
        # part of the config; the store is the source of truth).
        cfg = store_for(data_dir).get(connection_id)
        for field in values:
            assert getattr(cfg, field) is None, field

    def test_patch_required_field_null_400(self, tmp_path):
        client, _ = make_client(tmp_path)
        connection_id = sec_post(client, "/api/connections", base_body()).json()["id"]
        for field in ("name", "provider", "base_url", "default_model",
                      "auth_type", "enabled"):
            response = sec_patch(client, f"/api/connections/{connection_id}",
                                 {field: None})
            assert response.status_code == 400, field
            detail = response.json()["detail"]
            assert "обязатель" in detail, (field, detail)

    def test_patch_non_clearable_field_null_400(self, tmp_path):
        """timeout_seconds and safe_headers are NOT in the clearable set:
        null for them is an explicit error, not a silent no-op."""
        client, _ = make_client(tmp_path)
        connection_id = sec_post(client, "/api/connections", base_body()).json()["id"]
        for field in ("timeout_seconds", "safe_headers"):
            response = sec_patch(client, f"/api/connections/{connection_id}",
                                 {field: None})
            assert response.status_code == 400, field

    def test_patch_empty_body_400(self, tmp_path):
        client, _ = make_client(tmp_path)
        connection_id = sec_post(client, "/api/connections", base_body()).json()["id"]
        response = sec_patch(client, f"/api/connections/{connection_id}", {})
        assert response.status_code == 400
        assert "Нечего обновлять" in response.json()["detail"]

    def test_patch_regular_values_still_work(self, tmp_path):
        client, _ = make_client(tmp_path)
        connection_id = sec_post(client, "/api/connections",
                                 base_body(max_cost_usd=5.0)).json()["id"]
        response = sec_patch(client, f"/api/connections/{connection_id}",
                             {"max_cost_usd": 7.5, "max_calls": 3})
        assert response.status_code == 200
        item = response.json()
        assert item["max_cost_usd"] == 7.5
        assert item["max_calls"] == 3


# ---------------------------------------------------------------------------
# auth_header_name in PATCH
# ---------------------------------------------------------------------------

class TestAuthHeaderNamePatch:
    def test_patch_auth_header_name_value(self, tmp_path):
        client, _ = make_client(tmp_path)
        connection_id = sec_post(client, "/api/connections", base_body(
            auth_type="custom_header", auth_header_name="X-Old-Key",
            secret_headers={"X-Old-Key": COMPANY_SECRET},
        )).json()["id"]

        renamed = sec_patch(client, f"/api/connections/{connection_id}",
                            {"auth_header_name": "X-New-Key"})
        assert renamed.status_code == 200
        assert renamed.json()["auth_header_name"] == "X-New-Key"

    def test_patch_auth_header_name_null_on_custom_header_400(self, tmp_path):
        """custom_header REQUIRES the header name: clearing it is rejected."""
        client, _ = make_client(tmp_path)
        connection_id = sec_post(client, "/api/connections", base_body(
            auth_type="custom_header", auth_header_name="X-Company-Key",
            secret_headers={"X-Company-Key": COMPANY_SECRET},
        )).json()["id"]
        cleared = sec_patch(client, f"/api/connections/{connection_id}",
                            {"auth_header_name": None})
        assert cleared.status_code == 400
        assert "custom_header" in cleared.json()["detail"]

    def test_patch_auth_header_name_null_on_bearer_ok(self, tmp_path):
        client, _ = make_client(tmp_path)
        connection_id = sec_post(client, "/api/connections", base_body(
            auth_type="bearer", auth_header_name="X-Extra",
        )).json()["id"]
        cleared = sec_patch(client, f"/api/connections/{connection_id}",
                            {"auth_header_name": None})
        assert cleared.status_code == 200
        assert cleared.json()["auth_header_name"] is None

    def test_patch_auth_type_to_custom_header_without_name_400(self, tmp_path):
        client, _ = make_client(tmp_path)
        connection_id = sec_post(client, "/api/connections",
                                 base_body(auth_type="bearer")).json()["id"]
        response = sec_patch(client, f"/api/connections/{connection_id}",
                             {"auth_type": "custom_header"})
        assert response.status_code == 400
        assert "custom_header" in response.json()["detail"]


# ---------------------------------------------------------------------------
# F1 (review 2026-12-24): NaN/Infinity must be rejected — pydantic's
# Optional[float] accepts them and the old validate() only checked < 0
# (NaN < 0 is False), so a NaN record was STORED and every subsequent
# GET /api/connections died with 500 (JSON cannot render NaN).
# ---------------------------------------------------------------------------

class TestFiniteNumbers:
    @pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
    def test_post_max_cost_non_finite_400(self, tmp_path, literal):
        client, data_dir = make_client(tmp_path)
        body = json.dumps({
            "name": "F1", "base_url": "https://x.example.com/v1",
            "max_cost_usd": float(literal),
        })
        response = sec_raw_post(client, "/api/connections", body)
        assert response.status_code == 400
        detail = response.json()["detail"]
        assert isinstance(detail, str) and detail
        # Nothing was stored: the list keeps working...
        assert client.get("/api/connections").status_code == 200
        assert client.get("/api/connections").json()["connections"] == []
        # ...and the store file stays strict JSON (no NaN/Infinity literals).
        store_file = data_dir / "connections.json"
        if store_file.exists():
            text = store_file.read_text(encoding="utf-8")
            assert "NaN" not in text and "Infinity" not in text

    def test_post_max_cost_huge_exponent_400(self, tmp_path):
        """1e400 is VALID strict JSON but parses to Infinity."""
        client, _ = make_client(tmp_path)
        body = ('{"name": "F1", "base_url": "https://x.example.com/v1", '
                '"max_cost_usd": 1e400}')
        response = sec_raw_post(client, "/api/connections", body)
        assert response.status_code == 400
        assert client.get("/api/connections").status_code == 200
        assert client.get("/api/connections").json()["connections"] == []

    def test_patch_max_cost_non_finite_400(self, tmp_path):
        client, _ = make_client(tmp_path)
        connection_id = sec_post(client, "/api/connections", base_body()).json()["id"]
        for literal in ("NaN", "Infinity"):
            body = json.dumps({"max_cost_usd": float(literal)})
            response = sec_raw_patch(client, f"/api/connections/{connection_id}", body)
            assert response.status_code == 400, literal
        # The stored value is unchanged (still absent), list still works.
        assert client.get("/api/connections").json()["connections"][0]["max_cost_usd"] is None
        assert client.get("/api/connections").status_code == 200

    def test_post_timeout_non_finite_400(self, tmp_path):
        client, _ = make_client(tmp_path)
        body = json.dumps({"name": "T", "base_url": "https://x.example.com/v1",
                           "timeout_seconds": float("nan")})
        response = sec_raw_post(client, "/api/connections", body)
        assert response.status_code == 400
        assert "Таймаут" in response.json()["detail"]
        assert client.get("/api/connections").status_code == 200

    def test_post_temperature_non_finite_400(self, tmp_path):
        client, _ = make_client(tmp_path)
        for literal in ("NaN", "Infinity"):
            body = json.dumps({"name": "T2", "base_url": "https://x.example.com/v1",
                               "temperature": float(literal)})
            response = sec_raw_post(client, "/api/connections", body)
            assert response.status_code == 400, literal
        assert client.get("/api/connections").status_code == 200


# ---------------------------------------------------------------------------
# F5 (review 2026-12-24): a whitespace-only api_key must be rejected like
# in POST /key, not silently stored as has_api_key=true.
# ---------------------------------------------------------------------------

class TestApiKeyWhitespace:
    @pytest.mark.parametrize("bad_key", ["   ", "", "\t"])
    def test_post_blank_key_400(self, tmp_path, bad_key):
        client, _ = make_client(tmp_path)
        response = sec_post(client, "/api/connections", base_body(api_key=bad_key))
        assert response.status_code == 400
        assert "Ключ" in response.json()["detail"]
        # Nothing was created.
        assert client.get("/api/connections").json()["connections"] == []

    def test_post_without_key_ok(self, tmp_path):
        client, _ = make_client(tmp_path)
        response = sec_post(client, "/api/connections", base_body())
        assert response.status_code == 201
        assert response.json()["has_api_key"] is False

    def test_post_valid_key_ok(self, tmp_path):
        client, _ = make_client(tmp_path)
        response = sec_post(client, "/api/connections", base_body(api_key=SECRET_KEY))
        assert response.status_code == 201
        assert response.json()["has_api_key"] is True


# ---------------------------------------------------------------------------
# F4 (review 2026-12-24): the custom-header secret lives under a ref
# derived from the header NAME; renaming auth_header_name must migrate it.
# ---------------------------------------------------------------------------

class TestAuthHeaderRenameMigration:
    def test_rename_migrates_secret(self, tmp_path):
        client, data_dir = make_client(tmp_path)
        created = sec_post(client, "/api/connections", base_body(
            auth_type="custom_header", auth_header_name="X-Old-Key",
            secret_headers={"X-Old-Key": COMPANY_SECRET},
        ))
        connection_id = created.json()["id"]

        renamed = sec_patch(client, f"/api/connections/{connection_id}",
                            {"auth_header_name": "X-New-Key"})
        assert renamed.status_code == 200
        assert renamed.json()["auth_header_name"] == "X-New-Key"

        store = store_for(data_dir)
        cfg = store.get(connection_id)
        # The entry is re-keyed to the new header name...
        assert set(cfg.secret_headers) == {"X-New-Key"}
        # ...the VALUE resolves under the new ref...
        assert store.get_secret_headers(connection_id) == {"X-New-Key": COMPANY_SECRET}
        # ...and the old ref is gone from the SecretStore.
        old_ref = f"{connection_id}:header:x-old-key"
        assert store.secrets.get_secret(old_ref) is None

    def test_rename_without_secret_entry_ok(self, tmp_path):
        client, _ = make_client(tmp_path)
        connection_id = sec_post(client, "/api/connections", base_body(
            auth_type="bearer", auth_header_name="X-Extra",
        )).json()["id"]
        renamed = sec_patch(client, f"/api/connections/{connection_id}",
                            {"auth_header_name": "X-Other"})
        assert renamed.status_code == 200
        assert renamed.json()["auth_header_name"] == "X-Other"


# ---------------------------------------------------------------------------
# Secrets never appear in responses
# ---------------------------------------------------------------------------

class TestSecretHygiene:
    def test_secret_headers_and_key_not_returned(self, tmp_path):
        client, data_dir = make_client(tmp_path)
        created = sec_post(client, "/api/connections", base_body(
            auth_type="custom_header", auth_header_name="X-Company-Key",
            secret_headers={"X-Company-Key": COMPANY_SECRET},
            api_key=SECRET_KEY,
        ))
        assert created.status_code == 201
        connection_id = created.json()["id"]
        for response in (
            created,
            client.get("/api/connections"),
            client.get(f"/api/models?connection_id={connection_id}"),
        ):
            assert COMPANY_SECRET not in response.text
            assert SECRET_KEY not in response.text

        # The values ARE stored and resolvable via the SecretStore.
        store = store_for(data_dir)
        assert store.get_secret_headers(connection_id)["X-Company-Key"] == COMPANY_SECRET
        assert store.get_api_key(connection_id) == SECRET_KEY
