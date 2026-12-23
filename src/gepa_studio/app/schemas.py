"""HTTP serialization of studio objects (contract B §4.3).

``state_to_dict`` is THE contract between the backend (this workstream) and
the static frontend (workstream C): its exact JSON shape is fixed by
.dev_contracts.md §4.3 and must not drift. Extra keys added on top of the
contract state (``from_history``, ``seed_prompt``) are appended by the
endpoints, not by ``state_to_dict``.
"""

from __future__ import annotations

from typing import Any, Optional

from gepa_studio.task import TaskClassification, TaskField, TaskPreparationState, TaskSpec

__all__ = [
    "state_to_dict",
    "spec_from_state_dict",
    "classification_from_state_dict",
    "attach_session",
    "prompt_to_dict",
    "run_to_response",
    "connection_to_dict",
]


# ---------------------------------------------------------------------------
# Task preparation state
# ---------------------------------------------------------------------------

def _value_to_json(value: Any) -> Any:
    """TaskField values: str stays str, tuple (multi-value fields) -> list."""
    if value is None:
        return None
    if isinstance(value, tuple):
        return [str(item) for item in value]
    return str(value)


def _value_from_json(value: Any) -> Any:
    """Inverse of _value_to_json: list -> tuple, scalars unchanged."""
    if isinstance(value, list):
        return tuple(str(item) for item in value)
    return value


def state_to_dict(state: TaskPreparationState) -> dict:
    """Serialize TaskPreparationState exactly per contract §4.3."""
    spec = state.spec
    fields: dict[str, dict] = {}
    for field in TaskField:
        fact = spec.user_facts.get(field)
        assumption = spec.assumptions.get(field)
        if fact is not None:
            origin, confirmed, value = "user_fact", True, fact.value
        elif assumption is not None:
            origin, confirmed, value = "assumption", False, assumption.value
        else:
            origin, confirmed, value = "none", False, None
        fields[field.value] = {
            "value": _value_to_json(value),
            "origin": origin,
            "confirmed": confirmed,
        }

    user_facts = [
        {
            "field": fact.field.value,
            "value": _value_to_json(fact.value),
            "origin": fact.origin,
            "evidence": fact.evidence,
        }
        for fact in spec.user_facts.values()
    ]
    assumptions = [
        {
            "field": assumption.field.value,
            "value": _value_to_json(assumption.value),
            "inferred_by": assumption.inferred_by,
            "reason": assumption.reason,
        }
        for assumption in spec.assumptions.values()
    ]

    classification = classification_to_dict(state.classification)

    questions = [
        {
            "question_id": question.question_id,
            "field": question.field,
            "text": question.text,
            "required": question.required,
            "options": list(question.options) or None,
            "option_titles": list(question.option_titles) or None,
            "hint": question.hint or None,
        }
        for question in state.questions
    ]
    blockers = [
        {
            "kind": blocker.kind,
            "field": blocker.field,
            "description": blocker.description,
            "askable": blocker.askable,
        }
        for blocker in state.blockers
    ]

    return {
        "task_id": state.task_id,
        "status": state.status,
        "status_note": state.status_note,
        "analysis_kind": state.analysis_kind,
        "spec": {
            "raw_request": spec.raw_request,
            "fields": fields,
            "user_facts": user_facts,
            "assumptions": assumptions,
            "declined": sorted(field.value for field in spec.declined_fields),
        },
        "classification": classification,
        "questions": questions,
        "answered_question_ids": list(state.answered_question_ids),
        "declined_fields": list(state.declined_fields),
        "blockers": blockers,
        "analysis_error": state.analysis_error,
    }


def classification_to_dict(
    classification: Optional[TaskClassification],
) -> Optional[dict]:
    if classification is None:
        return None
    return {
        "primary": classification.primary,
        "selected": list(classification.selected),
        "artifacts": list(classification.artifacts),
        "is_ambiguous": classification.is_ambiguous,
        "ambiguity_between": list(classification.ambiguity_between),
        "confidence": classification.confidence,
        "category_resolved_by": classification.category_resolved_by,
    }


# ---------------------------------------------------------------------------
# Session snapshot attachment (workstream A, task A1)
# ---------------------------------------------------------------------------

def attach_session(payload: dict, service, task_id=None) -> dict:
    """Add the session snapshot under ``payload["session"]``.

    Workstream A helper for the coordinator's main.py wiring: the endpoints
    that persist a task state (task submit, answers, prompt generation) call
    this right before ``history.save_task_snapshot(payload)``, so the stored
    state_json carries a restorable session snapshot and the task survives
    an application restart (continue-clarifications flow).

    ``task_id`` defaults to ``payload["task_id"]``. The service must hold
    the live session (export_session raises KeyError otherwise) — a
    from-history payload has no live session and must not be re-attached.
    """
    resolved = task_id if task_id is not None else payload.get("task_id")
    payload["session"] = service.export_session(resolved)
    return payload


# ---------------------------------------------------------------------------
# Rebuilding domain objects from the serialized state (for run threads)
# ---------------------------------------------------------------------------

def spec_from_state_dict(state_dict: dict) -> TaskSpec:
    """Rebuild an INDEPENDENT TaskSpec copy from a serialized state dict.

    The run worker thread uses the copy so a concurrent answer to the live
    task can never mutate data under an in-flight experiment.
    """
    spec_block = (state_dict or {}).get("spec") or {}
    spec = TaskSpec(raw_request=str(spec_block.get("raw_request") or "").strip())
    for fact in spec_block.get("user_facts") or []:
        spec.set_user_fact(
            TaskField(fact["field"]),
            _value_from_json(fact.get("value")),
            origin=fact.get("origin") or "answer",
            evidence=fact.get("evidence") or "",
        )
    for assumption in spec_block.get("assumptions") or []:
        spec.add_assumption(
            TaskField(assumption["field"]),
            _value_from_json(assumption.get("value")),
            inferred_by=assumption.get("inferred_by") or "unknown",
            reason=assumption.get("reason") or "",
        )
    for field_name in spec_block.get("declined") or []:
        spec.declare_declined(TaskField(field_name))
    return spec


def classification_from_state_dict(state_dict: dict) -> Optional[TaskClassification]:
    """Rebuild TaskClassification from a serialized state dict (scores lost
    by design: they are internal classifier details, never serialized)."""
    block = (state_dict or {}).get("classification")
    if not block:
        return None
    return TaskClassification(
        primary=block["primary"],
        scores=(),
        selected=tuple(block.get("selected") or ()),
        artifacts=tuple(block.get("artifacts") or ()),
        is_ambiguous=bool(block.get("is_ambiguous")),
        ambiguity_between=tuple(block.get("ambiguity_between") or ()),
        confidence=block.get("confidence") or "unknown",
        analyzer_kind=state_dict.get("analysis_kind") or "rule",
        category_resolved_by=block.get("category_resolved_by") or "",
    )


# ---------------------------------------------------------------------------
# Generated prompt (prompt_gen contract A)
# ---------------------------------------------------------------------------

def prompt_to_dict(prompt: Any) -> dict:
    """Serialize a GeneratedPrompt per contract §4.3."""
    return {
        "prompt_text": prompt.prompt_text,
        "parts": [
            {"artifact_kind": part.artifact_kind, "title": part.title, "text": part.text}
            for part in prompt.parts
        ],
        "goal": prompt.goal,
        "constraints": list(prompt.constraints),
        "output_format": prompt.output_format,
        "output_language": prompt.output_language,
        "used_facts": list(prompt.used_facts),
        "used_assumptions": [
            {"field": field_name, "value": value}
            for field_name, value in prompt.used_assumptions
        ],
        "warnings": list(prompt.warnings),
        "generation_method": prompt.generation_method,
        "ready": prompt.ready,
    }


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------

def run_to_response(run: dict) -> dict:
    """HTTP shape of one run record (contract §4.3), from a HistoryStore row."""
    result = run.get("result") or {}
    cost_raw = run.get("cost") or {}
    cost = {
        "total_cost_usd": cost_raw.get("total_cost_usd"),
        "has_unknown_cost": bool(cost_raw.get("has_unknown_cost", False)),
        "calls": cost_raw.get("calls", 0),
        # Canonical form (cross-review #5/#6): "calls" = logical calls,
        # "sent_calls" = actually sent ones (None = unknown, never invented),
        # "confirmed_cost_usd" = confirmed part (None = none).
        "sent_calls": cost_raw.get("sent_calls"),
        # tracker.summary() names it "http_attempts_incl_retries"; the
        # experiments runner's reduced summary names it "http_attempts".
        "attempts": cost_raw.get(
            "http_attempts_incl_retries",
            cost_raw.get("http_attempts", cost_raw.get("attempts", 0)),
        ),
        "confirmed_cost_usd": cost_raw.get("confirmed_cost_usd"),
        "reserved_cost_usd": cost_raw.get("reserved_cost_usd", 0.0),
    }
    return {
        "run_id": run.get("run_id"),
        "task_id": run.get("task_id"),
        "mode": run.get("mode"),
        "status": run.get("status"),
        "demo": bool(run.get("demo")),
        "created_at": run.get("created_at"),
        "finished_at": run.get("finished_at"),
        "seed_prompt_text": run.get("seed_prompt_text"),
        "best_prompt_text": run.get("best_prompt_text"),
        "candidates": list(result.get("candidates") or []),
        "evaluations": list(result.get("evaluations") or []),
        "criteria": list(result.get("criteria") or []),
        "comparison": result.get("comparison"),
        "claim_note": result.get("claim_note", ""),
        "error": run.get("error"),
        "cost": cost,
        # Prompt-version binding (workstream A, task A2): runs stored before
        # versioning carry their prompt text directly and have no version —
        # an honest "legacy" marker, never a silent rewrite of history.
        "prompt_version_id": (run.get("params") or {}).get("prompt_version_id"),
        "prompt_version_number": (run.get("params") or {}).get(
            "prompt_version_number"
        ),
        "prompt_version_legacy": (
            run.get("params") or {}
        ).get("prompt_version_id") is None,
        # Chain runs: steps with per-step state/result/error (None otherwise).
        "chain": result.get("chain"),
        "rerun_of": (run.get("params") or {}).get("rerun_of"),
    }


# ---------------------------------------------------------------------------
# Connections
# ---------------------------------------------------------------------------

def connection_to_dict(
    cfg,
    *,
    has_api_key: bool,
    api_key_mask: Optional[str],
    models_count: int,
    demo: bool,
) -> dict:
    """Public connection view — NO keys, NO secret header values."""
    price_state = (
        "declared"
        if cfg.price_input_per_1m is not None and cfg.price_output_per_1m is not None
        else "unknown"
    )
    return {
        "id": cfg.id,
        "name": cfg.name,
        "provider": cfg.provider,
        "base_url": cfg.base_url,
        "default_model": cfg.default_model,
        "auth_type": cfg.auth_type.value if hasattr(cfg.auth_type, "value") else str(cfg.auth_type),
        "has_api_key": bool(has_api_key),
        "api_key_mask": api_key_mask,
        "enabled": bool(cfg.enabled),
        "max_cost_usd": cfg.max_cost_usd,
        "max_calls": cfg.max_calls,
        "price_input_per_1m": cfg.price_input_per_1m,
        "price_output_per_1m": cfg.price_output_per_1m,
        "price_state": price_state,
        "models_count": models_count,
        "demo": demo,
    }
