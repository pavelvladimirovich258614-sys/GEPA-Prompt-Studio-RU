"""Contract A tests: PromptGenerator (gepa_studio.prompt_gen).

Autonomous: deterministic templates, MockProvider for the provider method,
no network (blocked by conftest). Checks:

- template generation for the 5 supported artifact kinds + multi-artifact;
- prompt_chain renders 2-4 deterministic steps;
- unsupported artifact kinds -> an honest placeholder part;
- not-ready tasks are refused by default (PromptNotReadyError), the explicit
  allow_not_ready=True bypass marks ready=False with Russian warnings;
- assumption-based values are marked "(предположение анализатора)";
- provider generation: exactly ONE chat call, strict JSON validation,
  GenerationError on any failure (bad JSON, wrong shape, provider error);
- demo method renders templates but labels generation_method="demo";
- determinism: identical input -> identical output.
"""

from __future__ import annotations

import json

import pytest

from gepa_studio.prompt_gen import (
    ASSUMPTION_MARKER,
    GeneratedPart,
    GeneratedPrompt,
    GenerationError,
    PromptGenerator,
    PromptNotReadyError,
    readiness_problems,
)
from gepa_studio.providers.mock import MockProvider
from gepa_studio.task.classify import TaskClassification
from gepa_studio.task.spec import TaskField, TaskSpec


GOAL = "Напиши пост про пользу сна для корпоративного блога"
AUDIENCE = "офисные сотрудники 25-40 лет"
SOURCE = ("Исследование сна 2024 года", "Опрос 500 сотрудников")
CONSTRAINTS = ("Без обещаний дохода", "Объём до 200 слов")
FORMAT = "Текст поста с абзацами и подзаголовками"
LANGUAGE = "Русский"


def make_spec(**overrides) -> TaskSpec:
    """A fully user-confirmed spec (facts only)."""
    spec = TaskSpec(raw_request="Нужен промпт для маркетингового поста про сон")
    values = {
        TaskField.GOAL: GOAL,
        TaskField.AUDIENCE: AUDIENCE,
        TaskField.SOURCE_DATA: SOURCE,
        TaskField.CONSTRAINTS: CONSTRAINTS,
        TaskField.OUTPUT_FORMAT: FORMAT,
        TaskField.OUTPUT_LANGUAGE: LANGUAGE,
        # Media categories (photo_generation etc.) require a target model.
        TaskField.TARGET_MODEL: "модель изображений",
    }
    values.update(overrides)
    for field, value in values.items():
        if value is not None:
            spec.set_user_fact(field, value, origin="request", evidence=f"факт: {field.value}")
    return spec


def make_classification(artifacts=("text_prompt",), primary="marketing") -> TaskClassification:
    return TaskClassification(
        primary=primary,
        scores=(),
        selected=(primary,),
        artifacts=tuple(artifacts),
        is_ambiguous=False,
        ambiguity_between=(),
        confidence="high",
        analyzer_kind="rule",
    )


def assert_common(prompt: GeneratedPrompt, *, ready: bool = True):
    assert prompt.ready is ready
    assert prompt.goal == GOAL
    assert prompt.constraints == CONSTRAINTS
    assert prompt.output_format == FORMAT
    assert prompt.output_language == LANGUAGE
    assert "goal" in prompt.used_facts
    assert "constraints" in prompt.used_facts
    assert prompt.used_assumptions == ()
    assert prompt.warnings == ()


# ---------------------------------------------------------------------------
# Template generation: the 5 supported artifact kinds
# ---------------------------------------------------------------------------


class TestTemplateGeneration:
    @pytest.mark.parametrize(
        ("kind", "primary", "fragments"),
        [
            ("text_prompt", "marketing", ["# Задача", GOAL, AUDIENCE, "# Ограничения", FORMAT, LANGUAGE]),
            ("system_prompt", "agent_system_prompt", ["# Роль", GOAL, "# Правила", "# Формат ответа"]),
            ("skill_md", "skill_md", ["# Skill:", "## Когда использовать", "## Инструкции", "name: studio-generated-skill"]),
            ("prompt_chain", "prompt_chain", ["## Шаг 1.", "## Шаг 2.", "## Шаг 3."]),
            ("code", "programming", ["# Задача", GOAL, "# Требования к коду", "# Формат результата"]),
        ],
    )
    def test_template_per_artifact_kind(self, kind, primary, fragments):
        prompt = PromptGenerator().generate(make_spec(), make_classification((kind,), primary))
        assert prompt.generation_method == "template"
        assert len(prompt.parts) == 1
        part = prompt.parts[0]
        assert isinstance(part, GeneratedPart)
        assert part.artifact_kind == kind
        assert part.title  # non-empty Russian title
        for fragment in fragments:
            assert fragment in part.text, f"missing {fragment!r} in {kind} template"
        assert_common(prompt)
        assert prompt.prompt_text == part.text

    def test_text_prompt_embeds_source_data(self):
        prompt = PromptGenerator().generate(make_spec(), make_classification(("text_prompt",), "marketing"))
        for item in SOURCE:
            assert f"- {item}" in prompt.prompt_text

    def test_deterministic_same_input_same_output(self):
        spec, classification = make_spec(), make_classification(("skill_md",), "skill_md")
        first = PromptGenerator().generate(spec, classification)
        second = PromptGenerator().generate(make_spec(), make_classification(("skill_md",), "skill_md"))
        assert first.prompt_text == second.prompt_text
        assert first.parts == second.parts

    def test_prompt_text_for_multi_artifact_joins_with_titles(self):
        classification = make_classification(("system_prompt", "code"), "agent_system_prompt")
        prompt = PromptGenerator().generate(make_spec(), classification)
        assert len(prompt.parts) == 2
        assert [p.artifact_kind for p in prompt.parts] == ["system_prompt", "code"]
        for part in prompt.parts:
            assert f"# {part.title}" in prompt.prompt_text
            assert part.text in prompt.prompt_text


class TestPromptChain:
    def test_chain_has_three_steps_without_format_and_language(self):
        spec = make_spec(output_format=None, output_language=None)
        prompt = PromptGenerator().generate(spec, make_classification(("prompt_chain",), "prompt_chain"))
        assert "## Шаг 1. Подготовка данных" in prompt.prompt_text
        assert "## Шаг 2. Основное выполнение" in prompt.prompt_text
        assert "## Шаг 3. Проверка результата" in prompt.prompt_text
        assert "## Шаг 4." not in prompt.prompt_text

    def test_chain_has_four_steps_with_format(self):
        prompt = PromptGenerator().generate(make_spec(), make_classification(("prompt_chain",), "prompt_chain"))
        assert "## Шаг 4." in prompt.prompt_text
        # 2-4 steps only
        assert prompt.prompt_text.count("## Шаг") == 4

    def test_chain_steps_embed_goal_and_constraints(self):
        prompt = PromptGenerator().generate(make_spec(), make_classification(("prompt_chain",), "prompt_chain"))
        assert GOAL in prompt.prompt_text
        assert "Без обещаний дохода" in prompt.prompt_text


class TestUnknownArtifacts:
    def test_unsupported_artifact_gets_honest_placeholder(self):
        prompt = PromptGenerator().generate(make_spec(), make_classification(("image_prompt",), "photo_generation"))
        assert len(prompt.parts) == 1
        part = prompt.parts[0]
        assert part.artifact_kind == "image_prompt"
        assert "не поддерживает" in part.text
        assert "(не поддерживается)" in part.title
        assert any("не поддерживается" in w for w in prompt.warnings)

    def test_mixed_supported_and_unsupported_nothing_lost(self):
        classification = make_classification(("text_prompt", "video_prompt"), "video_generation")
        prompt = PromptGenerator().generate(make_spec(), classification)
        kinds = [p.artifact_kind for p in prompt.parts]
        assert kinds == ["text_prompt", "video_prompt"]
        # the real artifact keeps its full content
        assert GOAL in prompt.parts[0].text
        # the unsupported one is an honest explanation, not a fake prompt
        assert "не поддерживает" in prompt.parts[1].text


# ---------------------------------------------------------------------------
# Readiness
# ---------------------------------------------------------------------------


class TestReadiness:
    def test_missing_goal_refused_by_default(self):
        spec = make_spec(goal=None)
        with pytest.raises(PromptNotReadyError) as exc_info:
            PromptGenerator().generate(spec, make_classification())
        assert "не готова" in str(exc_info.value)
        assert "goal" in str(exc_info.value)

    def test_assumption_only_goal_refused_by_default(self):
        spec = TaskSpec(raw_request="сделай красиво")
        spec.add_assumption(TaskField.GOAL, "сделать красиво", inferred_by="rule", reason="догадка")
        with pytest.raises(PromptNotReadyError) as exc_info:
            PromptGenerator().generate(spec, make_classification())
        assert "предположение" in str(exc_info.value)

    def test_declined_goal_refused_by_default(self):
        spec = make_spec(goal=None)
        spec.declare_declined(TaskField.GOAL)
        with pytest.raises(PromptNotReadyError):
            PromptGenerator().generate(spec, make_classification())

    def test_ambiguous_category_refused(self):
        classification = TaskClassification(
            primary="marketing", scores=(), selected=("marketing", "seo"),
            artifacts=("text_prompt",), is_ambiguous=True,
            ambiguity_between=("marketing", "seo"), confidence="low",
            analyzer_kind="rule",
        )
        with pytest.raises(PromptNotReadyError) as exc_info:
            PromptGenerator().generate(make_spec(), classification)
        assert "неоднозначна" in str(exc_info.value)

    def test_unknown_category_refused(self):
        with pytest.raises(PromptNotReadyError):
            PromptGenerator().generate(make_spec(), make_classification(("unknown",), "unknown"))

    def test_none_classification_refused(self):
        with pytest.raises(PromptNotReadyError):
            PromptGenerator().generate(make_spec(), None)

    def test_allow_not_ready_produces_marked_result(self):
        spec = make_spec(goal=None)
        prompt = PromptGenerator().generate(spec, make_classification(), allow_not_ready=True)
        assert prompt.ready is False
        assert prompt.warnings  # Russian warnings present
        assert any("goal" in w for w in prompt.warnings)
        assert prompt.prompt_text.strip()
        assert "<не указано>" in prompt.prompt_text  # honest placeholder, not invented data

    def test_readiness_problems_helper(self):
        spec = make_spec(goal=None)
        problems = readiness_problems(spec, make_classification())
        assert problems and all(isinstance(p, str) for p in problems)


# ---------------------------------------------------------------------------
# Assumption marking
# ---------------------------------------------------------------------------


class TestAssumptions:
    def test_assumption_marked_in_text_and_report(self):
        # text_prompt category does not require audience, so an assumption
        # on it does not block readiness.
        spec = make_spec(audience=None)  # no user fact on audience
        spec.add_assumption(TaskField.AUDIENCE, "молодые родители", inferred_by="rule", reason="по тексту запроса")
        prompt = PromptGenerator().generate(spec, make_classification(("text_prompt",), "text_prompt"))
        # the assumption value is embedded with the explicit marker
        assert "молодые родители (предположение анализатора)" in prompt.prompt_text
        assert prompt.used_assumptions == (("audience", "молодые родители"),)
        assert "audience" not in prompt.used_facts
        assert any("предположения анализатора" in w and "audience" in w for w in prompt.warnings)

    def test_assumption_marker_constant_is_ru(self):
        assert ASSUMPTION_MARKER == "(предположение анализатора)"

    def test_user_fact_supersedes_assumption(self):
        spec = make_spec()
        spec.add_assumption(TaskField.GOAL, "другая цель", inferred_by="rule", reason="догадка")
        prompt = PromptGenerator().generate(spec, make_classification())
        assert GOAL in prompt.prompt_text
        assert "другая цель" not in prompt.prompt_text
        assert prompt.used_assumptions == ()


# ---------------------------------------------------------------------------
# Provider (model) generation
# ---------------------------------------------------------------------------


PROVIDER_ANSWER = json.dumps(
    {
        "prompt_text": "Сгенерированный моделью промпт: " + GOAL,
        "parts": [{"artifact_kind": "text_prompt", "title": "Промпт", "text": "Сгенерированный моделью промпт: " + GOAL}],
        "warnings": ["Проверьте формат перед использованием"],
    },
    ensure_ascii=False,
)


class TestProviderGeneration:
    def test_provider_generation_exactly_one_call(self):
        provider = MockProvider(response_text=PROVIDER_ANSWER)
        generator = PromptGenerator(provider=provider, method="provider", quality="fast")
        prompt = generator.generate(make_spec(), make_classification())
        assert len(provider.calls) == 1  # exactly one chat call (fast)
        assert prompt.generation_method == "provider:mock"
        assert prompt.ready is True
        assert prompt.prompt_text == "Сгенерированный моделью промпт: " + GOAL
        assert len(prompt.parts) == 1
        assert prompt.warnings == ("Проверьте формат перед использованием",)
        # the request carries the task data
        request_text = provider.calls[0][0]["content"]
        assert GOAL in request_text
        assert "СТРОГО JSON" in request_text

    def test_provider_method_with_explicit_label(self):
        provider = MockProvider(response_text=PROVIDER_ANSWER)
        generator = PromptGenerator(provider=provider, method="provider:custom-label")
        prompt = generator.generate(make_spec(), make_classification())
        assert prompt.generation_method == "provider:custom-label"

    def test_provider_answer_in_code_fence_is_parsed(self):
        fenced = "```json\n" + PROVIDER_ANSWER + "\n```"
        provider = MockProvider(response_text=fenced)
        prompt = PromptGenerator(provider=provider, method="provider").generate(
            make_spec(), make_classification()
        )
        assert prompt.prompt_text.startswith("Сгенерированный моделью промпт")

    def test_provider_parts_without_prompt_text_used(self):
        payload = json.dumps({
            "prompt_text": "общий текст",
            "parts": [
                {"artifact_kind": "text_prompt", "title": "Часть 1", "text": "Часть 1 текст"},
                {"artifact_kind": "system_prompt", "title": "Часть 2", "text": "Часть 2 текст"},
            ],
        }, ensure_ascii=False)
        provider = MockProvider(response_text=payload)
        prompt = PromptGenerator(provider=provider, method="provider").generate(
            make_spec(), make_classification(("text_prompt", "system_prompt"), "agent_system_prompt")
        )
        assert len(prompt.parts) == 2
        assert "Часть 1 текст" in prompt.prompt_text
        assert "Часть 2 текст" in prompt.prompt_text

    @pytest.mark.parametrize(
        "bad_answer",
        [
            "это вообще не JSON",
            "[1, 2, 3]",                                  # JSON, но не объект
            '{"parts": []}',                              # нет prompt_text
            '{"prompt_text": ""}',                        # пустой prompt_text
            '{"prompt_text": "текст", "parts": [{"artifact_kind": "x"}]}',  # кривая часть
            '{"prompt_text": 42}',                        # не строка
        ],
    )
    def test_invalid_provider_answer_raises_generation_error(self, bad_answer):
        provider = MockProvider(response_text=bad_answer)
        with pytest.raises(GenerationError):
            PromptGenerator(provider=provider, method="provider").generate(
                make_spec(), make_classification()
            )
        assert len(provider.calls) == 1  # the single call was made and validated

    def test_provider_failure_raises_generation_error(self):
        provider = MockProvider(response_text="ok", fail_with="auth")
        with pytest.raises(GenerationError) as exc_info:
            PromptGenerator(provider=provider, method="provider").generate(
                make_spec(), make_classification()
            )
        assert "не удалась" in str(exc_info.value)

    def test_provider_method_without_provider_raises(self):
        with pytest.raises(GenerationError) as exc_info:
            PromptGenerator(provider=None, method="provider").generate(
                make_spec(), make_classification()
            )
        assert "провайдер" in str(exc_info.value)


# ---------------------------------------------------------------------------
# Demo method
# ---------------------------------------------------------------------------


class TestDemoMethod:
    def test_demo_renders_templates_but_labels_demo(self):
        spec, classification = make_spec(), make_classification(("text_prompt",), "marketing")
        demo_prompt = PromptGenerator(method="demo").generate(spec, classification)
        template_prompt = PromptGenerator().generate(spec, classification)
        assert demo_prompt.generation_method == "demo"
        assert template_prompt.generation_method == "template"
        assert demo_prompt.prompt_text == template_prompt.prompt_text
        assert demo_prompt.ready is True


class TestNamingHonesty:
    def test_generated_prompt_is_not_called_optimization(self):
        """The generator output is a SEED prompt, never 'GEPA-optimized'."""
        prompt = PromptGenerator().generate(make_spec(), make_classification())
        for text in (prompt.prompt_text, " ".join(prompt.warnings)):
            assert "оптимиз" not in text.lower()
            assert "gepa" not in text.lower()
