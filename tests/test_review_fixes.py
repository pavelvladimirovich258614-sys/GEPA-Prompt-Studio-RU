"""Regression tests for findings of the independent cross-review.

Covers review findings #1 (stuck active-run slot), #2 (mask revealing short
keys), #3 (honest idempotent stop), #4 (real connections visible in demo),
#5/#6 (canonical cost form), #7 (QUICK stop pre-check). Written by the
coordinator after the cross-review; the reviewers' probes live in
.test_tmp/review_tmp (gitignored).
"""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from gepa_studio.app.main import _mask_of, create_app
from gepa_studio.experiments import ExperimentRunner
from gepa_studio.providers.mock import MockProvider
from gepa_studio.secrets import FileSecretStore
from gepa_studio.types import BudgetConfig

MARKETING_FULL = (
    "Напиши продающий пост для Telegram-канала о новом курсе по "
    "промпт-инжинирингу. Цель: записать людей на бесплатный вебинар. "
    "Аудитория: владельцы малого бизнеса. Формат: пост до 800 символов. "
    "Язык: русский. Критерии: есть призыв к действию."
)


def make_client(tmp_path, *, demo: bool = True):
    data_dir = tmp_path / ".gepa_studio"
    app = create_app(
        data_dir=data_dir, demo_mode=demo,
        secret_store=FileSecretStore(data_dir / "secrets.json"),
    )
    # Same-origin emulation of the real local UI (see test_app_api.py).
    return TestClient(app, base_url="http://127.0.0.1:8765"), data_dir


def hdr():
    return {"X-Studio-Request": "1"}


def make_ready_task(client) -> str:
    r = client.post("/api/tasks", headers=hdr(), json={"raw_request": MARKETING_FULL})
    assert r.status_code == 200, r.text
    state = r.json()
    if state["status"] != "ready":
        answers = {
            q["question_id"]: (
                q["options"][0] if q.get("options") else "Ответ пользователя"
            )
            for q in state["questions"]
        }
        r = client.post(
            f"/api/tasks/{state['task_id']}/answers",
            headers=hdr(), json={"answers": answers},
        )
        assert r.status_code == 200, r.text
        state = r.json()
    assert state["status"] == "ready"
    return state["task_id"]


def wait_terminal(client, run_id: str, timeout: float = 60.0) -> dict:
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        run = client.get(f"/api/runs/{run_id}").json()
        if run["status"] not in ("queued", "running"):
            return run
        time.sleep(0.2)
    raise TimeoutError(run_id)


class TestStuckSlotReleasedOnStartupFailure:
    """Review #1: a failed save_run/mkdir must not keep the run slot busy."""

    def test_failed_save_run_releases_slot(self, tmp_path):
        client, _ = make_client(tmp_path)
        task_id = make_ready_task(client)
        client.post(f"/api/tasks/{task_id}/prompt", headers=hdr(),
                    json={"generator": "template"})

        ctx = client.app.state.context
        original = ctx.history.save_run
        calls = {"n": 0}

        def failing_save_run(*args, **kwargs):
            calls["n"] += 1
            raise RuntimeError("db failure (injected)")

        ctx.history.save_run = failing_save_run  # type: ignore[method-assign]
        with pytest.raises(RuntimeError):
            client.post("/api/runs", headers=hdr(),
                        json={"task_id": task_id, "mode": "QUICK"})
        ctx.history.save_run = original  # type: ignore[method-assign]

        # The slot MUST be free again: the next run is accepted (not 409).
        assert ctx.runs.active_run() is None
        r = client.post("/api/runs", headers=hdr(),
                        json={"task_id": task_id, "mode": "QUICK"})
        assert r.status_code == 202, r.text
        run = wait_terminal(client, r.json()["run_id"])
        assert run["status"] == "completed"


class TestKeyMaskNeverRevealsShortKeys:
    """Review #2: masks must not reveal values shorter than 8 chars."""

    def test_mask_lengths(self):
        assert _mask_of("abcd") == "••••"      # 4 chars: old code leaked all
        assert _mask_of("abc") == "••••"
        assert _mask_of("a") == "••••"
        assert _mask_of("1234567890abcd") == "••••abcd"
        assert _mask_of("12345678") == "••••5678"


class TestHonestStopIdempotency:
    """Review #3: stop of a finished run says so instead of stopped=true."""

    def test_stop_finished_run_reports_already_finished(self, tmp_path):
        client, _ = make_client(tmp_path)
        task_id = make_ready_task(client)
        client.post(f"/api/tasks/{task_id}/prompt", headers=hdr(),
                    json={"generator": "template"})
        r = client.post("/api/runs", headers=hdr(),
                        json={"task_id": task_id, "mode": "QUICK"})
        run_id = r.json()["run_id"]
        wait_terminal(client, run_id)
        r = client.post(f"/api/runs/{run_id}/stop", headers=hdr())
        assert r.status_code == 200
        body = r.json()
        assert body["stopped"] is False
        assert body["already_finished"] is True
        # Unknown run still 404.
        assert client.post("/api/runs/doesnotexist/stop",
                           headers=hdr()).status_code == 404


class TestDemoListShowsRealConnectionsToo:
    """Review #4: a user-created connection must not vanish in demo mode."""

    def test_demo_list_contains_real_and_demo(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        r = client.post("/api/connections", headers=hdr(), json={
            "name": "Моё подключение", "provider": "openai",
            "base_url": "https://api.openai.invalid/v1",
            "default_model": "fake-model", "auth_type": "bearer",
            "api_key": "FAKE_KEY_FOR_LIST_TEST",
        })
        assert r.status_code in (200, 201), r.text
        items = client.get("/api/connections").json()["connections"]
        kinds = {(c["demo"], c["name"]) for c in items}
        assert (False, "Моё подключение") in kinds  # real, visible
        assert any(demo is True for demo, _ in kinds)  # demo ones still there
        # No secret material anywhere in the payload.
        assert "FAKE_KEY_FOR_LIST_TEST" not in client.get("/api/connections").text


class TestCanonicalCostForm:
    """Review #5/#6: one canonical cost form in history and responses."""

    def test_normalize_tracker_form(self):
        from gepa_studio.app.runs import _normalize_cost

        tracker_form = {
            "calls": 5, "logical_calls": 3, "http_attempts_incl_retries": 7,
            "prompt_tokens": 100, "completion_tokens": 50,
            "total_cost_usd": 0.01, "confirmed_cost_usd": 0.01,
            "has_unknown_cost": False, "reserved_cost_usd": 0.0,
            "in_flight_calls": 0,
        }
        out = _normalize_cost(tracker_form)
        # "calls" means LOGICAL calls in both source forms.
        assert out["calls"] == 3
        assert out["http_attempts"] == 7
        assert out["sent_calls"] is None  # not derivable, not invented
        assert out["confirmed_cost_usd"] == 0.01

    def test_normalize_runner_form_adds_confirmed(self):
        from gepa_studio.app.runs import _normalize_cost

        runner_form = {
            "calls": 4, "sent_calls": 4, "http_attempts": 6,
            "total_cost_usd": None, "has_unknown_cost": True,
        }
        out = _normalize_cost(runner_form)
        assert out["calls"] == 4
        assert out["confirmed_cost_usd"] is None
        assert out["has_unknown_cost"] is True

    def test_run_response_contains_canonical_keys(self, tmp_path):
        client, _ = make_client(tmp_path)
        task_id = make_ready_task(client)
        client.post(f"/api/tasks/{task_id}/prompt", headers=hdr(),
                    json={"generator": "template"})
        r = client.post("/api/runs", headers=hdr(),
                        json={"task_id": task_id, "mode": "QUICK"})
        run = wait_terminal(client, r.json()["run_id"])
        cost = run["cost"]
        for key in ("calls", "sent_calls", "attempts", "confirmed_cost_usd",
                    "total_cost_usd", "has_unknown_cost", "reserved_cost_usd"):
            assert key in cost, f"missing canonical key {key!r} in {cost!r}"


class TestQuickStopsBeforeStart:
    """Review #7: stop before start yields stopped_by_user with 0 calls."""

    def test_quick_pre_start_stop(self):
        provider = MockProvider(response_text="не должен вызываться",
                                budget=BudgetConfig(max_calls=10))
        stop_event = threading.Event()
        stop_event.set()
        runner = ExperimentRunner(
            providers={"task": provider, "reflection": provider,
                       "evaluator": provider},
            budget=BudgetConfig(max_calls=10),
            stop_event=stop_event,
        )
        result = runner.run(None, None, "seed prompt", "QUICK")
        assert result.status == "stopped_by_user"
        assert provider.tracker.call_count == 0 if provider.tracker else True
        assert result.calls_used == 0
