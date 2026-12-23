"""Demo mode content (contract B §4.4).

- Five demo requests served by GET /api/examples.
- Virtual demo connections (ids demo-task / demo-reflection / demo-evaluator,
  names contain «ДЕМО»): they exist ONLY while the app runs with --demo and
  are read-only; they are never written to connections.json.
- Demo providers: MockProvider doubles with meaningful Russian responses per
  role (task / reflection / evaluator), sharing one per-run CostTracker.
  Declared prices are 0.0 — demo calls are free and never touch the network.
"""

from __future__ import annotations

import json
from typing import Optional, Sequence

from gepa_studio.providers.mock import MockProvider
from gepa_studio.pricing import CostTracker
from gepa_studio.types import BudgetConfig, ModelRole, ProviderConfig

__all__ = [
    "DEMO_EXAMPLES",
    "DEMO_CONNECTIONS",
    "DEMO_ROLE_CONNECTIONS",
    "is_demo_connection_id",
    "demo_connection_dicts",
    "build_demo_providers",
]

#: Five demo requests (owner scenarios): marketing post, Python task,
#: agent system instruction, SKILL.md, ambiguous «сделай красиво».
DEMO_EXAMPLES: tuple[dict, ...] = (
    {
        "id": "marketing_post",
        "title": "Маркетинговый пост",
        "request": (
            "Напиши продающий пост для Telegram-канала о новом курсе по "
            "промпт-инжинирингу. Цель: записать людей на бесплатный вебинар. "
            "Аудитория: владельцы малого бизнеса. Формат: пост до 800 символов. "
            "Язык: русский. Ограничения: без обещаний дохода."
        ),
    },
    {
        "id": "python_task",
        "title": "Python-задача",
        "request": (
            "Напиши скрипт на Python, который читает CSV-файл и считает "
            "описательную статистику по числовым колонкам. Формат: консольный "
            "скрипт с аргументами командной строки. Язык: русский (комментарии)."
        ),
    },
    {
        "id": "agent_system_prompt",
        "title": "Системная инструкция агента",
        "request": (
            "Создай системный промпт для агента поддержки клиентов "
            "интернет-магазина. Аудитория: покупатели с вопросами о заказах и "
            "доставке. Формат: системный промпт с правилами поведения и "
            "эскалации. Ограничения: не обещать скидки от себя."
        ),
    },
    {
        "id": "skill_md",
        "title": "Навык SKILL.md",
        "request": (
            "Сделай SKILL.md навык для проверки договоров на риски. Цель: "
            "помощник юриста находит подозрительные пункты в договорах. "
            "Формат: SKILL.md с инструкциями и чек-листом."
        ),
    },
    {
        "id": "vague",
        "title": "Неоднозначный запрос",
        "request": "Сделай красиво",
    },
)

#: Role -> virtual demo connection id (they appear in /api/connections).
DEMO_ROLE_CONNECTIONS: dict[str, str] = {
    "task": "demo-task",
    "reflection": "demo-reflection",
    "evaluator": "demo-evaluator",
}

_DEMO_CONNECTION_TITLES = {
    "task": "ДЕМО: модель задачи (подменная)",
    "reflection": "ДЕМО: модель рефлексии (подменная)",
    "evaluator": "ДЕМО: модель оценки (подменная)",
}

DEMO_MODEL_ID = "demo-model"

#: Virtual demo connection ids.
DEMO_CONNECTIONS: tuple[str, ...] = tuple(DEMO_ROLE_CONNECTIONS.values())


def is_demo_connection_id(value: str) -> bool:
    return value in DEMO_ROLE_CONNECTIONS.values()


def demo_connection_dicts() -> list[dict]:
    """Public /api/connections entries of the virtual demo connections."""
    items: list[dict] = []
    for role, connection_id in DEMO_ROLE_CONNECTIONS.items():
        items.append({
            "id": connection_id,
            "name": _DEMO_CONNECTION_TITLES[role],
            "provider": "mock",
            "base_url": "demo://local (подменённый провайдер, без сети)",
            "default_model": DEMO_MODEL_ID,
            "auth_type": "none",
            "has_api_key": False,
            "api_key_mask": None,
            "enabled": True,
            "max_cost_usd": None,
            "max_calls": None,
            "price_input_per_1m": 0.0,
            "price_output_per_1m": 0.0,
            "price_state": "declared",
            "models_count": 1,
            "demo": True,
        })
    return items


# ---------------------------------------------------------------------------
# Demo providers
# ---------------------------------------------------------------------------

#: Declared demo prices are ZERO: mock calls are free and metered as $0.
_DEMO_PROVIDER_CONFIG = ProviderConfig(
    name="demo",
    default_model=DEMO_MODEL_ID,
    price_input_per_1m=0.0,
    price_output_per_1m=0.0,
    notes="Demo mock provider: no network, no real model, no cost.",
)

_REFLECTION_RESPONSE = (
    "Предлагаю улучшенный вариант промпта:\n\n"
    "Ты — точный и внимательный ассистент. Действуй по шагам: (1) определи "
    "цель из запроса; (2) составь краткий план; (3) выдай результат строго в "
    "запрошенном формате и языке. Соблюдай все ограничения, не выдумывай "
    "факты и не обещай доход."
)

#: The demo evaluator MUST answer strict JSON {"score": 0..1, "comment"}:
#: judge_response() parses it; a malformed answer is recorded as an
#: evaluator ERROR (score None), not as a 0.0 quality score — the demo
#: speaks the same strict protocol (stabilization block).
_EVALUATOR_RESPONSE = json.dumps({
    "score": 0.72,
    "comment": (
        "Оценка ответа (ДЕМО): структура соблюдена, цель отражена, формат и "
        "язык соответствуют требованиям. Замечание: усилить конкретику "
        "призыва к действию и убрать общие формулировки."
    ),
}, ensure_ascii=False)


class DemoTaskProvider(MockProvider):
    """Demo «task» model: composes a meaningful Russian result that reflects
    the executed prompt, so DEEP seed-vs-optimized comparison differs between
    candidates instead of returning one constant string."""

    def _respond(self, messages: Sequence[dict]) -> str:
        self.calls.append(list(messages))
        self._maybe_fail()
        self._record_usage(
            model=self.model,
            prompt_tokens=self._prompt_tokens,
            completion_tokens=self._completion_tokens,
            latency=0.001,
            success=True,
        )
        return self._compose(messages)

    @staticmethod
    def _last_user_text(messages: Sequence[dict]) -> str:
        for message in reversed(list(messages)):
            if isinstance(message, dict) and message.get("role") == "user":
                content = message.get("content")
                if isinstance(content, str):
                    return content
                return str(content)
        return ""

    def _compose(self, messages: Sequence[dict]) -> str:
        prompt_text = self._last_user_text(messages).strip()
        first_line = prompt_text.splitlines()[0][:160] if prompt_text else "запрос"
        return (
            "[ДЕМО-ОТВЕТ] Выполнена задача по предоставленному промпту.\n\n"
            f"Фрагмент промпта: {first_line}\n\n"
            "Результат:\n"
            "1. Основная часть подготовлена по цели, указанной в промпте.\n"
            "2. Формат и язык соответствуют требованиям промпта.\n"
            "3. Ограничения учтены: без обещаний дохода и выдуманных фактов.\n\n"
            "Примечание: это подменённая демо-модель, а не реальный ответ "
            "облачной модели."
        )


def build_demo_providers(
    *, budget: BudgetConfig, tracker: CostTracker
) -> dict[str, MockProvider]:
    """Role-configured demo providers sharing one per-run CostTracker."""
    task = DemoTaskProvider(
        config=_DEMO_PROVIDER_CONFIG,
        model=DEMO_MODEL_ID,
        role=ModelRole.TASK,
        budget=budget,
        tracker=tracker,
        connection_id=DEMO_ROLE_CONNECTIONS["task"],
    )
    reflection = MockProvider(
        config=_DEMO_PROVIDER_CONFIG,
        model=DEMO_MODEL_ID,
        role=ModelRole.REFLECTION,
        budget=budget,
        tracker=tracker,
        response_text=_REFLECTION_RESPONSE,
        connection_id=DEMO_ROLE_CONNECTIONS["reflection"],
    )
    evaluator = MockProvider(
        config=_DEMO_PROVIDER_CONFIG,
        model=DEMO_MODEL_ID,
        role=ModelRole.EVALUATOR,
        budget=budget,
        tracker=tracker,
        response_text=_EVALUATOR_RESPONSE,
        connection_id=DEMO_ROLE_CONNECTIONS["evaluator"],
    )
    return {"task": task, "reflection": reflection, "evaluator": evaluator}
