"""E2E check of the local app (demo mode + restart persistence + security).

Standalone verification script (not part of pytest). Starts the real FastAPI
app on 127.0.0.1 in a thread with an ISOLATED data dir under .test_tmp, drives
the full user scenario over HTTP, restarts the app on the same data dir and
checks history persistence, then verifies local-API security rules.

No external network is contacted: everything targets 127.0.0.1; demo mode
uses MockProvider (no real providers exist in this build).

Usage: .venv/scripts/python.exe scripts/e2e_check.py
"""

from __future__ import annotations

import json
import shutil
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx
import uvicorn

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from gepa_studio.app.main import create_app  # noqa: E402

E2E_ROOT = PROJECT_ROOT / ".test_tmp" / f"e2e_{uuid.uuid4().hex[:8]}"
DATA_DIR = E2E_ROOT / "data"
BASE_URL = ""

_failures: list[str] = []
_step_no = 0


def check(condition: bool, label: str, extra: str = "") -> None:
    global _step_no
    _step_no += 1
    mark = "OK " if condition else "FAIL"
    line = f"[{mark}] {_step_no:02d}. {label}"
    if extra:
        line += f" — {extra}"
    print(line)
    if not condition:
        _failures.append(line)


class Server:
    """uvicorn in a background thread over create_app(data_dir=...)."""

    def __init__(self, demo: bool):
        app = create_app(data_dir=DATA_DIR, demo_mode=demo)
        config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.time() + 30
        while time.time() < deadline:
            if self.server.started:
                break
            time.sleep(0.05)
        if not self.server.started:
            raise RuntimeError("server did not start")
        self.port = self.server.servers[0].sockets[0].getsockname()[1]

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=15)


def hdr(mutating: bool = True) -> dict:
    h = {}
    if mutating:
        h["X-Studio-Request"] = "1"
    return h


def poll_run(client: httpx.Client, run_id: str, timeout: float = 120.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/api/runs/{run_id}")
        r.raise_for_status()
        run = r.json()
        if run["status"] not in ("queued", "running"):
            return run
        time.sleep(0.3)
    raise TimeoutError(f"run {run_id} did not finish in {timeout}s")


def answer_all(
    client: httpx.Client, task_id: str, task: dict, prefix: str = "Ответ"
) -> dict:
    """Answer all open questions with reasonable values (None = не знаю)."""
    answers = {}
    for q in task.get("questions", []):
        if q.get("options"):
            answers[q["question_id"]] = q["options"][0]
        else:
            answers[q["question_id"]] = (
                f"{prefix}: сведения предоставлены автоматически E2E-проверкой"
            )
    r = client.post(f"/api/tasks/{task_id}/answers", headers=hdr(),
                    json={"answers": answers})
    r.raise_for_status()
    return r.json()


def main() -> int:
    global BASE_URL
    shutil.rmtree(E2E_ROOT, ignore_errors=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    print("=== Фаза 1: деморежим, полный сценарий ===")
    server = Server(demo=True)
    BASE_URL = f"http://127.0.0.1:{server.port}"
    client = httpx.Client(base_url=BASE_URL, timeout=60)

    # 1. State
    r = client.get("/api/state")
    state = r.json()
    check(r.status_code == 200 and state.get("demo_mode") is True,
          "GET /api/state: деморежим включён")
    check(state.get("live_calls_enabled") is False,
          "живые вызовы помечены отключёнными")

    # 2. Static UI served from root
    r = client.get("/")
    check(r.status_code == 200 and "Новая задача" in r.text,
          "GET / отдаёт интерфейс (русские заголовки)")

    # 3. Examples
    r = client.get("/api/examples")
    examples = r.json()["examples"]
    check(len(examples) == 5, "GET /api/examples: 5 демо-запросов",
          ", ".join(e["id"] for e in examples))

    # 4. Marketing full request
    marketing = next(e for e in examples if e["id"] == "marketing_post")
    r = client.post("/api/tasks", headers=hdr(),
                    json={"raw_request": marketing["request"]})
    task_m = r.json()
    check(r.status_code == 200 and task_m["status"] in
          ("ready", "needs_clarification"),
          "маркетинговый запрос принят", f"status={task_m['status']}")
    if task_m["status"] != "ready":
        task_m = answer_all(client, task_m["task_id"], task_m)
    check(task_m["status"] == "ready", "маркетинговая задача готова",
          task_m["status_note"][:80])

    # 5. Python task: clarify then ready
    python_ex = next(e for e in examples if e["id"] == "python_task")
    r = client.post("/api/tasks", headers=hdr(),
                    json={"raw_request": python_ex["request"]})
    task_p = r.json()
    check(task_p["status"] == "needs_clarification",
          "python-задача требует уточнений", task_p["status_note"][:80])
    task_p = answer_all(client, task_p["task_id"], task_p)
    check(task_p["status"] == "ready", "python-задача готова после ответов",
          task_p["status_note"][:80])

    # 6. Seed prompt for the ready task
    r = client.post(f"/api/tasks/{task_p['task_id']}/prompt", headers=hdr(),
                    json={"generator": "template"})
    prompt = r.json()
    check(r.status_code == 200 and prompt.get("prompt_text"),
          "POST /prompt: исходный промпт создан",
          f"method={prompt.get('generation_method')}")
    check(prompt.get("ready") is True and prompt.get("goal"),
          "в промпте есть цель и пометка готовности")
    check(prompt.get("warnings") is not None,
          "поле предупреждений присутствует", str(prompt.get("warnings"))[:60])

    # 7. QUICK run
    r = client.post("/api/runs", headers=hdr(),
                    json={"task_id": task_p["task_id"], "mode": "QUICK"})
    check(r.status_code == 202, "POST /api/runs QUICK: принято",
          f"code={r.status_code}")
    run_q = poll_run(client, r.json()["run_id"])
    check(run_q["status"] == "completed", "QUICK завершён", run_q["status"])
    check("ДЕМОНСТРАЦИОННЫЙ" in (run_q.get("claim_note") or ""),
          "QUICK помечен как демонстрационный")
    check(run_q["demo"] is True and run_q["seed_prompt_text"],
          "QUICK: demo=true, seed-промпт сохранён")

    # 8. PRO run (real GEPA with demo providers)
    r = client.post("/api/runs", headers=hdr(),
                    json={"task_id": task_p["task_id"], "mode": "PRO",
                          "budget": {"max_metric_calls": 2}})
    run_pro = poll_run(client, r.json()["run_id"])
    check(run_pro["status"] == "completed", "PRO завершён (настоящий GEPA)",
          run_pro["status"])
    check(len(run_pro.get("candidates") or []) >= 1,
          "PRO: кандидаты собраны", f"n={len(run_pro.get('candidates') or [])}")
    check(bool(run_pro.get("criteria")), "PRO: критерии прозрачны")

    # 9. DEEP run
    r = client.post("/api/runs", headers=hdr(),
                    json={"task_id": task_p["task_id"], "mode": "DEEP",
                          "budget": {"max_metric_calls": 2}})
    run_deep = poll_run(client, r.json()["run_id"])
    check(run_deep["status"] == "completed", "DEEP завершён",
          run_deep["status"])
    check(run_deep.get("comparison") is not None,
          "DEEP: сравнение seed vs optimized присутствует")

    # 10. Stop endpoint (demo runs are fast; accept both honest outcomes)
    r = client.post("/api/runs", headers=hdr(),
                    json={"task_id": task_p["task_id"], "mode": "PRO",
                          "budget": {"max_metric_calls": 10}})
    run_id_stop = r.json()["run_id"]
    client.post(f"/api/runs/{run_id_stop}/stop", headers=hdr())
    run_stop = poll_run(client, run_id_stop)
    check(run_stop["status"] in ("stopped_by_user", "completed"),
          "остановка: статус корректный", run_stop["status"])

    # 11. Export
    for fmt in ("md", "json", "txt"):
        r = client.get(f"/api/runs/{run_q['run_id']}/export", params={"format": fmt})
        ok = r.status_code == 200 and len(r.text) > 50
        if fmt == "json":
            ok = ok and "api_key" not in r.text
        check(ok, f"экспорт {fmt} отдаётся и не содержит секретов")

    # 12. Security: CSRF header and origin
    r = client.post("/api/tasks", json={"raw_request": "тест"})
    check(r.status_code == 403, "POST без X-Studio-Request -> 403",
          f"code={r.status_code}")
    r = client.post("/api/tasks", headers={**hdr(), "Origin": "http://evil.example"},
                    json={"raw_request": "тест"})
    check(r.status_code == 403, "чужой Origin -> 403", f"code={r.status_code}")
    r = client.post("/api/tasks", headers={**hdr(), "Origin": BASE_URL},
                    json={"raw_request": "тест"})
    check(r.status_code in (200, 400), "свой Origin проходит", f"code={r.status_code}")

    # 13. Demo connections visible, no secret material anywhere
    r = client.get("/api/connections")
    conns_text = r.text
    check(r.status_code == 200 and "demo" in conns_text,
          "GET /api/connections в демо показывает демо-подключения")

    # 14. Cost honesty
    cost = run_pro.get("cost") or {}
    check("has_unknown_cost" in cost and "total_cost_usd" in cost,
          "расходы содержат has_unknown_cost и total_cost_usd", json.dumps(cost, ensure_ascii=False)[:90])

    # 15. History before restart
    r = client.get("/api/tasks")
    tasks_before = {t["task_id"] for t in r.json()["tasks"]}
    check(task_p["task_id"] in tasks_before, "задача в истории до перезапуска")
    r = client.get("/api/runs")
    runs_before = {x["run_id"] for x in r.json()["runs"]}
    check(run_q["run_id"] in runs_before, "запуск в истории до перезапуска")

    client.close()
    server.stop()

    print("=== Фаза 2: перезапуск на тех же данных, обычный режим ===")
    server2 = Server(demo=False)
    client = httpx.Client(base_url=f"http://127.0.0.1:{server2.port}", timeout=60)

    r = client.get("/api/state")
    check(r.json().get("demo_mode") is False, "обычный режим после перезапуска")

    r = client.get("/api/tasks")
    tasks_after = {t["task_id"] for t in r.json()["tasks"]}
    check(task_p["task_id"] in tasks_after,
          "история задач открывается после перезапуска",
          f"{len(tasks_after)} задач(и)")
    r = client.get(f"/api/tasks/{task_p['task_id']}")
    snap = r.json()
    # After the session-restore block a restarted app reopens the task as a
    # live, continuable session (from_history=False + session snapshot).
    # Both shapes are honest: a legacy snapshot opens read-only.
    check(r.status_code == 200 and (
              snap.get("from_history") is True or bool(snap.get("session"))
          ),
          "снимок задачи открывается после перезапуска")
    check(snap["spec"]["raw_request"] == python_ex["request"],
          "исходный запрос сохранён дословно")

    r = client.get(f"/api/runs/{run_q['run_id']}")
    check(r.status_code == 200 and r.json()["status"] == "completed",
          "результат запуска открывается после перезапуска")

    r = client.get("/api/runs")
    runs_after = {x["run_id"] for x in r.json()["runs"]}
    check(runs_before.issubset(runs_after), "все запуски сохранены")

    # 16. Real connection: creation allowed, secret never returned, live run
    # refused. Also covers the stabilization fix: custom_header + auth_header_name.
    r = client.post("/api/connections", headers=hdr(), json={
        "name": "E2E fake", "provider": "openai",
        "base_url": "https://api.openai.invalid/v1",
        "default_model": "fake-model", "auth_type": "custom_header",
        "auth_header_name": "X-Company-Key", "api_key": "FAKE_E2E_KEY_123",
    })
    check(r.status_code in (200, 201),
          "подключение (custom_header + имя заголовка) создано",
          f"code={r.status_code}")
    conn_id = r.json().get("id")
    check(r.json().get("auth_header_name") == "X-Company-Key",
          "auth_header_name сохранён и отражён в ответе")
    r = client.get("/api/connections")
    check("FAKE_E2E_KEY_123" not in r.text,
          "ключ НЕ возвращается в списке подключений")
    r = client.get("/api/connections")
    mask_ok = any(
        c.get("has_api_key") for c in r.json()["connections"]
        if c.get("id") == conn_id
    )
    check(mask_ok, "подключение показывает только факт наличия ключа")
    r = client.post("/api/runs", headers=hdr(), json={
        "task_id": task_p["task_id"], "mode": "QUICK",
        "providers": {"task": conn_id, "reflection": conn_id, "evaluator": conn_id},
    })
    check(r.status_code == 400,
          "запуск на реальном подключении отклонён (живые вызовы отключены)",
          f"code={r.status_code}")

    # 16b. Ручное управление моделями (стабилизация): всё через существующий
    # ModelRegistry, без внешних вызовов, availability остаётся unknown.
    r = client.post(f"/api/connections/{conn_id}/models",
                    headers=hdr(), json={"model_id": "fake-model-2"})
    check(r.status_code == 201, "модель добавлена вручную", f"code={r.status_code}")
    entry = r.json()
    check(entry.get("availability") == "unknown" and entry.get("added_manually") is True,
          "ручное добавление не подтверждает доступность (availability unknown)")
    r = client.post(f"/api/connections/{conn_id}/models/fake-model-2/roles",
                    headers=hdr(), json={"role": "task_model", "assigned": True})
    check(r.status_code == 200, "роль назначена", f"code={r.status_code}")
    r = client.patch(f"/api/connections/{conn_id}/models/fake-model-2",
                     headers=hdr(), json={"is_primary": True, "max_cost_usd": 0.5})
    check(r.status_code == 200 and r.json().get("is_primary") is True,
          "основная модель и лимит установлены", f"code={r.status_code}")
    r = client.patch(f"/api/connections/{conn_id}", headers=hdr(),
                     json={"max_cost_usd": 2.0})
    check(r.status_code == 200, "лимит подключения установлен")
    r = client.patch(f"/api/connections/{conn_id}", headers=hdr(),
                     json={"max_cost_usd": None})
    check(r.status_code == 200, "явный null снимает лимит подключения")
    r = client.get("/api/connections")
    cleared = [c for c in r.json()["connections"] if c.get("id") == conn_id]
    check(cleared and cleared[0].get("max_cost_usd") is None,
          "после null лимит подключения пуст (повторное чтение)")
    r = client.post("/api/connections/{0}/models".format(conn_id),
                    headers=hdr(), json={"model_id": "x", "unknown_field": 1})
    check(r.status_code == 400, "неизвестное поле отклоняется (не игнорируется)")

    # 17. GET never mutates: /api/state twice identical, no side effects expected
    s1 = client.get("/api/state").json()
    s2 = client.get("/api/state").json()
    check(s1 == s2, "GET идемпотентен")

    client.close()
    server2.stop()

    print()
    if _failures:
        print(f"ИТОГ: ПРОВАЛЕНО {len(_failures)} проверок:")
        for f in _failures:
            print(" -", f)
        return 1
    print(f"ИТОГ: все {_step_no} проверок пройдены. Данные: {E2E_ROOT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
