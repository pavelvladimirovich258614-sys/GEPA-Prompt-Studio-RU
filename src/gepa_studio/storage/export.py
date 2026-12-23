"""Public export of run results (contract B §4.1) — md / json / txt.

The export contains ONLY public result fields (prompts, statuses,
evaluations, costs). Connection parameters (base URLs, ids, budget configs)
and secrets never enter the export: the run record is written without
secret material, and the exporter additionally applies a strict field
whitelist (defense in depth) before rendering.
"""

from __future__ import annotations

import json
from typing import Any, Optional

__all__ = ["export_run", "UnsupportedExportFormat", "public_run_view"]

SUPPORTED_FORMATS = ("md", "json", "txt")

#: Top-level run fields allowed in an export (everything else is dropped).
_EXPORT_TOP_FIELDS = (
    "run_id", "task_id", "mode", "status", "demo", "created_at",
    "finished_at", "seed_prompt_text", "best_prompt_text", "error",
)


class UnsupportedExportFormat(ValueError):
    """Requested export format is not one of md/json/txt."""


def public_run_view(run_dict: dict) -> dict:
    """Whitelisted, export-safe view of a stored run record.

    ``run_dict`` is the shape returned by HistoryStore.get_run(): top-level
    columns plus parsed ``result`` and ``cost`` dicts.
    """
    result = run_dict.get("result") or {}
    cost_raw = run_dict.get("cost") or {}
    view: dict[str, Any] = {key: run_dict.get(key) for key in _EXPORT_TOP_FIELDS}
    view["demo"] = bool(run_dict.get("demo"))
    view["candidates"] = list(result.get("candidates") or [])
    view["evaluations"] = list(result.get("evaluations") or [])
    view["criteria"] = list(result.get("criteria") or [])
    view["comparison"] = result.get("comparison")
    claim = result.get("claim_note") or run_dict.get("claim_note") or ""
    view["claim_note"] = str(claim)
    view["calls_used"] = result.get("calls_used")
    view["cost"] = {
        "total_cost_usd": cost_raw.get("total_cost_usd"),
        "confirmed_cost_usd": cost_raw.get("confirmed_cost_usd"),
        "has_unknown_cost": bool(cost_raw.get("has_unknown_cost", False)),
        "calls": cost_raw.get("calls", cost_raw.get("sent_calls", 0)),
        "attempts": cost_raw.get(
            "http_attempts_incl_retries",
            cost_raw.get("http_attempts", cost_raw.get("attempts", 0)),
        ),
        "prompt_tokens": cost_raw.get("prompt_tokens", 0),
        "completion_tokens": cost_raw.get("completion_tokens", 0),
        "reserved_cost_usd": cost_raw.get("reserved_cost_usd", 0.0),
    }
    return view


def export_run(run_dict: dict, fmt: str) -> str:
    """Render one run record as Markdown / JSON / plain text.

    Raises UnsupportedExportFormat for anything but md/json/txt.
    """
    if fmt not in SUPPORTED_FORMATS:
        raise UnsupportedExportFormat(
            f"Unsupported export format {fmt!r}; expected one of {SUPPORTED_FORMATS}"
        )
    view = public_run_view(run_dict)
    if fmt == "json":
        return json.dumps(view, ensure_ascii=False, indent=2)
    if fmt == "md":
        return _render_md(view)
    return _render_txt(view)


# ---------------------------------------------------------------------------
# Rendering helpers
# ---------------------------------------------------------------------------

def _money(value: Optional[float]) -> str:
    if value is None:
        return "неизвестна"
    try:
        return f"${float(value):.4f}"
    except (TypeError, ValueError):
        return "неизвестна"


def _demo_line(demo: bool) -> str:
    return (
        "да — ДЕМОНСТРАЦИОННЫЙ РЕЖИМ: модели подменены, результат не "
        "подтверждает качество реальных моделей"
        if demo else "нет"
    )


def _status_line(status: Optional[str]) -> str:
    titles = {
        "queued": "в очереди",
        "running": "выполняется",
        "completed": "завершён",
        "stopped_by_user": "остановлен пользователем",
        "stopped_by_budget": "остановлен по бюджету",
        "error": "ошибка",
        "unsupported": "не поддерживается для этой задачи",
    }
    if not status:
        return "—"
    return f"{status} ({titles.get(status, 'неизвестный статус')})"


def _dict_bullets(items: Any, indent: str = "") -> list[str]:
    """Generic readable rendering of evaluation dicts (robust to shapes)."""
    lines: list[str] = []
    if isinstance(items, dict):
        for key, value in items.items():
            if isinstance(value, dict):
                lines.append(f"{indent}- {key}:")
                lines.extend(_dict_bullets(value, indent + "  "))
            elif isinstance(value, list):
                lines.append(f"{indent}- {key}: " + "; ".join(str(v) for v in value))
            else:
                lines.append(f"{indent}- {key}: {value}")
    elif isinstance(items, list):
        for item in items:
            lines.extend(_dict_bullets(item, indent))
    else:
        lines.append(f"{indent}- {items}")
    return lines


def _render_md(d: dict) -> str:
    lines: list[str] = ["# Отчёт об эксперименте", ""]
    lines.append(f"- Режим: {d.get('mode') or '—'}")
    lines.append(f"- Статус: {_status_line(d.get('status'))}")
    lines.append(f"- Демонстрационный режим: {_demo_line(bool(d.get('demo')))}")
    lines.append(f"- Идентификатор задачи: {d.get('task_id') or '—'}")
    lines.append(f"- Идентификатор запуска: {d.get('run_id') or '—'}")
    lines.append(f"- Создан: {d.get('created_at') or '—'}")
    lines.append(f"- Завершён: {d.get('finished_at') or '—'}")
    lines.append("")

    lines.append("## Заявление о результате")
    lines.append("")
    lines.append(d.get("claim_note") or "—")
    lines.append("")

    lines.append("## Исходный (seed) промпт")
    lines.append("")
    lines.append("```")
    lines.append(d.get("seed_prompt_text") or "—")
    lines.append("```")
    lines.append("")

    lines.append("## Лучший промпт")
    lines.append("")
    lines.append("```")
    lines.append(d.get("best_prompt_text") or "—")
    lines.append("```")
    lines.append("")

    candidates = d.get("candidates") or []
    lines.append(f"## Кандидаты ({len(candidates)})")
    lines.append("")
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        title = candidate.get("text", "")
        iteration = candidate.get("iteration", "?")
        score = candidate.get("score", "?")
        source = candidate.get("source", "?")
        lines.append(f"### Кандидат {iteration} (оценка {score}, источник: {source})")
        lines.append("")
        lines.append("```")
        lines.append(str(title))
        lines.append("```")
        lines.append("")

    evaluations = d.get("evaluations") or []
    lines.append("## Оценки")
    lines.append("")
    if evaluations:
        lines.extend(_dict_bullets(evaluations))
    else:
        lines.append("—")
    lines.append("")

    criteria = d.get("criteria") or []
    lines.append("## Критерии оценки")
    lines.append("")
    if criteria:
        lines.extend(_dict_bullets(criteria))
    else:
        lines.append("—")
    lines.append("")

    comparison = d.get("comparison")
    lines.append("## Сравнение (seed против оптимизированного)")
    lines.append("")
    if comparison:
        lines.extend(_dict_bullets(comparison))
    else:
        lines.append("— (сравнение не выполнялось)")
    lines.append("")

    cost = d.get("cost") or {}
    lines.append("## Расходы")
    lines.append("")
    unknown_note = (
        "да — часть вызовов не имеет подтверждённой стоимости (не считается бесплатной)"
        if cost.get("has_unknown_cost") else "нет"
    )
    lines.append(f"- Итоговая стоимость: {_money(cost.get('total_cost_usd'))}")
    lines.append(f"- Неизвестная стоимость: {unknown_note}")
    lines.append(f"- Вызовов (логических): {cost.get('calls', 0)}")
    lines.append(f"- HTTP-попыток (с повторами): {cost.get('attempts', 0)}")
    lines.append(f"- Зарезервировано (в полёте): {_money(cost.get('reserved_cost_usd'))}")
    lines.append("")

    lines.append("## Ошибка")
    lines.append("")
    lines.append(d.get("error") or "—")
    lines.append("")
    return "\n".join(lines)


def _render_txt(d: dict) -> str:
    lines: list[str] = ["ОТЧЁТ ОБ ЭКСПЕРИМЕНТЕ", "=" * 60, ""]
    lines.append(f"Режим: {d.get('mode') or '-'}")
    lines.append(f"Статус: {_status_line(d.get('status'))}")
    lines.append(f"Демонстрационный режим: {'да' if d.get('demo') else 'нет'}")
    lines.append(f"Задача: {d.get('task_id') or '-'}")
    lines.append(f"Запуск: {d.get('run_id') or '-'}")
    lines.append(f"Создан: {d.get('created_at') or '-'}")
    lines.append(f"Завершён: {d.get('finished_at') or '-'}")
    lines.append("")
    lines.append("ЗАЯВЛЕНИЕ О РЕЗУЛЬТАТЕ:")
    lines.append(d.get("claim_note") or "-")
    lines.append("")
    lines.append("ИСХОДНЫЙ (SEED) ПРОМПТ:")
    lines.append(d.get("seed_prompt_text") or "-")
    lines.append("")
    lines.append("ЛУЧШИЙ ПРОМПТ:")
    lines.append(d.get("best_prompt_text") or "-")
    lines.append("")
    candidates = d.get("candidates") or []
    lines.append(f"КАНДИДАТЫ ({len(candidates)}):")
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        lines.append(
            f"  [{candidate.get('iteration', '?')}] оценка {candidate.get('score', '?')}"
            f" ({candidate.get('source', '?')}):"
        )
        for line in str(candidate.get("text", "")).splitlines() or [""]:
            lines.append("    " + line)
    lines.append("")
    lines.append("ОЦЕНКИ:")
    lines.extend("  " + item for item in _dict_bullets(d.get("evaluations")) or ["  -"])
    lines.append("")
    lines.append("КРИТЕРИИ ОЦЕНКИ:")
    lines.extend("  " + item for item in _dict_bullets(d.get("criteria")) or ["  -"])
    lines.append("")
    comparison = d.get("comparison")
    lines.append("СРАВНЕНИЕ (SEED ПРОТИВ ОПТИМИЗИРОВАННОГО):")
    if comparison:
        lines.extend("  " + item for item in _dict_bullets(comparison))
    else:
        lines.append("  - (сравнение не выполнялось)")
    lines.append("")
    cost = d.get("cost") or {}
    lines.append("РАСХОДЫ:")
    lines.append(f"  Итоговая стоимость: {_money(cost.get('total_cost_usd'))}")
    lines.append(
        "  Неизвестная стоимость: "
        + ("да (не считается бесплатной)" if cost.get("has_unknown_cost") else "нет")
    )
    lines.append(f"  Вызовов (логических): {cost.get('calls', 0)}")
    lines.append(f"  HTTP-попыток (с повторами): {cost.get('attempts', 0)}")
    lines.append(f"  Зарезервировано (в полёте): {_money(cost.get('reserved_cost_usd'))}")
    lines.append("")
    lines.append("ОШИБКА:")
    lines.append(d.get("error") or "-")
    lines.append("")
    return "\n".join(lines)
