"""Task C tests: manual model management API (app/models_api.py).

Covers (contract «Задача C» in .dev_contracts2.md):
- module app/models_api.py exists with register_models_routes(app);
- POST /api/connections/{cid}/models → 201, entry with availability unknown,
  added_manually=True, max_cost_usd;
- PATCH model: enabled / is_primary / max_cost_usd (explicit null REMOVES the
  limit, absent fields stay untouched, empty body → 400);
- POST roles: 6 known roles assign/unassign; unknown role → 400 RU;
- DELETE model; unknown model/connection → 404;
- persistence: a NEW create_app over the same data_dir keeps models with
  enabled/primary/roles/limit intact;
- demo connections are read-only (400 with a Russian «только для просмотра»
  message) for every mutation;
- mutations still require X-Studio-Request (middleware handles it);
- duplicate add → 400 with a clear Russian message (fixed choice: explicit
  error, not silent idempotency).

The router registration is done here the same way the coordinator will do it
in main.py (register_models_routes(app) reading context from app.state.context);
if create_app already registers the routes, the helper does nothing — the
tests stay green after the coordinator's 2-line integration.
"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from gepa_studio.app import create_app
from gepa_studio.secrets import FileSecretStore

PORT = 8765


# ---------------------------------------------------------------------------
# Helpers (same client pattern as test_app_api.make_client)
# ---------------------------------------------------------------------------

def _has_models_routes(app) -> bool:
    for route in app.routes:
        path = getattr(route, "path", "")
        methods = getattr(route, "methods", set()) or set()
        if path == "/api/connections/{connection_id}/models" and "POST" in methods:
            return True
    return False


def _register_models_routes(app) -> None:
    # Lazy import: on HEAD (before the fix) the module does not exist, so the
    # router is simply not registered here and every endpoint test below fails
    # with 404 — the exact defect (the models API is not implemented). The
    # dedicated TestModuleExists test fails with ModuleNotFoundError instead.
    try:
        from gepa_studio.app.models_api import register_models_routes
    except ImportError:
        return
    if not _has_models_routes(app):
        register_models_routes(app)


def make_client(tmp_path, *, demo: bool = False, data_dir=None, port: int = PORT):
    resolved = data_dir if data_dir is not None else tmp_path / ".gepa_studio"
    secret_store = FileSecretStore(resolved / "secrets.json")
    app = create_app(
        data_dir=resolved, demo_mode=demo, port=port,
        secret_store=secret_store,
    )
    _register_models_routes(app)
    # base_url → Host 127.0.0.1:<port>, same origin as the real local UI.
    return TestClient(app, base_url=f"http://127.0.0.1:{port}"), resolved


def sec(client: TestClient, method: str, url: str, json_body=None):
    return client.request(
        method, url, json=json_body,
        headers={
            "X-Studio-Request": "1",
            "Origin": f"http://127.0.0.1:{PORT}",
        },
    )


def create_connection(client: TestClient, name: str = "Шлюз теста") -> str:
    response = sec(client, "POST", "/api/connections", {
        "name": name,
        "provider": "custom",
        "base_url": "https://gateway.example.com/v1",
        "default_model": "base-model",
        "auth_type": "none",
    })
    assert response.status_code == 201, response.text
    return response.json()["id"]


def add_model(client: TestClient, cid: str, model_id: str, **extra):
    body = {"model_id": model_id}
    body.update(extra)
    return sec(client, "POST", f"/api/connections/{cid}/models", body)


def get_models(client: TestClient, cid: str):
    response = client.get(f"/api/models?connection_id={cid}")
    assert response.status_code == 200, response.text
    return response.json()["models"]


# ---------------------------------------------------------------------------
# Module existence (clean reproduction on HEAD)
# ---------------------------------------------------------------------------

class TestModuleExists:
    def test_models_api_module_and_register_function(self):
        from gepa_studio.app import models_api  # noqa: F401

        assert callable(models_api.register_models_routes)


# ---------------------------------------------------------------------------
# POST /api/connections/{cid}/models
# ---------------------------------------------------------------------------

class TestAddModel:
    def test_add_model_201_entry_shape(self, tmp_path):
        client, _ = make_client(tmp_path)
        cid = create_connection(client)
        response = add_model(client, cid, "my-model-1", max_cost_usd=1.5)
        assert response.status_code == 201, response.text
        entry = response.json()
        assert entry["model_id"] == "my-model-1"
        assert entry["connection_id"] == cid
        assert entry["enabled"] is True
        assert entry["is_primary"] is False
        assert entry["is_fallback"] is False
        assert entry["roles"] == []
        assert entry["availability"] == "unknown"
        assert entry["added_manually"] is True
        assert entry["max_cost_usd"] == 1.5
        # The list endpoint (existing GET /api/models) returns it too.
        listed = get_models(client, cid)
        assert [m["model_id"] for m in listed] == ["my-model-1"]

    def test_add_model_availability_stays_unknown(self, tmp_path):
        client, _ = make_client(tmp_path)
        cid = create_connection(client)
        entry = add_model(client, cid, "unverified-model").json()
        # Manual addition NEVER confirms availability: no live calls exist.
        assert entry["availability"] == "unknown"
        assert entry["last_checked_at"] is None

    def test_add_model_persists_across_restart(self, tmp_path):
        client, data_dir = make_client(tmp_path)
        cid = create_connection(client)
        assert add_model(client, cid, "kept-model").status_code == 201
        # "Restart": a NEW app over the SAME data_dir.
        client2, _ = make_client(tmp_path, data_dir=data_dir)
        listed = get_models(client2, cid)
        assert [m["model_id"] for m in listed] == ["kept-model"]

    def test_add_model_empty_id_400_russian(self, tmp_path):
        client, _ = make_client(tmp_path)
        cid = create_connection(client)
        response = add_model(client, cid, "   ")
        assert response.status_code == 400
        assert response.json()["detail"]

    def test_add_model_negative_limit_400(self, tmp_path):
        client, _ = make_client(tmp_path)
        cid = create_connection(client)
        response = add_model(client, cid, "m", max_cost_usd=-1)
        assert response.status_code == 400

    def test_add_model_duplicate_400_clear_russian(self, tmp_path):
        client, _ = make_client(tmp_path)
        cid = create_connection(client)
        assert add_model(client, cid, "dup-model").status_code == 201
        response = add_model(client, cid, "dup-model")
        assert response.status_code == 400
        detail = response.json()["detail"]
        assert "уже" in detail.lower()
        # The registry keeps exactly one entry.
        assert len(get_models(client, cid)) == 1

    def test_add_model_unknown_connection_404(self, tmp_path):
        client, _ = make_client(tmp_path)
        response = add_model(client, "ghost", "m")
        assert response.status_code == 404

    def test_add_model_requires_x_studio_request(self, tmp_path):
        client, _ = make_client(tmp_path)
        cid = create_connection(client)
        response = client.post(
            f"/api/connections/{cid}/models", json={"model_id": "m"},
        )
        assert response.status_code == 403

    def test_add_model_unknown_field_400(self, tmp_path):
        # Unknown fields are rejected (extra="forbid"), never ignored.
        client, _ = make_client(tmp_path)
        cid = create_connection(client)
        response = add_model(client, cid, "m", bogus_field=1)
        assert response.status_code == 400

    def test_model_id_with_slash_is_addressable(self, tmp_path):
        # Provider-qualified ids like "openai/gpt-4o" must remain PATCH/DELETE
        # addressable (the routes use the :path converter for this reason).
        client, _ = make_client(tmp_path)
        cid = create_connection(client)
        added = add_model(client, cid, "openai/gpt-4o")
        assert added.status_code == 201, added.text
        patched = sec(client, "PATCH", f"/api/connections/{cid}/models/openai%2Fgpt-4o",
                      {"enabled": False})
        assert patched.status_code == 200, patched.text
        entry = [m for m in get_models(client, cid) if m["model_id"] == "openai/gpt-4o"][0]
        assert entry["enabled"] is False
        deleted = sec(client, "DELETE", f"/api/connections/{cid}/models/openai%2Fgpt-4o")
        assert deleted.status_code == 200, deleted.text
        assert get_models(client, cid) == []


# ---------------------------------------------------------------------------
# PATCH /api/connections/{cid}/models/{mid}
# ---------------------------------------------------------------------------

class TestPatchModel:
    def _setup_two_models(self, tmp_path):
        client, data_dir = make_client(tmp_path)
        cid = create_connection(client)
        add_model(client, cid, "model-a")
        add_model(client, cid, "model-b")
        return client, cid

    def test_patch_enabled_false_then_true(self, tmp_path):
        client, cid = self._setup_two_models(tmp_path)
        response = sec(client, "PATCH", f"/api/connections/{cid}/models/model-a",
                       {"enabled": False})
        assert response.status_code == 200, response.text
        entry = [m for m in get_models(client, cid) if m["model_id"] == "model-a"][0]
        assert entry["enabled"] is False
        sec(client, "PATCH", f"/api/connections/{cid}/models/model-a", {"enabled": True})
        entry = [m for m in get_models(client, cid) if m["model_id"] == "model-a"][0]
        assert entry["enabled"] is True

    def test_patch_primary_switches_within_connection(self, tmp_path):
        client, cid = self._setup_two_models(tmp_path)
        response = sec(client, "PATCH", f"/api/connections/{cid}/models/model-b",
                       {"is_primary": True})
        assert response.status_code == 200, response.text
        listed = {m["model_id"]: m for m in get_models(client, cid)}
        assert listed["model-b"]["is_primary"] is True
        assert listed["model-a"]["is_primary"] is False

    def test_patch_limit_null_removes_limit(self, tmp_path):
        client, cid = self._setup_two_models(tmp_path)
        add_model(client, cid, "limited", max_cost_usd=5.0)
        # Explicit null REMOVES the limit (absent vs null distinction).
        response = sec(client, "PATCH", f"/api/connections/{cid}/models/limited",
                       {"max_cost_usd": None})
        assert response.status_code == 200, response.text
        entry = [m for m in get_models(client, cid) if m["model_id"] == "limited"][0]
        assert entry["max_cost_usd"] is None

    def test_patch_limit_number_updates(self, tmp_path):
        client, cid = self._setup_two_models(tmp_path)
        response = sec(client, "PATCH", f"/api/connections/{cid}/models/model-a",
                       {"max_cost_usd": 0.25})
        assert response.status_code == 200
        entry = [m for m in get_models(client, cid) if m["model_id"] == "model-a"][0]
        assert entry["max_cost_usd"] == 0.25

    def test_patch_absent_fields_untouched(self, tmp_path):
        client, cid = self._setup_two_models(tmp_path)
        sec(client, "PATCH", f"/api/connections/{cid}/models/model-a",
            {"max_cost_usd": 2.0})
        sec(client, "PATCH", f"/api/connections/{cid}/models/model-a",
            {"enabled": False})
        entry = [m for m in get_models(client, cid) if m["model_id"] == "model-a"][0]
        # Only enabled changed; the limit was NOT reset by the absent field.
        assert entry["max_cost_usd"] == 2.0
        assert entry["enabled"] is False

    def test_patch_empty_body_400_russian(self, tmp_path):
        client, cid = self._setup_two_models(tmp_path)
        response = sec(client, "PATCH", f"/api/connections/{cid}/models/model-a", {})
        assert response.status_code == 400
        assert response.json()["detail"]

    def test_patch_unknown_model_404(self, tmp_path):
        client, cid = self._setup_two_models(tmp_path)
        response = sec(client, "PATCH", f"/api/connections/{cid}/models/ghost",
                       {"enabled": False})
        assert response.status_code == 404

    def test_patch_unknown_connection_404(self, tmp_path):
        client, _ = make_client(tmp_path)
        response = sec(client, "PATCH", "/api/connections/ghost/models/m",
                       {"enabled": False})
        assert response.status_code == 404

    def test_patch_negative_limit_400(self, tmp_path):
        client, cid = self._setup_two_models(tmp_path)
        response = sec(client, "PATCH", f"/api/connections/{cid}/models/model-a",
                       {"max_cost_usd": -3})
        assert response.status_code == 400

    def test_patch_invalid_limit_leaves_memory_and_disk_untouched(self, tmp_path):
        # Review F5: a PATCH that fails validation must not half-apply the
        # other fields — neither in memory (visible via GET) nor on disk.
        client, data_dir = make_client(tmp_path)
        cid = create_connection(client)
        add_model(client, cid, "model-a", max_cost_usd=2.0)
        response = sec(client, "PATCH", f"/api/connections/{cid}/models/model-a",
                       {"enabled": False, "max_cost_usd": -1})
        assert response.status_code == 400
        # Memory: the valid-looking enabled=false must NOT be applied.
        entry = [m for m in get_models(client, cid) if m["model_id"] == "model-a"][0]
        assert entry["enabled"] is True
        assert entry["max_cost_usd"] == 2.0
        # Disk: models.json still holds the original state.
        stored = json.loads((data_dir / "models.json").read_text(encoding="utf-8"))
        disk_entry = [m for m in stored["models"] if m["model_id"] == "model-a"][0]
        assert disk_entry["enabled"] is True
        assert disk_entry["max_cost_usd"] == 2.0


# ---------------------------------------------------------------------------
# POST /api/connections/{cid}/models/{mid}/roles
# ---------------------------------------------------------------------------

KNOWN_ROLES = (
    "task_model",
    "reflection_model",
    "evaluator_model",
    "vision_model",
    "audio_model",
    "prompt_generator_model",
)


class TestRoles:
    def _model(self, tmp_path):
        client, data_dir = make_client(tmp_path)
        cid = create_connection(client)
        add_model(client, cid, "role-model")
        return client, cid

    def test_assign_known_role(self, tmp_path):
        client, cid = self._model(tmp_path)
        response = sec(client, "POST", f"/api/connections/{cid}/models/role-model/roles",
                       {"role": "task_model", "assigned": True})
        assert response.status_code == 200, response.text
        entry = [m for m in get_models(client, cid) if m["model_id"] == "role-model"][0]
        assert "task_model" in entry["roles"]

    def test_unassign_role(self, tmp_path):
        client, cid = self._model(tmp_path)
        sec(client, "POST", f"/api/connections/{cid}/models/role-model/roles",
            {"role": "reflection_model", "assigned": True})
        response = sec(client, "POST", f"/api/connections/{cid}/models/role-model/roles",
                       {"role": "reflection_model", "assigned": False})
        assert response.status_code == 200
        entry = [m for m in get_models(client, cid) if m["model_id"] == "role-model"][0]
        assert "reflection_model" not in entry["roles"]

    def test_all_six_roles_accepted(self, tmp_path):
        client, cid = self._model(tmp_path)
        for role in KNOWN_ROLES:
            response = sec(client, "POST", f"/api/connections/{cid}/models/role-model/roles",
                           {"role": role, "assigned": True})
            assert response.status_code == 200, f"{role}: {response.text}"
        entry = [m for m in get_models(client, cid) if m["model_id"] == "role-model"][0]
        assert sorted(entry["roles"]) == sorted(KNOWN_ROLES)

    def test_unknown_role_400_russian(self, tmp_path):
        client, cid = self._model(tmp_path)
        response = sec(client, "POST", f"/api/connections/{cid}/models/role-model/roles",
                       {"role": "chief_model", "assigned": True})
        assert response.status_code == 400
        assert response.json()["detail"]

    def test_roles_unknown_model_404(self, tmp_path):
        client, cid = self._model(tmp_path)
        response = sec(client, "POST", f"/api/connections/{cid}/models/ghost/roles",
                       {"role": "task_model", "assigned": True})
        assert response.status_code == 404

    def test_roles_for_slash_model_id(self, tmp_path):
        # Provider-qualified ids must be addressable on the ROLES endpoint too
        # (review F2): plain {model_id} made POST .../models/a/b/roles fall
        # through to the PATCH/DELETE :path routes → 405 «Method Not Allowed».
        client, cid = self._model(tmp_path)
        add_model(client, cid, "openai/gpt-4o")
        url = f"/api/connections/{cid}/models/openai%2Fgpt-4o/roles"
        assign = sec(client, "POST", url, {"role": "task_model", "assigned": True})
        assert assign.status_code == 200, assign.text
        entry = [m for m in get_models(client, cid) if m["model_id"] == "openai/gpt-4o"][0]
        assert "task_model" in entry["roles"]
        unassign = sec(client, "POST", url, {"role": "task_model", "assigned": False})
        assert unassign.status_code == 200, unassign.text
        entry = [m for m in get_models(client, cid) if m["model_id"] == "openai/gpt-4o"][0]
        assert "task_model" not in entry["roles"]


# ---------------------------------------------------------------------------
# DELETE /api/connections/{cid}/models/{mid}
# ---------------------------------------------------------------------------

class TestDeleteModel:
    def test_delete_model(self, tmp_path):
        client, _ = make_client(tmp_path)
        cid = create_connection(client)
        add_model(client, cid, "doomed")
        response = sec(client, "DELETE", f"/api/connections/{cid}/models/doomed")
        assert response.status_code == 200, response.text
        assert get_models(client, cid) == []
        # Second delete: the entry is already gone → 404.
        assert sec(client, "DELETE", f"/api/connections/{cid}/models/doomed").status_code == 404

    def test_delete_unknown_model_404(self, tmp_path):
        client, _ = make_client(tmp_path)
        cid = create_connection(client)
        assert sec(client, "DELETE", f"/api/connections/{cid}/models/ghost").status_code == 404

    def test_delete_unknown_connection_404(self, tmp_path):
        client, _ = make_client(tmp_path)
        assert sec(client, "DELETE", "/api/connections/ghost/models/m").status_code == 404


# ---------------------------------------------------------------------------
# Persistence of the full entry state across a "restart"
# ---------------------------------------------------------------------------

class TestPersistenceAcrossRestart:
    def test_full_entry_state_survives_restart(self, tmp_path):
        client, data_dir = make_client(tmp_path)
        cid = create_connection(client)
        add_model(client, cid, "state-model", max_cost_usd=2.5)
        sec(client, "PATCH", f"/api/connections/{cid}/models/state-model",
            {"enabled": False, "is_primary": True})
        sec(client, "POST", f"/api/connections/{cid}/models/state-model/roles",
            {"role": "evaluator_model", "assigned": True})

        client2, _ = make_client(tmp_path, data_dir=data_dir)
        entry = [m for m in get_models(client2, cid) if m["model_id"] == "state-model"][0]
        assert entry["enabled"] is False
        assert entry["is_primary"] is True
        assert entry["roles"] == ["evaluator_model"]
        assert entry["max_cost_usd"] == 2.5
        assert entry["availability"] == "unknown"


# ---------------------------------------------------------------------------
# Demo connections: read-only models
# ---------------------------------------------------------------------------

class TestDemoConnectionsReadOnly:
    def test_demo_model_mutations_400(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        url_base = "/api/connections/demo-task/models"
        add = sec(client, "POST", url_base, {"model_id": "x"})
        assert add.status_code == 400
        detail = add.json()["detail"]
        assert "просмотра" in detail

        patch = sec(client, "PATCH", f"{url_base}/demo-model", {"enabled": False})
        assert patch.status_code == 400
        assert "просмотра" in patch.json()["detail"]

        roles = sec(client, "POST", f"{url_base}/demo-model/roles",
                    {"role": "task_model", "assigned": True})
        assert roles.status_code == 400
        assert "просмотра" in roles.json()["detail"]

        delete = sec(client, "DELETE", f"{url_base}/demo-model")
        assert delete.status_code == 400
        assert "просмотра" in delete.json()["detail"]

        # Reading demo models still works (existing GET endpoint).
        models = get_models(client, "demo-task")
        assert models[0]["model_id"] == "demo-model"

    def test_demo_ids_rejected_outside_demo_mode_too(self, tmp_path):
        client, _ = make_client(tmp_path, demo=False)
        response = sec(client, "POST", "/api/connections/demo-task/models",
                       {"model_id": "x"})
        assert response.status_code == 400
