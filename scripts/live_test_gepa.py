"""Live GEPA test through the Provider Manager — Mistral AI.

Owner-approved constraints (2026-12-23):
- Provider: Mistral AI only (no switching to other providers)
- Model: mistral-small-latest (if available to the key; checked via GET /models)
- max_metric_calls = 10 (GEPA evaluation budget)
- max_cost_usd = 0.10 (hard provider-side budget, shared across roles)
- timeout = 60 s, max_retries = 1
- No image/video generation, no additional paid services
- If cost cannot be verified or the budget cannot be enforced: STOP and report

The script NEVER prints the API key. It reads .env locally.

Usage:
    .venv/scripts/python.exe scripts/live_test_gepa.py

Requires .env in the project root with:
    GEPA_STUDIO_PROVIDER_MISTRAL_API_KEY=<your key>
Optional (role assignment, one key, different models allowed):
    GEPA_STUDIO_ROLE_TASK_MODEL=mistral:mistral-small-latest
    GEPA_STUDIO_ROLE_REFLECTION_MODEL=mistral:mistral-small-latest
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

# ---------------------------------------------------------------------------
# Owner-approved constants (do not change without owner approval)
# ---------------------------------------------------------------------------
PROVIDER_NAME = "mistral"
DEFAULT_MODEL = "mistral-small-latest"
MAX_METRIC_CALLS = 10
MAX_COST_USD = 0.10
TIMEOUT_SECONDS = 60.0
MAX_RETRIES = 1

SEED_PROMPT = "You are a helpful assistant. Answer the question briefly."

TRAINSET = [
    {"input": "What is 2+2?", "additional_context": {}, "answer": "4"},
    {"input": "What is the capital of France?", "additional_context": {}, "answer": "Paris"},
    {"input": "How many days are in a week?", "additional_context": {}, "answer": "7"},
    {"input": "What color is the sky on a clear day?", "additional_context": {}, "answer": "blue"},
    {"input": "What is the opposite of hot?", "additional_context": {}, "answer": "cold"},
]


def load_env(path: Path) -> dict[str, str]:
    """Minimal .env parser (no extra dependency). Never prints values."""
    result: dict[str, str] = {}
    if not path.exists():
        return result
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        result[key.strip()] = value.strip().strip('"').strip("'")
    return result


def main() -> int:
    from gepa import optimize
    from gepa_studio.gepa_bridge import as_reflection_lm, as_task_lm
    from gepa_studio.pricing import CostTracker
    from gepa_studio.registry import ProviderRegistry
    from gepa_studio.types import BudgetConfig, ModelRole, ProviderStatus

    env = load_env(PROJECT_ROOT / ".env")
    # Inject into os.environ for the registry
    import os
    for k, v in env.items():
        os.environ.setdefault(k, v)

    reg = ProviderRegistry()
    status = reg.status_of(PROVIDER_NAME)
    print(f"Provider '{PROVIDER_NAME}' status: {status.value}")
    if status is ProviderStatus.NOT_CONFIGURED:
        print("\nSTOP: API key is not configured.")
        print("Add this line to D:\\GEPA-Prompt-Studio-RU\\.env (create the file if needed):")
        print("    GEPA_STUDIO_PROVIDER_MISTRAL_API_KEY=<your key>")
        print("The .env file is in .gitignore and never committed. Do not paste the key in chat.")
        return 2

    budget = BudgetConfig(
        max_cost_usd=MAX_COST_USD,
        timeout_seconds=TIMEOUT_SECONDS,
        max_retries=MAX_RETRIES,
    )
    tracker = CostTracker(budget=budget)  # shared across roles: one global budget

    # Role assignment: one key, models may differ per role (owner requirement).
    # Defaults to mistral-small-latest for both roles if env not set.
    os.environ.setdefault("GEPA_STUDIO_ROLE_TASK_MODEL", f"{PROVIDER_NAME}:{DEFAULT_MODEL}")
    os.environ.setdefault("GEPA_STUDIO_ROLE_REFLECTION_MODEL", f"{PROVIDER_NAME}:{DEFAULT_MODEL}")

    task_provider = reg.create_for_role(ModelRole.TASK, budget=budget, tracker=tracker)
    reflection_provider = reg.create_for_role(ModelRole.REFLECTION, budget=budget, tracker=tracker)
    print(f"task_model:       {task_provider.config.name}:{task_provider.model}")
    print(f"reflection_model: {reflection_provider.config.name}:{reflection_provider.model}")

    # --- Pre-flight: list models available to the key (owner requirement) ---
    print("\n--- Pre-flight: GET /models ---")
    try:
        model_ids = task_provider.list_models()
    except Exception as exc:
        print(f"STOP: could not list models: {type(exc).__name__}: {exc}")
        print("Per owner instruction: stopping when API behavior cannot be verified.")
        return 3
    print(f"Models available to this key ({len(model_ids)}):")
    for m in model_ids:
        print(f"  - {m}")
    if task_provider.model not in model_ids:
        print(f"\nWARNING: '{task_provider.model}' is NOT in the list of available models.")
        print("Per owner instruction: stop and report instead of switching models.")
        return 4
    print(f"'{task_provider.model}' is available. Proceeding.")

    # --- Live GEPA optimization ---
    print("\n--- Live GEPA run (max_metric_calls=%d, max_cost_usd=%.2f) ---"
          % (MAX_METRIC_CALLS, MAX_COST_USD))
    run_dir = PROJECT_ROOT / "outputs" / f"live_test_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}"
    run_dir.mkdir(parents=True, exist_ok=True)

    run_error: str | None = None
    result = None
    try:
        result = optimize(
            seed_candidate={"system_prompt": SEED_PROMPT},
            trainset=TRAINSET,
            task_lm=as_task_lm(task_provider),
            reflection_lm=as_reflection_lm(reflection_provider),
            max_metric_calls=MAX_METRIC_CALLS,
            run_dir=str(run_dir),
            display_progress_bar=False,
            seed=42,
        )
    except Exception as exc:
        run_error = f"{type(exc).__name__}: {exc}"
        print(f"\nGEPA run ended with error: {run_error}")

    # --- Honest cost verification (owner requirement) ---
    print("\n--- Cost verification ---")
    summary = tracker.summary()
    print(f"Provider calls recorded: {summary['calls']}")
    print(f"Prompt tokens: {summary['prompt_tokens']}")
    print(f"Completion tokens: {summary['completion_tokens']}")
    print(f"Total cost (declared prices): {summary['total_cost_usd']} USD")

    zero_usage_successes = [
        r for r in tracker.records
        if r.success and r.prompt_tokens == 0 and r.completion_tokens == 0
        and r.error_kind is None
    ]
    # list_models calls are zero-token by design; chat calls must report usage
    chat_zero = [r for r in zero_usage_successes if r.latency_seconds > 0.05]
    cost_verified = summary["total_cost_usd"] is not None and not chat_zero
    if summary["total_cost_usd"] is None:
        print("STOP: cost could not be computed (unknown prices).")
        cost_verified = False
    if chat_zero:
        print("WARNING: some chat calls returned no usage data — cost may be understated.")
        cost_verified = False
    if not cost_verified:
        print("Per owner instruction: cost cannot be fully verified — stopping and reporting.")

    # --- Results ---
    report: dict = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "provider": PROVIDER_NAME,
        "task_model": task_provider.model,
        "reflection_model": reflection_provider.model,
        "max_metric_calls": MAX_METRIC_CALLS,
        "max_cost_usd": MAX_COST_USD,
        "seed_prompt": SEED_PROMPT,
        "trainset_size": len(TRAINSET),
        "run_error": run_error,
        "cost_summary": summary,
        "cost_verified": cost_verified,
        "models_available": model_ids,
    }
    if result is not None:
        best_idx = result.best_idx
        report.update({
            "num_candidates": len(result.candidates),
            "best_candidate": result.best_candidate,
            "val_aggregate_scores": result.val_aggregate_scores,
            "best_idx": best_idx,
            "seed_score": result.val_aggregate_scores[0] if result.val_aggregate_scores else None,
            "best_score": result.val_aggregate_scores[best_idx] if result.val_aggregate_scores else None,
        })
        print("\n--- Optimization result ---")
        print(f"Candidates explored: {len(result.candidates)}")
        print(f"Seed score: {report['seed_score']}")
        print(f"Best score: {report['best_score']} (candidate #{best_idx})")
        print(f"Seed prompt:    {SEED_PROMPT!r}")
        print(f"Best prompt:    {result.best_candidate!r}")
        improved = (report["best_score"] or 0) > (report["seed_score"] or 0)
        new_candidate = len(result.candidates) > 1
        print(f"GEPA proposed new candidate(s): {new_candidate}")
        print(f"Score improved vs seed: {improved}")
        if not improved:
            print("Honest note: optimization did NOT improve the score in this run.")
        report["improved"] = improved
        report["new_candidate_proposed"] = new_candidate

    report_path = run_dir / "live_test_report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"\nReport saved: {report_path}")
    print(f"GEPA run_dir: {run_dir}")

    # Mark provider TESTED only if a real successful chat call happened
    if any(r.success and r.completion_tokens > 0 for r in tracker.records):
        print(f"\nProvider status after live call: TESTED (real call succeeded)")
    else:
        print(f"\nProvider status remains: {status.value} (no successful chat call)")
    return 0 if result is not None else 1


if __name__ == "__main__":
    sys.exit(main())
