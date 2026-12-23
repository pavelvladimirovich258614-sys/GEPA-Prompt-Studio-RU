"""API tests for the local studio application (contract B §4.3, §4.4).

Covered (autonomous, no network — conftest blocks external access):
- GET /api/state, GET /api/examples (5 demo requests);
- submit → answers → ready flow; incorrect answer → 400, state unchanged;
- prompt endpoint (template when prompt_gen is present, honest 501 while it
  is not); provider generator → 501 (live calls disabled);
- budget-preview (planned models, hard-limit disclaimer);
- demo runs QUICK/PRO/DEEP: full cycle through polling with an injected fake
  runner (works before workstream A lands) and the REAL ExperimentRunner when
  gepa_studio.experiments is importable (skipif-guarded);
- stop (real stop_event consumed by the fake runner), 409 on a second run,
  stopped_by_budget mapping;
- real connection selection for a run → 400 «живые вызовы отключены»;
- connections CRUD without key exposure; demo connections only in demo mode,
  read-only; GET /api/models from ModelRegistry;
- Origin/Referer + X-Studio-Request CSRF protection; GET needs no headers;
- secrets never appear in any API response; errors are sanitized Russian;
- persistence: a NEW app context over the same data dir returns tasks and
  runs (from_history snapshot with questions=[]).
"""

from __future__ import annotations

import importlib.util
import json
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

import pytest
from fastapi.testclient import TestClient

from gepa_studio.app import create_app
from gepa_studio.secrets import FileSecretStore
from gepa_studio.storage import HistoryStore
from gepa_studio.types import BudgetExceededError

PORT = 8765
SECRET_KEY = "sk-ULTRA-SECRET-9876"
SECRET_HEADER_VALUE = "tenant-secret-555"

MARKETING_FULL = (
    "Напиши продающий пост для Telegram-канала о новых курсах. "
    "Цель: записать людей на вебинар. Аудитория: владельцы малого бизнеса. "
    "Формат: пост до 800 символов. Язык: русский. "
    "Критерии: есть призыв к действию, простые предложения. "
    "Ограничения: без обещаний дохода."
)


def has_module(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


PROMPT_GEN_AVAILABLE = has_module("gepa_studio.prompt_gen")
EXPERIMENTS_AVAILABLE = has_module("gepa_studio.experiments")


# ---------------------------------------------------------------------------
# Fake ExperimentRunner (contract A surface) for app-layer lifecycle tests
# ---------------------------------------------------------------------------

@dataclass
class FakeCandidate:
    iteration: int
    text: str
    score: float
    source: str


@dataclass
class FakeRunResult:
    run_id: str
    mode: str
    status: str
    seed_prompt_text: str
    best_prompt_text: Optional[str]
    candidates: list
    evaluations: list = field(default_factory=list)
    comparison: Optional[dict] = None
    claim_note: str = ""
    demo: bool = False
    error: Optional[str] = None
    calls_used: int = 0
    cost_summary: dict = field(default_factory=dict)
    criteria: list = field(default_factory=list)


class FakeRunner:
    """Deterministic runner double: stop_event aware, injectable outcomes."""

    def __init__(self, *, providers=None, budget=None, demo=False,
                 stop_event=None, run_dir=None, behavior="complete", gate=None):
        self.providers = providers
        self.budget = budget
        self.demo = demo
        self.stop_event = stop_event
        self.run_dir = run_dir
        self.behavior = behavior
        self.gate = gate
        self.mode: Optional[str] = None
        self.seed: Optional[str] = None
        self.max_metric_calls = None

    def run(self, spec, classification, seed_prompt_text, mode, *,
            max_metric_calls=None):
        self.mode = mode
        self.seed = seed_prompt_text
        self.max_metric_calls = max_metric_calls
        if self.behavior == "budget":
            raise BudgetExceededError("max_calls=1 reached (fake)")
        if self.behavior == "error":
            raise RuntimeError("fake boom")
        candidates = [FakeCandidate(0, seed_prompt_text, 0.5, "seed")]
        if self.behavior == "slow":
            deadline = time.monotonic() + 10.0
            while (not (self.gate is not None and self.gate.is_set())
                   and not self.stop_event.is_set()):
                if time.monotonic() > deadline:
                    break
                time.sleep(0.02)
            if self.stop_event is not None and self.stop_event.is_set():
                return self._result("stopped_by_user", candidates)
            candidates.append(FakeCandidate(1, f"Вариант 1 от {seed_prompt_text[:20]}", 0.7, "gepa"))
            return self._result("completed", candidates)
        for i in range(1, 3):
            if self.stop_event is not None and self.stop_event.is_set():
                return self._result("stopped_by_user", candidates)
            time.sleep(0.02)
            candidates.append(FakeCandidate(i, f"Вариант {i} от {seed_prompt_text[:20]}", 0.5 + 0.1 * i, "gepa"))
        if self.behavior == "unsupported":
            return self._result("unsupported", candidates[:1])
        return self._result("completed", candidates)

    def _result(self, status: str, candidates: list) -> FakeRunResult:
        summary = {"calls": 0, "total_cost_usd": 0.0, "has_unknown_cost": False,
                   "reserved_cost_usd": 0.0, "http_attempts_incl_retries": 0}
        task_provider = (self.providers or {}).get("task")
        tracker = getattr(task_provider, "tracker", None)
        if tracker is not None:
            summary = tracker.summary()
        return FakeRunResult(
            run_id="fake-internal-id",
            mode=self.mode or "QUICK",
            status=status,
            seed_prompt_text=self.seed or "",
            best_prompt_text=candidates[-1].text if status == "completed" else None,
            candidates=candidates,
            evaluations=[{"criterion": "goal_present", "value": 1.0}],
            comparison={"note": "fake comparison"} if self.mode == "DEEP" else None,
            claim_note="ТЕСТ: черновик, улучшение не доказано.",
            demo=bool(self.demo),
            error=None,
            calls_used=len(candidates),
            cost_summary=summary,
            criteria=[{"name": "goal_present", "description": "есть цель",
                       "weight": 1.0, "check": "deterministic"}],
        )


def fake_factory(behavior: str = "complete", gate: Optional[threading.Event] = None):
    created: list[FakeRunner] = []

    def factory(**kwargs):
        runner = FakeRunner(behavior=behavior, gate=gate, **kwargs)
        created.append(runner)
        return runner

    return factory, created


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def make_client(tmp_path, *, demo: bool = True, runner_factory=None, port: int = PORT):
    data_dir = tmp_path / ".gepa_studio"
    secret_store = FileSecretStore(data_dir / "secrets.json")
    app = create_app(
        data_dir=data_dir, demo_mode=demo, port=port,
        secret_store=secret_store, runner_factory=runner_factory,
    )
    # base_url makes the Host header 127.0.0.1:<port> — the same-origin
    # situation of the real local UI (coordinator integration: the origin
    # guard now validates against the request Host header, which is the
    # authoritative target for any bound port).
    return TestClient(app, base_url=f"http://127.0.0.1:{port}"), data_dir


def sec_post(client: TestClient, url: str, json_body=None, port: int = PORT):
    return client.post(
        url, json=json_body,
        headers={
            "X-Studio-Request": "1",
            "Origin": f"http://127.0.0.1:{port}",
        },
    )


def wait_terminal(client: TestClient, run_id: str, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    last = {}
    while time.monotonic() < deadline:
        response = client.get(f"/api/runs/{run_id}")
        assert response.status_code == 200
        last = response.json()
        if last["status"] in (
            "completed", "stopped_by_user", "stopped_by_budget", "error", "unsupported",
        ):
            return last
        time.sleep(0.05)
    pytest.fail(f"run did not reach a terminal state: {last}")


def wait_status(client: TestClient, run_id: str, status: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.get(f"/api/runs/{run_id}")
        assert response.status_code == 200
        data = response.json()
        if data["status"] == status:
            return data
        time.sleep(0.03)
    pytest.fail(f"run did not reach status {status}")


def submit_ready_task(client: TestClient) -> str:
    response = sec_post(client, "/api/tasks", {"raw_request": MARKETING_FULL})
    assert response.status_code == 200
    state = response.json()
    assert state["status"] == "ready"
    return state["task_id"]


def start_run(client: TestClient, task_id: str, mode: str, *, seed: str = "Тестовый seed-промпт: сделай пост аккуратно.", **extra):
    body = {"task_id": task_id, "mode": mode, "seed_prompt_text": seed}
    body.update(extra)
    return sec_post(client, "/api/runs", body)


# ============================================================================
# State / examples / static root
# ============================================================================

class TestStateAndExamples:
    def test_state_demo(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        data = client.get("/api/state").json()
        assert data["app"] == "GEPA-Prompt-Studio-RU"
        assert data["demo_mode"] is True
        assert data["live_calls_enabled"] is False
        assert data["active_run"] is None
        assert data["version"]

    def test_state_not_demo(self, tmp_path):
        client, _ = make_client(tmp_path, demo=False)
        data = client.get("/api/state").json()
        assert data["demo_mode"] is False

    def test_examples_five_demo_requests(self, tmp_path):
        client, _ = make_client(tmp_path)
        examples = client.get("/api/examples").json()["examples"]
        assert len(examples) == 5
        ids = {example["id"] for example in examples}
        assert ids == {
            "marketing_post", "python_task", "agent_system_prompt",
            "skill_md", "vague",
        }
        for example in examples:
            assert example["title"]
            assert example["request"]

    def test_root_serves_static_or_stub(self, tmp_path):
        client, _ = make_client(tmp_path)
        response = client.get("/")
        assert response.status_code == 200
        body = response.text
        assert "<html" in body.lower()
        # Either the real UI (workstream C) or the Russian stub page.
        assert (
            ("Интерфейс ещё не собран" in body)
            or ("GEPA-Prompt-Studio" in body)
            or ("<script" in body.lower())
        )
        # Static referenced by the UI is served both flat and under /static.
        for app_js in ("app.js", "static/app.js"):
            js = client.get(f"/{app_js}")
            if js.status_code == 200:
                assert "javascript" in js.headers.get("content-type", "")
                break
        else:
            pytest.fail("app.js referenced by index.html was not served")


# ============================================================================
# Task flow
# ============================================================================

class TestTaskFlow:
    def test_submit_ready_task_serialization(self, tmp_path):
        client, data_dir = make_client(tmp_path)
        response = sec_post(client, "/api/tasks", {"raw_request": MARKETING_FULL})
        assert response.status_code == 200
        state = response.json()
        assert state["status"] == "ready"
        assert state["analysis_kind"] == "rule"
        assert state["classification"]["primary"] == "marketing"
        assert "text_prompt" in state["classification"]["artifacts"]
        goal = state["spec"]["fields"]["goal"]
        assert goal["origin"] == "user_fact"
        assert goal["confirmed"] is True
        assert state["spec"]["fields"]["source_data"]["origin"] == "none"
        assert state["spec"]["user_facts"][0]["evidence"]
        assert state["blockers"] == []
        # Snapshot is persisted
        store = HistoryStore(data_dir / "studio.db")
        assert store.get_task(state["task_id"])["status"] == "ready"

    def test_tasks_list_contains_preview(self, tmp_path):
        client, _ = make_client(tmp_path)
        sec_post(client, "/api/tasks", {"raw_request": MARKETING_FULL})
        tasks = client.get("/api/tasks").json()["tasks"]
        assert len(tasks) == 1
        assert tasks[0]["status"] == "ready"
        assert "продающий пост" in tasks[0]["request_preview"]
        assert tasks[0]["created_at"]

    def test_answers_flow_until_incomplete(self, tmp_path):
        client, _ = make_client(tmp_path)
        state = sec_post(client, "/api/tasks", {"raw_request": "Сделай красиво"}).json()
        task_id = state["task_id"]
        assert state["status"] == "needs_clarification"
        category_question = next(
            q for q in state["questions"] if q["question_id"] == "q:category"
        )
        assert category_question["required"] is True

        resolved = sec_post(client, f"/api/tasks/{task_id}/answers", {
            "answers": {"q:category": "сделай системный промпт агента поддержки"},
        })
        assert resolved.status_code == 200
        resolved_state = resolved.json()
        assert resolved_state["classification"]["primary"] == "agent_system_prompt"
        assert resolved_state["classification"]["is_ambiguous"] is False
        # Optional assumption labeled as such
        assumptions = resolved_state["spec"]["assumptions"]
        if assumptions:
            assert assumptions[0]["inferred_by"]

        # Repeating an answered question → 400, state unchanged.
        repeat = sec_post(client, f"/api/tasks/{task_id}/answers", {
            "answers": {"q:category": "ещё раз"},
        })
        assert repeat.status_code == 400
        detail = repeat.json()["detail"]
        assert isinstance(detail, str) and detail
        after = client.get(f"/api/tasks/{task_id}").json()
        assert [q["question_id"] for q in after["questions"]] == [
            q["question_id"] for q in resolved_state["questions"]
        ]

        # Declining ALL remaining required questions → explicit incomplete.
        declined = sec_post(client, f"/api/tasks/{task_id}/answers", {
            "answers": {"q:output_format": None, "q:audience": None},
        })
        assert declined.status_code == 200
        final_state = declined.json()
        assert final_state["status"] == "incomplete"
        assert sum(1 for b in final_state["blockers"] if b["kind"] == "declined") >= 2
        assert "output_format" in final_state["declined_fields"]
        assert "audience" in final_state["declined_fields"]

    def test_answers_on_unknown_task_404(self, tmp_path):
        client, _ = make_client(tmp_path)
        response = sec_post(client, "/api/tasks/ghost/answers", {"answers": {}})
        assert response.status_code == 404

    def test_invalid_body_400_russian(self, tmp_path):
        client, _ = make_client(tmp_path)
        response = sec_post(client, "/api/tasks", {"raw_request": "   "})
        assert response.status_code == 400
        assert response.json()["detail"]
        bad_kind = sec_post(client, "/api/tasks", {
            "raw_request": "тест", "analysis_kind": "provider",
        })
        assert bad_kind.status_code == 400
        assert "rule" in bad_kind.json()["detail"]

    def test_get_unknown_task_404(self, tmp_path):
        client, _ = make_client(tmp_path)
        response = client.get("/api/tasks/ghost")
        assert response.status_code == 404


# ============================================================================
# Prompt generation
# ============================================================================

class TestPromptEndpoint:
    def test_provider_generator_gate_closed_400(self, tmp_path):
        # The 501 stub is gone: model generation exists but stays behind the
        # live gate; with the gate closed the answer is an honest 400.
        client, _ = make_client(tmp_path)
        task_id = submit_ready_task(client)
        response = sec_post(client, f"/api/tasks/{task_id}/prompt", {
            "generator": "provider",
        })
        assert response.status_code == 400
        assert "живые вызовы отключены" in response.json()["detail"].lower()

    def test_prompt_not_ready_400(self, tmp_path):
        client, _ = make_client(tmp_path)
        state = sec_post(client, "/api/tasks", {"raw_request": "Сделай красиво"}).json()
        response = sec_post(client, f"/api/tasks/{state['task_id']}/prompt", {})
        assert response.status_code == 400
        assert response.json()["detail"]

    def test_prompt_template(self, tmp_path):
        client, data_dir = make_client(tmp_path)
        task_id = submit_ready_task(client)
        response = sec_post(client, f"/api/tasks/{task_id}/prompt", {
            "generator": "template", "allow_not_ready": False,
        })
        if not PROMPT_GEN_AVAILABLE:
            # Honest unavailability while workstream A is in progress.
            assert response.status_code == 501
            assert "prompt_gen" in response.json()["detail"]
            return
        assert response.status_code == 200
        prompt = response.json()
        assert prompt["prompt_text"]
        assert prompt["generation_method"] == "template"
        assert prompt["ready"] is True
        assert isinstance(prompt["parts"], list) and prompt["parts"]
        assert all(
            {"artifact_kind", "title", "text"} <= set(part) for part in prompt["parts"]
        )
        # Stored with the task in history
        stored = HistoryStore(data_dir / "studio.db").get_task(task_id)
        assert stored["state"]["seed_prompt"]["prompt_text"] == prompt["prompt_text"]


# ============================================================================
# Budget preview
# ============================================================================

class TestBudgetPreview:
    def test_preview_demo_pro(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        task_id = submit_ready_task(client)
        response = client.get(
            f"/api/budget-preview?task_id={task_id}&mode=PRO"
        )
        assert response.status_code == 200
        data = response.json()
        roles = [model["role"] for model in data["planned"]["models"]]
        assert roles == ["reflection"]
        model = data["planned"]["models"][0]
        assert model["connection"].startswith("demo-")
        assert model["price_state"] == "declared"
        assert model["price_input_per_1m"] == 0.0
        assert data["estimate_usd"] == 0.0
        assert "жёсткого лимита нет" in data["note"]
        assert data["limits"]["max_metric_calls"] == 10

    def test_preview_demo_deep_roles(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        task_id = submit_ready_task(client)
        data = client.get(f"/api/budget-preview?task_id={task_id}&mode=DEEP").json()
        assert [m["role"] for m in data["planned"]["models"]] == [
            "task", "reflection", "evaluator",
        ]

    def test_preview_quick_has_no_models(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        task_id = submit_ready_task(client)
        data = client.get(f"/api/budget-preview?task_id={task_id}&mode=QUICK").json()
        assert data["planned"]["models"] == []

    def test_preview_not_ready_400(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        state = sec_post(client, "/api/tasks", {"raw_request": "Сделай красиво"}).json()
        response = client.get(
            f"/api/budget-preview?task_id={state['task_id']}&mode=PRO"
        )
        assert response.status_code == 400

    def test_preview_bad_mode_400(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        task_id = submit_ready_task(client)
        response = client.get(f"/api/budget-preview?task_id={task_id}&mode=MEGA")
        assert response.status_code == 400

    def test_preview_not_demo_unknown_price(self, tmp_path):
        client, _ = make_client(tmp_path, demo=False)
        task_id = submit_ready_task(client)
        data = client.get(f"/api/budget-preview?task_id={task_id}&mode=PRO").json()
        model = data["planned"]["models"][0]
        assert model["connection"] is None
        assert model["price_state"] == "unknown"
        assert data["estimate_usd"] is None


# ============================================================================
# Runs: full demo cycle with the injected fake runner
# ============================================================================

class TestRunsLifecycle:
    def test_quick_full_cycle(self, tmp_path):
        factory, _ = fake_factory("complete")
        client, _ = make_client(tmp_path, demo=True, runner_factory=factory)
        task_id = submit_ready_task(client)
        response = start_run(client, task_id, "QUICK",
                             providers={"task": "demo", "reflection": "demo", "evaluator": "demo"},
                             budget={"max_cost_usd": 1.0, "max_calls": 50, "max_metric_calls": 4})
        assert response.status_code == 202
        run_id = response.json()["run_id"]
        finished = wait_terminal(client, run_id)
        assert finished["status"] == "completed"
        assert finished["demo"] is True
        assert finished["task_id"] == task_id
        assert finished["mode"] == "QUICK"
        assert finished["seed_prompt_text"]
        assert finished["best_prompt_text"]
        assert finished["candidates"][0]["source"] == "seed"
        assert finished["claim_note"]
        assert finished["criteria"]
        cost = finished["cost"]
        assert set(cost) >= {
            "total_cost_usd", "has_unknown_cost", "calls", "attempts", "reserved_cost_usd",
        }
        # Record persisted in history
        runs = client.get("/api/runs").json()["runs"]
        assert any(r["run_id"] == run_id and r["status"] == "completed" for r in runs)

    def test_pro_and_deep_cycles(self, tmp_path):
        factory, created = fake_factory("complete")
        client, _ = make_client(tmp_path, demo=True, runner_factory=factory)
        task_id = submit_ready_task(client)
        for mode in ("PRO", "DEEP"):
            response = start_run(client, task_id, mode)
            assert response.status_code == 202
            run_id = response.json()["run_id"]
            finished = wait_terminal(client, run_id)
            assert finished["status"] == "completed"
            assert finished["mode"] == mode
        # Default providers were auto-selected in demo mode
        assert created[0].providers["task"] is not None
        assert created[0].max_metric_calls is None  # QUICK without explicit value

    def test_providers_budget_optional_in_demo(self, tmp_path):
        """Coordinator clarification: omitted providers/budget are fine in demo."""
        factory, _ = fake_factory("complete")
        client, _ = make_client(tmp_path, demo=True, runner_factory=factory)
        task_id = submit_ready_task(client)
        response = start_run(client, task_id, "QUICK")
        assert response.status_code == 202
        assert wait_terminal(client, response.json()["run_id"])["status"] == "completed"

    def test_second_run_409(self, tmp_path):
        gate = threading.Event()
        factory, _ = fake_factory("slow", gate=gate)
        client, _ = make_client(tmp_path, demo=True, runner_factory=factory)
        task_id = submit_ready_task(client)
        first = start_run(client, task_id, "PRO")
        assert first.status_code == 202
        run_id = first.json()["run_id"]
        wait_status(client, run_id, "running")
        # The app state shows the active run
        active = client.get("/api/state").json()["active_run"]
        assert active["run_id"] == run_id
        second = start_run(client, task_id, "QUICK")
        assert second.status_code == 409
        assert "один" in second.json()["detail"]
        gate.set()
        finished = wait_terminal(client, run_id)
        assert finished["status"] == "completed"
        # After completion a new run is possible again
        third = start_run(client, task_id, "QUICK")
        assert third.status_code == 202
        wait_terminal(client, third.json()["run_id"])

    def test_stop_run(self, tmp_path):
        factory, _ = fake_factory("slow")
        client, _ = make_client(tmp_path, demo=True, runner_factory=factory)
        task_id = submit_ready_task(client)
        response = start_run(client, task_id, "PRO")
        run_id = response.json()["run_id"]
        wait_status(client, run_id, "running")
        stop = sec_post(client, f"/api/runs/{run_id}/stop")
        assert stop.status_code == 200
        assert stop.json()["stopped"] is True
        finished = wait_terminal(client, run_id)
        assert finished["status"] == "stopped_by_user"
        # Idempotent: repeated stop does not fail (run already finished).
        repeat = sec_post(client, f"/api/runs/{run_id}/stop")
        assert repeat.status_code == 200

    def test_budget_stop_mapping(self, tmp_path):
        factory, _ = fake_factory("budget")
        client, _ = make_client(tmp_path, demo=True, runner_factory=factory)
        task_id = submit_ready_task(client)
        run_id = start_run(client, task_id, "PRO").json()["run_id"]
        finished = wait_terminal(client, run_id)
        assert finished["status"] == "stopped_by_budget"
        assert finished["error"]

    def test_unsupported_status_mapping(self, tmp_path):
        factory, _ = fake_factory("unsupported")
        client, _ = make_client(tmp_path, demo=True, runner_factory=factory)
        task_id = submit_ready_task(client)
        run_id = start_run(client, task_id, "DEEP").json()["run_id"]
        finished = wait_terminal(client, run_id)
        assert finished["status"] == "unsupported"

    def test_internal_error_sanitized(self, tmp_path):
        factory, _ = fake_factory("error")
        client, _ = make_client(tmp_path, demo=True, runner_factory=factory)
        task_id = submit_ready_task(client)
        run_id = start_run(client, task_id, "PRO").json()["run_id"]
        finished = wait_terminal(client, run_id)
        assert finished["status"] == "error"
        assert "boom" not in (finished["error"] or "")
        assert "Внутренняя ошибка" in (finished["error"] or "")

    def test_run_unknown_404_and_stop_unknown_404(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        assert client.get("/api/runs/ghost").status_code == 404
        stop = sec_post(client, "/api/runs/ghost/stop")
        assert stop.status_code == 404

    def test_run_not_ready_400_and_bad_mode_400(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        state = sec_post(client, "/api/tasks", {"raw_request": "Сделай красиво"}).json()
        not_ready = start_run(client, state["task_id"], "PRO")
        assert not_ready.status_code == 400
        bad_mode = start_run(client, state["task_id"], "MEGA")
        assert bad_mode.status_code == 400

    def test_run_without_seed_prompt_400(self, tmp_path):
        factory, _ = fake_factory("complete")
        client, _ = make_client(tmp_path, demo=True, runner_factory=factory)
        task_id = submit_ready_task(client)
        # No prompt was generated and no seed passed → 400.
        response = sec_post(client, "/api/runs", {"task_id": task_id, "mode": "QUICK"})
        assert response.status_code == 400
        assert "промпт" in response.json()["detail"]

    def test_runs_filter_by_task(self, tmp_path):
        factory, _ = fake_factory("complete")
        client, _ = make_client(tmp_path, demo=True, runner_factory=factory)
        task_id = submit_ready_task(client)
        for _ in range(2):
            run_id = start_run(client, task_id, "QUICK", seed="seed X").json()["run_id"]
            wait_terminal(client, run_id)
        runs = client.get(f"/api/runs?task_id={task_id}").json()["runs"]
        assert len(runs) == 2
        empty = client.get("/api/runs?task_id=other").json()["runs"]
        assert empty == []


# ============================================================================
# Real ExperimentRunner (workstream A) — only when the package is present
# ============================================================================

@pytest.mark.skipif(
    not EXPERIMENTS_AVAILABLE,
    reason="gepa_studio.experiments (workstream A) ещё не подключён",
)
class TestRealRunnerIntegration:
    def test_demo_quick_with_real_runner(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True, runner_factory=None)
        task_id = submit_ready_task(client)
        response = start_run(client, task_id, "QUICK",
                             providers={"task": "demo", "reflection": "demo", "evaluator": "demo"},
                             budget={"max_cost_usd": 1.0, "max_calls": 100, "max_metric_calls": 3})
        assert response.status_code == 202
        finished = wait_terminal(client, response.json()["run_id"], timeout=30)
        assert finished["status"] == "completed"
        assert finished["candidates"]
        assert finished["demo"] is True

    def test_demo_pro_with_real_runner(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True, runner_factory=None)
        task_id = submit_ready_task(client)
        response = start_run(client, task_id, "PRO",
                             providers={"task": "demo", "reflection": "demo", "evaluator": "demo"},
                             budget={"max_cost_usd": 1.0, "max_calls": 200, "max_metric_calls": 4})
        assert response.status_code == 202
        finished = wait_terminal(client, response.json()["run_id"], timeout=60)
        assert finished["status"] in ("completed", "stopped_by_budget", "error")
        assert finished["claim_note"]


# ============================================================================
# Real connections are unusable for runs (live calls disabled)
# ============================================================================

class TestRealConnectionRejectedForRuns:
    def test_run_with_real_connection_400(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        task_id = submit_ready_task(client)
        created = sec_post(client, "/api/connections", {
            "name": "Моё подключение",
            "provider": "deepseek",
            "base_url": "https://api.deepseek.com/v1",
            "default_model": "deepseek-chat",
            "api_key": SECRET_KEY,
        })
        assert created.status_code == 201
        connection_id = created.json()["id"]
        response = start_run(client, task_id, "PRO", providers={"reflection": connection_id})
        assert response.status_code == 400
        assert "Живые вызовы отключены" in response.json()["detail"]

    def test_demo_providers_outside_demo_mode_400(self, tmp_path):
        client, _ = make_client(tmp_path, demo=False)
        task_id = submit_ready_task(client)
        response = start_run(client, task_id, "PRO", providers={"reflection": "demo"})
        assert response.status_code == 400
        assert "деморежиме" in response.json()["detail"]

    def test_no_providers_outside_demo_400(self, tmp_path):
        client, _ = make_client(tmp_path, demo=False)
        task_id = submit_ready_task(client)
        response = start_run(client, task_id, "PRO")
        assert response.status_code == 400
        assert "провайдер" in response.json()["detail"].lower()

    def test_unknown_connection_400(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        task_id = submit_ready_task(client)
        response = start_run(client, task_id, "PRO", providers={"reflection": "nope"})
        assert response.status_code == 400
        assert "не найдено" in response.json()["detail"]


# ============================================================================
# Export endpoint
# ============================================================================

class TestExportEndpoint:
    def _finished_run(self, client: TestClient, task_id: str) -> str:
        run_id = start_run(client, task_id, "QUICK", seed="seed для экспорта").json()["run_id"]
        wait_terminal(client, run_id)
        return run_id

    def test_export_md_json_txt(self, tmp_path):
        factory, _ = fake_factory("complete")
        client, _ = make_client(tmp_path, demo=True, runner_factory=factory)
        task_id = submit_ready_task(client)
        run_id = self._finished_run(client, task_id)
        for fmt, contains in (
            ("md", "Отчёт об эксперименте"),
            ("txt", "ОТЧЁТ ОБ ЭКСПЕРИМЕНТЕ"),
        ):
            response = client.get(f"/api/runs/{run_id}/export?format={fmt}")
            assert response.status_code == 200
            assert contains in response.text
            assert response.headers["content-disposition"].startswith("attachment")
        json_response = client.get(f"/api/runs/{run_id}/export?format=json")
        data = json.loads(json_response.text)
        assert data["run_id"] == run_id
        assert data["candidates"]

    def test_export_bad_format_400(self, tmp_path):
        factory, _ = fake_factory("complete")
        client, _ = make_client(tmp_path, demo=True, runner_factory=factory)
        task_id = submit_ready_task(client)
        run_id = self._finished_run(client, task_id)
        response = client.get(f"/api/runs/{run_id}/export?format=xml")
        assert response.status_code == 400

    def test_export_unknown_run_404(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        assert client.get("/api/runs/ghost/export?format=md").status_code == 404


# ============================================================================
# Connections CRUD and models
# ============================================================================

class TestConnectionsApi:
    def test_create_list_patch_key_delete(self, tmp_path):
        client, _ = make_client(tmp_path, demo=False)
        created = sec_post(client, "/api/connections", {
            "name": "Мой шлюз",
            "provider": "custom",
            "base_url": "https://gateway.example.com/v1",
            "default_model": "my-model",
            "api_key": SECRET_KEY,
            "max_cost_usd": 2.0,
            "max_calls": 30,
        })
        assert created.status_code == 201
        item = created.json()
        connection_id = item["id"]
        # The key is never in the response
        assert SECRET_KEY not in created.text
        assert item["has_api_key"] is True
        assert item["api_key_mask"] == "••••9876"
        assert item["demo"] is False
        assert item["price_state"] == "unknown"

        listed = client.get("/api/connections").json()["connections"]
        assert [c["id"] for c in listed] == [connection_id]
        assert listed[0]["name"] == "Мой шлюз"

        patch_response = client.patch(
            f"/api/connections/{connection_id}",
            json={"name": "Переименованный шлюз", "max_calls": 44},
            headers={"X-Studio-Request": "1", "Origin": f"http://127.0.0.1:{PORT}"},
        )
        assert patch_response.status_code == 200
        assert patch_response.json()["name"] == "Переименованный шлюз"
        assert patch_response.json()["max_calls"] == 44

        new_key = "sk-BRAND-NEW-4321"
        key_response = sec_post(client, f"/api/connections/{connection_id}/key", {
            "api_key": new_key,
        })
        assert key_response.status_code == 200
        assert new_key not in key_response.text
        assert key_response.json()["api_key_mask"] == "••••4321"

        models = client.get(f"/api/models?connection_id={connection_id}").json()
        assert models["connection_id"] == connection_id
        assert models["models"] == []

        deleted = client.delete(
            f"/api/connections/{connection_id}",
            headers={"X-Studio-Request": "1", "Origin": f"http://127.0.0.1:{PORT}"},
        )
        assert deleted.status_code == 200
        assert client.get("/api/connections").json()["connections"] == []
        assert client.get(f"/api/models?connection_id={connection_id}").status_code == 404

    def test_create_validation_errors(self, tmp_path):
        client, _ = make_client(tmp_path, demo=False)
        empty_name = sec_post(client, "/api/connections", {
            "name": "  ", "base_url": "https://x.example.com",
        })
        assert empty_name.status_code == 400
        bad_auth = sec_post(client, "/api/connections", {
            "name": "X", "base_url": "https://x.example.com", "auth_type": "magic",
        })
        assert bad_auth.status_code == 400
        patch_unknown = client.patch(
            "/api/connections/ghost",
            json={"name": "N"},
            headers={"X-Studio-Request": "1", "Origin": f"http://127.0.0.1:{PORT}"},
        )
        assert patch_unknown.status_code == 404
        key_unknown = sec_post(client, "/api/connections/ghost/key", {"api_key": "k"})
        assert key_unknown.status_code == 404
        delete_unknown = client.delete(
            "/api/connections/ghost",
            headers={"X-Studio-Request": "1", "Origin": f"http://127.0.0.1:{PORT}"},
        )
        assert delete_unknown.status_code == 404

    def test_demo_connections_only_in_demo_and_readonly(self, tmp_path):
        demo_client, _ = make_client(tmp_path, demo=True)
        connections = demo_client.get("/api/connections").json()["connections"]
        assert len(connections) == 3
        assert all(c["demo"] is True for c in connections)
        assert all("ДЕМО" in c["name"] for c in connections)
        assert {c["id"] for c in connections} == {
            "demo-task", "demo-reflection", "demo-evaluator",
        }
        # Read-only: any mutation is refused
        key = sec_post(demo_client, "/api/connections/demo-task/key", {"api_key": "k"})
        assert key.status_code == 400
        deleted = demo_client.delete(
            "/api/connections/demo-task",
            headers={"X-Studio-Request": "1", "Origin": f"http://127.0.0.1:{PORT}"},
        )
        assert deleted.status_code == 400
        models = demo_client.get("/api/models?connection_id=demo-task").json()
        assert models["models"][0]["model_id"] == "demo-model"

        plain_client, _ = make_client(tmp_path, demo=False)
        assert plain_client.get("/api/connections").json()["connections"] == []
        assert plain_client.get("/api/models?connection_id=demo-task").status_code == 404


# ============================================================================
# Providers catalog (honest statuses)
# ============================================================================

class TestProvidersApi:
    def test_catalog_statuses(self, tmp_path):
        client, _ = make_client(tmp_path)
        providers = client.get("/api/providers").json()["providers"]
        by_name = {p["name"]: p for p in providers}
        assert len(providers) == 13
        assert by_name["gigachat"]["status"] == "NOT CONFIGURED"
        assert by_name["yandexgpt"]["status"] == "NOT CONFIGURED"
        assert by_name["openai"]["title"] == "OpenAI"
        for provider in providers:
            assert provider["status"] in ("NOT CONFIGURED", "CONFIGURED", "TESTED")
            assert provider["notes"]


# ============================================================================
# Security: Origin/Referer + X-Studio-Request
# ============================================================================

class TestCsrfProtection:
    def test_post_without_header_403(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        response = client.post("/api/tasks", json={"raw_request": MARKETING_FULL})
        assert response.status_code == 403
        assert "X-Studio-Request" in response.json()["detail"]
        # Nothing was created
        assert client.get("/api/tasks").json()["tasks"] == []

    def test_post_foreign_origin_403(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        response = client.post(
            "/api/tasks",
            json={"raw_request": MARKETING_FULL},
            headers={"X-Studio-Request": "1", "Origin": "http://evil.example.com"},
        )
        assert response.status_code == 403

    def test_post_wrong_port_origin_403(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        response = client.post(
            "/api/tasks",
            json={"raw_request": MARKETING_FULL},
            headers={"X-Studio-Request": "1", "Origin": "http://127.0.0.1:9999"},
        )
        assert response.status_code == 403

    def test_post_foreign_referer_403(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        response = client.post(
            "/api/tasks",
            json={"raw_request": MARKETING_FULL},
            headers={"X-Studio-Request": "1", "Referer": "https://evil.example.com/page"},
        )
        assert response.status_code == 403

    def test_allowed_origins(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        ok_127 = client.post(
            "/api/tasks",
            json={"raw_request": "тест 1"},
            headers={"X-Studio-Request": "1", "Origin": f"http://127.0.0.1:{PORT}"},
        )
        assert ok_127.status_code == 200
        ok_localhost = client.post(
            "/api/tasks",
            json={"raw_request": "тест 2"},
            headers={"X-Studio-Request": "1", "Origin": f"http://localhost:{PORT}"},
        )
        assert ok_localhost.status_code == 200
        ok_no_origin = client.post(
            "/api/tasks",
            json={"raw_request": "тест 3"},
            headers={"X-Studio-Request": "1"},
        )
        assert ok_no_origin.status_code == 200

    def test_get_needs_no_headers(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        assert client.get("/api/state").status_code == 200
        assert client.get("/api/tasks").status_code == 200
        assert client.get("/api/examples").status_code == 200


# ============================================================================
# Secrets never leak; errors are sanitized Russian
# ============================================================================

class TestSecretHygiene:
    def test_no_secrets_in_any_response(self, tmp_path):
        client, _ = make_client(tmp_path, demo=False)
        created = sec_post(client, "/api/connections", {
            "name": "Секретное подключение",
            "base_url": "https://secret.example.com/v1",
            "api_key": SECRET_KEY,
            "secret_headers": {"x-tenant": SECRET_HEADER_VALUE},
        })
        assert created.status_code == 201
        connection_id = created.json()["id"]

        # Mutate more things to collect their responses
        task_id = submit_ready_task(client)
        sec_post(client, f"/api/tasks/{task_id}/prompt", {"generator": "template"}) \
            if PROMPT_GEN_AVAILABLE else None

        responses = [
            client.get("/api/state").text,
            client.get("/api/tasks").text,
            client.get(f"/api/tasks/{task_id}").text,
            client.get("/api/connections").text,
            client.get("/api/providers").text,
            client.get(f"/api/models?connection_id={connection_id}").text,
            client.get("/api/runs").text,
            created.text,
        ]
        for body in responses:
            assert SECRET_KEY not in body
            assert SECRET_HEADER_VALUE not in body
        connections = json.loads(client.get("/api/connections").text)
        assert connections["connections"][0]["api_key_mask"] == "••••9876"
        assert connections["connections"][0]["has_api_key"] is True

    def test_validation_error_sanitized(self, tmp_path):
        client, _ = make_client(tmp_path)
        response = client.post(
            "/api/tasks",
            json={"raw_request": 12345},
            headers={"X-Studio-Request": "1"},
        )
        assert response.status_code == 400
        body = response.text
        assert "pydantic" not in body.lower()
        assert "traceback" not in body.lower()
        assert response.json()["detail"]


# ============================================================================
# Persistence: new app context over the same data dir
# ============================================================================

class TestPersistence:
    def test_tasks_and_runs_survive_restart(self, tmp_path):
        factory, _ = fake_factory("complete")
        client, data_dir = make_client(tmp_path, demo=True, runner_factory=factory)
        task_id = submit_ready_task(client)
        run_id = start_run(client, task_id, "QUICK", seed="seed П").json()["run_id"]
        wait_terminal(client, run_id)

        # "Restart": a brand-new app context over the same data dir.
        client2, _ = make_client(tmp_path, demo=True, runner_factory=factory)
        tasks = client2.get("/api/tasks").json()["tasks"]
        assert [t["task_id"] for t in tasks] == [task_id]
        # Coordinator disclosure (work-cycle block): after restart a task with a
        # saved session is now RESTORED into the live service (continuation
        # feature), so from_history is False and answering works again.
        # The old expectation (frozen snapshot, 404 on answers) encoded the
        # pre-continuation behavior.
        restored_task = client2.get(f"/api/tasks/{task_id}").json()
        assert restored_task["from_history"] is False
        assert restored_task["status"] == "ready"
        assert restored_task["spec"]["raw_request"] == MARKETING_FULL
        assert restored_task["session"]["schema_version"] == 1
        runs = client2.get("/api/runs").json()["runs"]
        assert [r["run_id"] for r in runs] == [run_id]
        restored_run = client2.get(f"/api/runs/{run_id}").json()
        assert restored_run["status"] == "completed"
        assert restored_run["seed_prompt_text"] == "seed П"
        assert restored_run["candidates"]


# ============================================================================
# Coordinator contract updates: demo evaluator JSON + DEEP call math
# ============================================================================

class TestDemoEvaluatorProtocol:
    def test_demo_evaluator_answers_strict_json(self, tmp_path):
        """The demo evaluator must speak A's judge protocol: {"score": 0..1, "comment"}."""
        import json as json_module

        from gepa_studio.app.demo import build_demo_providers

        data_dir = tmp_path / ".gepa_studio"
        data_dir.mkdir(parents=True, exist_ok=True)
        from gepa_studio.pricing import CostTracker
        from gepa_studio.types import BudgetConfig

        tracker = CostTracker(budget=BudgetConfig(max_calls=200))
        providers = build_demo_providers(budget=BudgetConfig(), tracker=tracker)
        answer = providers["evaluator"].chat([
            {"role": "user", "content": "Оцени ответ"},
        ])
        data = json_module.loads(answer)
        assert isinstance(data["score"], (int, float))
        assert 0.0 <= data["score"] <= 1.0
        assert isinstance(data["comment"], str) and data["comment"]

    def test_deep_preview_mentions_call_math(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True)
        task_id = submit_ready_task(client)
        data = client.get(f"/api/budget-preview?task_id={task_id}&mode=DEEP").json()
        assert "metric call" in data["note"]
        assert "× 2" in data["note"] or "×2" in data["note"]

    @pytest.mark.skipif(
        not EXPERIMENTS_AVAILABLE,
        reason="gepa_studio.experiments (workstream A) ещё не подключён",
    )
    def test_demo_deep_full_cycle_real_runner(self, tmp_path):
        client, _ = make_client(tmp_path, demo=True, runner_factory=None)
        task_id = submit_ready_task(client)
        response = start_run(client, task_id, "DEEP",
                             providers={"task": "demo", "reflection": "demo", "evaluator": "demo"},
                             budget={"max_cost_usd": 1.0, "max_calls": 200, "max_metric_calls": 4})
        assert response.status_code == 202
        finished = wait_terminal(client, response.json()["run_id"], timeout=90)
        assert finished["status"] == "completed"
        assert finished["comparison"] is not None
        assert "seed" in finished["comparison"]
        assert finished["cost"]["total_cost_usd"] == 0.0
        assert finished["cost"]["has_unknown_cost"] is False


# ============================================================================
# CLI launcher
# ============================================================================

class TestCli:
    def test_parse_defaults(self):
        from gepa_studio.app.__main__ import build_parser

        args = build_parser().parse_args([])
        assert args.port == 8765
        assert args.demo is False
        args = build_parser().parse_args(["--demo", "--port", "9001"])
        assert args.demo is True
        assert args.port == 9001

    def test_busy_port_russian_message(self, tmp_path, capsys):
        import socket

        from gepa_studio.app.__main__ import main

        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 8791))
        blocker.listen(1)
        try:
            exit_code = main(["--port", "8791"])
            assert exit_code == 1
        finally:
            blocker.close()
        captured = capsys.readouterr()
        assert "занят" in captured.err
        assert "--port" in captured.err
