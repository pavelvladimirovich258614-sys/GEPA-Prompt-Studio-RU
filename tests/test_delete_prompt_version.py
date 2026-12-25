"""Безопасное удаление версии промпта (DELETE /api/versions/{id}).

Проверки без сети и платных вызовов:
- DELETE 200 → версия исчезает из списка и GET, остальные версии/тексты/номера
  неизменны, другая задача не затронута;
- повторный DELETE и неизвестный id → 404;
- номера не перенумеровываются: следующая версия получает MAX+1;
- после пересоздания приложения/HistoryStore удалённая версия не воскресает;
- runs и chains со ссылкой на удалённую версию (prompt_version_id) читаются
  без 500/KeyError;
- при активном запуске удаление возвращает понятный 409.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from gepa_studio.app import create_app
from gepa_studio.secrets import FileSecretStore

PORT = 8765

READY_REQUEST = (
    "Напиши продающий пост для Telegram-канала о новых курсах. "
    "Цель: записать людей на вебинар. Аудитория: владельцы малого бизнеса. "
    "Формат: пост до 800 символов. Язык: русский. "
    "Ограничения: без обещаний дохода."
)


def sec():
    return {
        "X-Studio-Request": "1",
        "Origin": f"http://127.0.0.1:{PORT}",
    }


def make_app(tmp_path, data_dir=None):
    data_dir = data_dir or (tmp_path / ".gepa_studio")
    app = create_app(
        data_dir=data_dir,
        demo_mode=True,
        port=PORT,
        secret_store=FileSecretStore(data_dir / "secrets.json"),
    )
    client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}")
    return client, app, data_dir


def make_ready_task(client) -> str:
    r = client.post("/api/tasks", json={"raw_request": READY_REQUEST}, headers=sec())
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ready"
    return r.json()["task_id"]


def add_version(client, task_id: str, text: str) -> dict:
    r = client.post(
        f"/api/tasks/{task_id}/versions",
        json={"text": text, "source": "manual", "note": "заметка: " + text},
        headers=sec(),
    )
    assert r.status_code == 201, r.text
    return r.json()


def list_versions(client, task_id: str) -> list[dict]:
    r = client.get(f"/api/tasks/{task_id}/versions")
    assert r.status_code == 200, r.text
    return r.json()["versions"]


class TestDeletePromptVersion:
    def test_delete_removes_only_target_and_keeps_numbering(self, tmp_path):
        client, _app, _ = make_app(tmp_path)
        task_a = make_ready_task(client)
        task_b = make_ready_task(client)
        v1 = add_version(client, task_a, "Версия один")
        v2 = add_version(client, task_a, "Версия два")
        v3 = add_version(client, task_a, "Версия три")
        vb = add_version(client, task_b, "Чужая задача")
        assert [v["version_number"] for v in list_versions(client, task_a)] == [1, 2, 3]

        r = client.delete(f"/api/versions/{v2['version_id']}", headers=sec())
        assert r.status_code == 200, r.text
        data = r.json()
        assert data == {
            "deleted": True,
            "version_id": v2["version_id"],
            "task_id": task_a,
            "remaining": 2,
        }

        remaining = list_versions(client, task_a)
        assert [v["version_id"] for v in remaining] == [v1["version_id"], v3["version_id"]]
        assert [v["version_number"] for v in remaining] == [1, 3]
        assert client.get(f"/api/versions/{v1['version_id']}").json()["text"] == "Версия один"
        assert client.get(f"/api/versions/{v3['version_id']}").json()["text"] == "Версия три"
        assert client.get(f"/api/versions/{v2['version_id']}").status_code == 404

        # Другая задача не затронута.
        other = list_versions(client, task_b)
        assert [v["version_id"] for v in other] == [vb["version_id"]]
        assert client.get(f"/api/versions/{vb['version_id']}").json()["text"] == "Чужая задача"

        # Повторное удаление и неизвестный id — 404.
        assert client.delete(f"/api/versions/{v2['version_id']}", headers=sec()).status_code == 404
        assert client.delete("/api/versions/no-such-version", headers=sec()).status_code == 404

        # Новые версии нумеруются MAX+1, без перенумерации удалённой.
        v4 = add_version(client, task_a, "Версия четыре")
        assert v4["version_number"] == 4
        assert [v["version_number"] for v in list_versions(client, task_a)] == [1, 3, 4]

    def test_delete_survives_restart(self, tmp_path):
        client, _app, data_dir = make_app(tmp_path)
        task_id = make_ready_task(client)
        v1 = add_version(client, task_id, "Удаляется")
        v2 = add_version(client, task_id, "Останется")
        r = client.delete(f"/api/versions/{v1['version_id']}", headers=sec())
        assert r.status_code == 200, r.text
        client.close()

        client2, _app2, _ = make_app(tmp_path, data_dir=data_dir)
        remaining = list_versions(client2, task_id)
        assert [v["version_id"] for v in remaining] == [v2["version_id"]]
        assert remaining[0]["version_number"] == 2
        assert client2.get(f"/api/versions/{v1['version_id']}").status_code == 404
        # После перезапуска новые версии продолжают нумерацию MAX+1 (=3),
        # а не переиспользуют номер удалённой версии.
        v3 = add_version(client2, task_id, "После перезапуска")
        assert v3["version_number"] == 3

    def test_runs_and_chains_with_deleted_version_stay_readable(self, tmp_path):
        client, app, _ = make_app(tmp_path)
        task_id = make_ready_task(client)
        v1 = add_version(client, task_id, "Версия для ссылок")
        v2 = add_version(client, task_id, "Останется")

        chain_body = {
            "title": "Цепочка со ссылкой на версию",
            "steps": [{
                "title": "Шаг 1",
                "prompt_text": "Выполни задачу",
                "input_mode": "literal",
                "input_value": "Исходные данные",
                "prompt_version_id": v1["version_id"],
            }],
        }
        c = client.post("/api/chains", json=chain_body, headers=sec())
        assert c.status_code == 201, c.text
        chain_id = c.json()["chain_id"]

        ctx = app.state.context
        ctx.history.save_run({
            "run_id": "run-with-deleted-version",
            "task_id": task_id,
            "mode": "QUICK",
            "status": "completed",
            "demo": True,
            "params": {
                "mode": "QUICK",
                "prompt_version_id": v1["version_id"],
                "prompt_version_number": v1["version_number"],
            },
            "result": {},
            "seed_prompt_text": "Версия для ссылок",
            "cost": {},
        })

        r = client.delete(f"/api/versions/{v1['version_id']}", headers=sec())
        assert r.status_code == 200, r.text
        assert [v["version_id"] for v in list_versions(client, task_id)] == [v2["version_id"]]

        # Прогоны и цепочки открываются без 500/KeyError; ссылка остаётся
        # честным историческим идентификатором удалённой версии.
        run = client.get("/api/runs/run-with-deleted-version")
        assert run.status_code == 200, run.text
        assert run.json()["prompt_version_id"] == v1["version_id"]
        runs = client.get(f"/api/runs?task_id={task_id}")
        assert runs.status_code == 200, runs.text
        assert any(item["run_id"] == "run-with-deleted-version" for item in runs.json()["runs"])

        chain = client.get(f"/api/chains/{chain_id}")
        assert chain.status_code == 200, chain.text
        assert chain.json()["steps"][0]["prompt_version_id"] == v1["version_id"]
        chains = client.get("/api/chains")
        assert chains.status_code == 200, chains.text
        assert any(item["chain_id"] == chain_id for item in chains.json()["chains"])

    def test_delete_last_version_clears_seed_and_blocks_run_without_version(self, tmp_path):
        client, app, _ = make_app(tmp_path)
        task_id = make_ready_task(client)
        v1 = add_version(client, task_id, "Удаляемый сид")
        ctx = app.state.context
        # Имитируем seed из удалённой версии в памяти и в снапшоте задачи.
        ctx.seed_prompts[task_id] = {
            "version_id": v1["version_id"],
            "prompt_text": "Удаляемый сид",
        }
        row = ctx.history.get_task(task_id)
        state = dict(row["state"])
        state["seed_prompt"] = {
            "version_id": v1["version_id"],
            "prompt_text": "Удаляемый сид",
        }
        ctx.history.save_task_snapshot(state)

        r = client.delete(f"/api/versions/{v1['version_id']}", headers=sec())
        assert r.status_code == 200, r.text
        assert list_versions(client, task_id) == []
        # Ни в памяти, ни в сохранённом снапшоте не осталось удалённого seed.
        assert task_id not in ctx.seed_prompts
        stored_row = ctx.history.get_task(task_id)
        assert (stored_row["state"].get("seed_prompt") is None)
        # Запуск без версии не должен воскрешать удалённый промпт: 400, не 202.
        run = client.post("/api/runs", json={
            "task_id": task_id, "mode": "QUICK", "budget": {},
        }, headers=sec())
        assert run.status_code == 400, run.text

    def test_delete_refused_while_run_is_active(self, tmp_path):
        client, app, _ = make_app(tmp_path)
        task_id = make_ready_task(client)
        v1 = add_version(client, task_id, "Версия под активным запуском")
        ctx = app.state.context
        original = ctx.runs.active_run
        ctx.runs.active_run = lambda: {"run_id": "active-run", "status": "running"}
        try:
            r = client.delete(f"/api/versions/{v1['version_id']}", headers=sec())
            assert r.status_code == 409, r.text
            assert "выполняется запуск" in r.json()["detail"]
            # Версия осталась на месте.
            assert [v["version_id"] for v in list_versions(client, task_id)] == [v1["version_id"]]
        finally:
            ctx.runs.active_run = original
        # Без активного запуска удаление проходит.
        r2 = client.delete(f"/api/versions/{v1['version_id']}", headers=sec())
        assert r2.status_code == 200, r2.text
        assert list_versions(client, task_id) == []
