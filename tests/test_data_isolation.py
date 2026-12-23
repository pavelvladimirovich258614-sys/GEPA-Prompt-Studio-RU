"""data_dir isolation for the local studio app (defect fix 2026-12-24).

Before the fix create_app passed ``root=data_dir.parent`` to ConnectionStore,
so the connections dir was ALWAYS <parent>/.gepa_studio: two apps with data
dirs ROOT/a and ROOT/b shared ONE store at ROOT/.gepa_studio — a connection
created in app "a" was visible (and editable/deletable) in app "b".

The fix: ConnectionStore gets an additive ``directory`` parameter and
create_app passes ``directory=data_dir``, so connections/secrets live INSIDE
the app's own data dir. The standard layout (data_dir = .../.gepa_studio)
keeps working exactly as before.
"""

from fastapi.testclient import TestClient

from gepa_studio.app import create_app
from gepa_studio.secrets import FileSecretStore

PORT = 8765
SECRET_KEY = "sk-ISOLATION-TEST-0001"


def make_client_for(data_dir, *, demo: bool = False, port: int = PORT):
    data_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(
        data_dir=data_dir, demo_mode=demo, port=port,
        secret_store=FileSecretStore(data_dir / "secrets.json"),
    )
    return TestClient(app, base_url=f"http://127.0.0.1:{port}")


def sec(client, method: str, url: str, payload=None):
    return client.request(
        method, url, json=payload,
        headers={"X-Studio-Request": "1", "Origin": f"http://127.0.0.1:{port_of(client)}"},
    )


def port_of(client) -> int:
    # The base_url port is the port the "browser" used (mirrors make_client).
    return client.base_url.port


# ---------------------------------------------------------------------------
# Reproduction: two apps, ROOT/a and ROOT/b
# ---------------------------------------------------------------------------

class TestTwoAppsIsolated:
    def test_connection_in_a_not_visible_in_b(self, tmp_path):
        """Reproduction: ROOT/a and ROOT/b used to share ROOT/.gepa_studio,
        so a connection created in "a" appeared in "b" too."""
        root = tmp_path / "root"
        client_a = make_client_for(root / "a")
        client_b = make_client_for(root / "b")

        created = sec(client_a, "POST", "/api/connections", {
            "name": "Только для a",
            "base_url": "https://only-a.example.com/v1",
            "api_key": SECRET_KEY,
        })
        assert created.status_code == 201
        connection_id = created.json()["id"]

        # a sees it, b does not.
        names_a = [c["name"] for c in client_a.get("/api/connections").json()["connections"]]
        assert names_a == ["Только для a"]
        assert client_b.get("/api/connections").json()["connections"] == []

        # Store files live INSIDE the app's own data dir; nothing is written
        # to the shared parent location ROOT/.gepa_studio.
        assert (root / "a" / "connections.json").is_file()
        assert not (root / ".gepa_studio" / "connections.json").exists()
        assert not (root / "b" / "connections.json").exists()

    def test_patch_in_a_does_not_touch_b(self, tmp_path):
        root = tmp_path / "root"
        client_a = make_client_for(root / "a")
        client_b = make_client_for(root / "b")
        id_a = sec(client_a, "POST", "/api/connections", {
            "name": "A", "base_url": "https://a.example.com/v1",
        }).json()["id"]
        id_b = sec(client_b, "POST", "/api/connections", {
            "name": "B", "base_url": "https://b.example.com/v1",
        }).json()["id"]

        patched = sec(client_a, "PATCH", f"/api/connections/{id_a}", {"name": "A2"})
        assert patched.status_code == 200
        # b still sees only its own, untouched connection.
        b_items = client_b.get("/api/connections").json()["connections"]
        assert [(c["id"], c["name"]) for c in b_items] == [(id_b, "B")]

        patched_b = sec(client_b, "PATCH", f"/api/connections/{id_b}", {"name": "B2"})
        assert patched_b.status_code == 200
        a_items = client_a.get("/api/connections").json()["connections"]
        assert [(c["id"], c["name"]) for c in a_items] == [(id_a, "A2")]

    def test_delete_in_a_does_not_touch_b(self, tmp_path):
        root = tmp_path / "root"
        client_a = make_client_for(root / "a")
        client_b = make_client_for(root / "b")
        id_a = sec(client_a, "POST", "/api/connections", {
            "name": "A", "base_url": "https://a.example.com/v1",
        }).json()["id"]
        id_b = sec(client_b, "POST", "/api/connections", {
            "name": "B", "base_url": "https://b.example.com/v1",
        }).json()["id"]

        deleted = sec(client_a, "DELETE", f"/api/connections/{id_a}")
        assert deleted.status_code == 200
        # b's connection is still there; a's id is unknown to b.
        assert [c["id"] for c in client_b.get("/api/connections").json()["connections"]] == [id_b]
        delete_foreign = sec(client_b, "DELETE", f"/api/connections/{id_a}")
        assert delete_foreign.status_code == 404

    def test_secret_headers_isolated_between_apps(self, tmp_path):
        root = tmp_path / "root"
        client_a = make_client_for(root / "a")
        client_b = make_client_for(root / "b")

        created = sec(client_a, "POST", "/api/connections", {
            "name": "С секретом",
            "base_url": "https://k.example.com/v1",
            "secret_headers": {"X-Tenant": "tenant-secret-777"},
        })
        assert created.status_code == 201

        # b knows nothing: its own secret store was never written.
        assert client_b.get("/api/connections").json()["connections"] == []
        assert not (root / "b" / "secrets.json").exists()
        # a's secret value lives inside a's data dir.
        assert (root / "a" / "secrets.json").is_file()


# ---------------------------------------------------------------------------
# The standard layout keeps working unchanged
# ---------------------------------------------------------------------------

class TestStandardLayoutUnchanged:
    def test_two_apps_on_same_data_dir_share_one_store(self, tmp_path):
        """The legacy layout (data_dir ending in .gepa_studio) is preserved:
        two app instances over the SAME data dir see one store."""
        data_dir = tmp_path / ".gepa_studio"
        client_1 = make_client_for(data_dir)
        created = sec(client_1, "POST", "/api/connections", {
            "name": "Общее подключение", "base_url": "https://s.example.com/v1",
        })
        assert created.status_code == 201
        connection_id = created.json()["id"]

        client_2 = make_client_for(data_dir)
        listed = client_2.get("/api/connections").json()["connections"]
        assert [c["id"] for c in listed] == [connection_id]
        assert (data_dir / "connections.json").is_file()

    def test_all_storage_inside_data_dir(self, tmp_path):
        """History, models, runs and secrets all live inside data_dir —
        nothing lands in the parent directory."""
        data_dir = tmp_path / "data"
        client = make_client_for(data_dir)

        created = sec(client, "POST", "/api/connections", {
            "name": "С ключом", "base_url": "https://f.example.com/v1",
            "api_key": SECRET_KEY,
        })
        assert created.status_code == 201
        task = sec(client, "POST", "/api/tasks",
                   {"raw_request": "Проверка расположения файлов хранилища."})
        assert task.status_code == 200

        assert (data_dir / "studio.db").is_file()       # history
        assert (data_dir / "connections.json").is_file()  # connections
        assert (data_dir / "secrets.json").is_file()      # secrets

        ctx = client.app.state.context
        assert ctx.data_dir == data_dir
        assert ctx.model_registry.storage_path == data_dir / "models.json"  # models
        assert ctx.runs._work_dir == data_dir / "runs"                      # runs

        parent = data_dir.parent
        assert not (parent / "connections.json").exists()
        assert not (parent / "studio.db").exists()
        assert not (parent / "secrets.json").exists()
        assert not (parent / "models.json").exists()
