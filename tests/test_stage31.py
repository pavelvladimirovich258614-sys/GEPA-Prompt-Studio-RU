"""ЭТАП 3.1 — подготовка и уточнение задачи (автономные тесты).

Покрываются требования владельца:
- типизированное описание задачи; факты пользователя и предположения
  хранятся РАЗДЕЛЬНО;
- Intent Analyzer не придумывает отсутствующие данные;
- Task Classifier: каталог проекта, неизвестная и неоднозначная
  классификация, несколько артефактов одного запроса;
- Clarification Engine: обязательные/необязательные вопросы, применение
  ответов, пропуски и «не знаю», без повторов;
- единый сервис с явными состояниями «нужны уточнения» / «готова к
  следующему шагу»; некорректный ответ модельного анализатора.

Все тесты автономны: подменённый анализатор/провайдер, сети нет
(conftest блокирует внешние соединения).

Проверяемые примеры: маркетинговый текст, Python-задача, инструкция
агента, SKILL.md, «сделай красиво».
"""

from __future__ import annotations

import json

import pytest

from gepa_studio.errors import ProviderError
from gepa_studio.task import (
    ARTIFACT_KINDS,
    CATEGORY_CATALOG,
    CATEGORY_FIELD,
    AnalysisError,
    Assumption,
    ClarificationEngine,
    ClarificationQuestion,
    IntentAnalysis,
    ProviderTaskAnalyzer,
    RuleIntentAnalyzer,
    RuleTaskClassifier,
    TaskField,
    TaskPreparationService,
    TaskPreparationStatus,
    TaskSpec,
    TaskSpecError,
    is_decline,
    resolve_ambiguity,
)
from gepa_studio.task.classify import UNKNOWN_CATEGORY, CategoryDef


# ---------------------------------------------------------------------------
# Примеры запросов (сценарии владельца)
# ---------------------------------------------------------------------------

MARKETING_FULL = (
    "Напиши продающий пост для Telegram-канала о новых курсах. "
    "Цель: записать людей на вебинар. Аудитория: владельцы малого бизнеса. "
    "Формат: пост до 800 символов. Язык: русский. "
    "Критерии: есть призыв к действию, простые предложения. "
    "Ограничения: без обещаний дохода."
)

PYTHON_TASK = "Напиши скрипт на Python, который считает статистику по CSV-файлу"

AGENT_TASK = "Создай системный промпт для агента поддержки клиентов интернет-магазина"

SKILL_TASK = "Сделай SKILL.md навык для проверки договоров на риски"

VAGUE_TASK = "Сделай красиво"


# ---------------------------------------------------------------------------
# TaskSpec: факты и предположения раздельно
# ---------------------------------------------------------------------------


class TestTaskSpec:
    def test_fact_and_assumption_stored_separately(self):
        spec = TaskSpec(raw_request="тест")
        spec.set_user_fact(TaskField.GOAL, "написать пост", origin="request",
                           evidence="напиши пост")
        spec.add_assumption(TaskField.AUDIENCE, "клиенты", inferred_by="rule",
                            reason="предположение")
        # Эффективное значение: факт пользователя сильнее предположения.
        assert spec.value(TaskField.GOAL) == "написать пост"
        assert spec.is_user_confirmed(TaskField.GOAL) is True
        # Хранилища раздельны: в фактах только цель, в предположениях — аудитория.
        assert list(spec.user_facts) == [TaskField.GOAL]
        assert list(spec.assumptions) == [TaskField.AUDIENCE]
        assert spec.is_user_confirmed(TaskField.AUDIENCE) is False

    def test_user_fact_replaces_assumption(self):
        spec = TaskSpec(raw_request="тест")
        spec.add_assumption(TaskField.OUTPUT_LANGUAGE, "русский",
                            inferred_by="rule", reason="язык запроса")
        assert spec.value(TaskField.OUTPUT_LANGUAGE) == "русский"
        spec.set_user_fact(TaskField.OUTPUT_LANGUAGE, "английский",
                           origin="answer", evidence="ответ: на английском")
        # Предположение УДАЛЕНО (не скрыто под фактом) — хранение раздельное.
        assert TaskField.OUTPUT_LANGUAGE not in spec.assumptions
        assert spec.value(TaskField.OUTPUT_LANGUAGE) == "английский"
        assert spec.is_user_confirmed(TaskField.OUTPUT_LANGUAGE) is True

    def test_assumption_never_overwrites_user_fact(self):
        spec = TaskSpec(raw_request="тест")
        spec.set_user_fact(TaskField.GOAL, "цель из запроса", origin="request")
        result = spec.add_assumption(TaskField.GOAL, "выдуманная цель",
                                     inferred_by="provider:test")
        assert result is None
        assert spec.value(TaskField.GOAL) == "цель из запроса"

    def test_missing_and_declined(self):
        spec = TaskSpec(raw_request="тест")
        spec.set_user_fact(TaskField.GOAL, "есть", origin="request")
        spec.declare_declined(TaskField.AUDIENCE)
        required = (TaskField.GOAL, TaskField.AUDIENCE, TaskField.OUTPUT_FORMAT)
        missing = spec.missing(required)
        # Отклонённое поле не числится отсутствующим, но и не заполнено.
        assert missing == (TaskField.OUTPUT_FORMAT,)
        assert spec.is_declined(TaskField.AUDIENCE)
        assert spec.has_value(TaskField.AUDIENCE) is False

    def test_invalid_values_rejected(self):
        spec = TaskSpec(raw_request="тест")
        with pytest.raises(TaskSpecError):
            spec.set_user_fact(TaskField.GOAL, "   ", origin="request")
        with pytest.raises(TaskSpecError):
            spec.set_user_fact(TaskField.GOAL, 123, origin="request")
        with pytest.raises(TaskSpecError):
            spec.set_user_fact(TaskField.GOAL, "x", origin="hack")
        with pytest.raises(TaskSpecError):
            spec.set_user_fact(TaskField.CONSTRAINTS, [], origin="request")
        with pytest.raises(TaskSpecError):
            TaskSpec(raw_request="   ")

    def test_multi_value_field(self):
        spec = TaskSpec(raw_request="тест")
        spec.set_user_fact(TaskField.CONSTRAINTS, ("без эмодзи", "до 500 символов"),
                           origin="request")
        value = spec.value(TaskField.CONSTRAINTS)
        assert value == ("без эмодзи", "до 500 символов")
        with pytest.raises(TaskSpecError):
            spec.set_user_fact(TaskField.GOAL, ("не список",), origin="request")


# ---------------------------------------------------------------------------
# Intent Analyzer: без придумывания данных
# ---------------------------------------------------------------------------


class TestRuleIntentAnalyzer:
    def setup_method(self):
        self.analyzer = RuleIntentAnalyzer()

    def test_full_request_extraction_with_evidence(self):
        analysis = self.analyzer.analyze(MARKETING_FULL)
        assert analysis.goal is not None
        assert analysis.goal.value == "записать людей на вебинар"
        assert analysis.goal.from_user_text is True
        # Доказательство — дословный фрагмент запроса.
        assert analysis.goal.evidence in MARKETING_FULL
        assert analysis.audience.value == "владельцы малого бизнеса"
        assert analysis.output_language.value == "русский"
        assert analysis.evaluation_criteria[0].value == "есть призыв к действию"
        # Каждое извлечённое значение цитирует запрос.
        for extracted in analysis.constraints:
            assert extracted.evidence in MARKETING_FULL

    def test_constraints_extracted_and_preserved(self):
        analysis = self.analyzer.analyze(MARKETING_FULL)
        values = [e.value for e in analysis.constraints]
        assert "до 800 символов" in values
        assert "без обещаний дохода" in values

    def test_no_invention_on_vague_request(self):
        analysis = self.analyzer.analyze(VAGUE_TASK)
        # Цель — дословно то, что сказал пользователь (императив).
        assert analysis.goal.value == "Сделай красиво"
        assert analysis.goal.evidence == "Сделай красиво"
        # Остальное НЕ придумано: None/пусто.
        assert analysis.audience is None
        assert analysis.output_format is None
        assert analysis.target_model is None
        assert analysis.constraints == ()
        assert analysis.evaluation_criteria == ()
        assert analysis.source_data == ()

    def test_language_proposed_only_as_labeled_assumption(self):
        analysis = self.analyzer.analyze(VAGUE_TASK)
        assert len(analysis.assumptions) == 1
        assumption = analysis.assumptions[0]
        assert assumption.field is TaskField.OUTPUT_LANGUAGE
        assert assumption.inferred_by == "rule"
        assert assumption.reason  # помечено, почему предположено
        # При этом поле output_language НЕ заполнено как факт.
        assert analysis.output_language is None

    def test_no_language_assumption_when_stated(self):
        analysis = self.analyzer.analyze(MARKETING_FULL)
        assert analysis.assumptions == ()

    def test_python_task_code_block_as_source_data(self):
        request = (
            "Напиши тесты для функции:\n"
            "```python\n"
            "def add(a, b):\n"
            "    return a + b\n"
            "```\n"
        )
        analysis = self.analyzer.analyze(request)
        assert len(analysis.source_data) == 1
        assert "def add(a, b):" in analysis.source_data[0].value

    def test_empty_request_raises(self):
        with pytest.raises(AnalysisError):
            self.analyzer.analyze("   ")

    def test_analyzer_kind_is_rule(self):
        assert RuleIntentAnalyzer.kind == "rule"


# ---------------------------------------------------------------------------
# Модельный анализатор: подменённый провайдер, один вызов, строгий JSON
# ---------------------------------------------------------------------------


class FakeModelProvider:
    """Provider-like double: возвращает заготовленный ответ, считает вызовы."""

    def __init__(self, answer: str, error: Exception | None = None):
        self.answer = answer
        self.error = error
        self.chat_calls = 0

    def chat(self, messages, **kwargs):
        self.chat_calls += 1
        if self.error is not None:
            raise self.error
        return self.answer


GOOD_JSON = json.dumps({
    "goal": "составить еженедельную рассылку",
    "audience": "подписчики блога",
    "output_format": "email-рассылка",
    "output_language": "русский",
    "target_model": None,
    "source_data": ["анонсы трёх статей"],
    "constraints": ["без спама"],
    "evaluation_criteria": [],
}, ensure_ascii=False)


class TestProviderTaskAnalyzer:
    def test_parses_valid_json_one_call(self):
        provider = FakeModelProvider(GOOD_JSON)
        analyzer = ProviderTaskAnalyzer(provider, label="fake-model")
        analysis = analyzer.analyze("составь рассылку")
        assert provider.chat_calls == 1  # ровно один вызов подменённого провайдера
        assert analysis.goal.value == "составить еженедельную рассылку"
        # Значения модели НЕ помечены как слова пользователя.
        assert analysis.goal.from_user_text is False
        assert analysis.constraints[0].value == "без спама"

    def test_model_values_stored_as_assumptions_not_facts(self):
        service = TaskPreparationService(
            analyzer=ProviderTaskAnalyzer(FakeModelProvider(GOOD_JSON), label="fake")
        )
        state = service.submit("составь рассылку")
        # ИЗМЕНЕНО в revision 1 (раскрытие семантики): раньше ожидался
        # READY, когда обязательные поля заполнены ТОЛЬКО предположениями
        # модели — это закрепляло ошибочное поведение. Обязательное поле,
        # не подтверждённое пользователем, теперь блокирует готовность.
        assert state.status == TaskPreparationStatus.NEEDS_CLARIFICATION
        assert state.analysis_kind == "provider:fake"
        # Все модельные значения — в предположениях, ни одного «факта».
        assert state.spec.user_facts == {}
        assert state.spec.assumptions[TaskField.GOAL].inferred_by == "provider:fake"

    def test_user_answer_confirms_model_assumption(self):
        service = TaskPreparationService(
            analyzer=ProviderTaskAnalyzer(FakeModelProvider(GOOD_JSON), label="fake")
        )
        state = service.submit("составь рассылку")
        # Подтверждаем предположение про аудиторию ответом на вопрос.
        state = service.answer(state.task_id, {"q:audience": "читатели блога"})
        assert state.spec.is_user_confirmed(TaskField.AUDIENCE)
        assert TaskField.AUDIENCE not in state.spec.assumptions
        assert state.spec.value(TaskField.AUDIENCE) == "читатели блога"

    def test_invalid_json_raises_analysis_error(self):
        provider = FakeModelProvider("Извините, я не понял запрос.")
        analyzer = ProviderTaskAnalyzer(provider)
        with pytest.raises(AnalysisError):
            analyzer.analyze("запрос")

    def test_wrong_value_types_raise_analysis_error(self):
        bad = json.dumps({"goal": 123}, ensure_ascii=False)
        with pytest.raises(AnalysisError):
            ProviderTaskAnalyzer(FakeModelProvider(bad)).analyze("запрос")
        bad_list = json.dumps({"constraints": "не список"}, ensure_ascii=False)
        with pytest.raises(AnalysisError):
            ProviderTaskAnalyzer(FakeModelProvider(bad_list)).analyze("запрос")

    def test_non_object_json_raises(self):
        with pytest.raises(AnalysisError):
            ProviderTaskAnalyzer(FakeModelProvider("[1, 2, 3]")).analyze("запрос")

    def test_provider_error_surfaces_as_analysis_error(self):
        provider = FakeModelProvider("", error=ProviderError("модель недоступна"))
        with pytest.raises(AnalysisError):
            ProviderTaskAnalyzer(provider).analyze("запрос")

    def test_json_in_code_fence_accepted(self):
        fenced = "```json\n" + GOOD_JSON + "\n```"
        analysis = ProviderTaskAnalyzer(FakeModelProvider(fenced)).analyze("x")
        assert analysis.goal.value == "составить еженедельную рассылку"


# ---------------------------------------------------------------------------
# Task Classifier: каталог, неоднозначность, несколько артефактов, unknown
# ---------------------------------------------------------------------------


class TestTaskClassifier:
    def setup_method(self):
        self.classifier = RuleTaskClassifier()

    def test_catalog_matches_project_docs(self):
        """Каталог согласован с существующими документами проекта."""
        content = [c for c in CATEGORY_CATALOG if c.id != UNKNOWN_CATEGORY
                   and c.id != "prompt_optimization"]
        # 22 категории из MULTIMODAL_RESEARCH.md §1.
        assert len(content) == 22
        # Сервисные категории из ARCHITECTURE.md (Task Classifier).
        assert "prompt_optimization" in [c.id for c in CATEGORY_CATALOG]
        assert UNKNOWN_CATEGORY in [c.id for c in CATEGORY_CATALOG]
        # У каждой категории есть ключевые слова (кроме unknown) и артефакты.
        for category in CATEGORY_CATALOG:
            assert category.source, category.id
            assert category.artifact_kinds
            for aid in category.artifact_kinds:
                assert aid in ARTIFACT_KINDS
            for f in category.required_fields:
                assert isinstance(f, TaskField)
        ids = [c.id for c in CATEGORY_CATALOG]
        assert len(ids) == len(set(ids)), "ids must be unique"

    def test_marketing_category(self):
        c = self.classifier.classify(MARKETING_FULL)
        assert c.primary == "marketing"
        assert c.artifacts == ("text_prompt",)
        assert c.analyzer_kind == "rule"

    def test_python_task_category(self):
        c = self.classifier.classify(PYTHON_TASK)
        assert c.primary == "programming"
        assert c.artifacts == ("code",)

    def test_agent_instruction_category(self):
        c = self.classifier.classify(AGENT_TASK)
        assert c.primary == "agent_system_prompt"
        assert c.artifacts == ("system_prompt",)

    def test_skill_md_category(self):
        c = self.classifier.classify(SKILL_TASK)
        assert c.primary == "skill_md"
        assert c.artifacts == ("skill_md",)

    def test_unknown_classification(self):
        c = self.classifier.classify("бла бла бла что-то непонятное")
        assert c.primary == UNKNOWN_CATEGORY
        assert c.confidence == "unknown"
        assert c.artifacts == ("unknown",)

    def test_ambiguous_classification_flagged(self):
        c = self.classifier.classify("Нужно что-то для соцсетей и что-то для сайта")
        assert c.is_ambiguous is True
        assert set(c.ambiguity_between) == {"marketing", "website"}
        assert c.confidence == "low"

    def test_multiple_artifacts_of_one_request(self):
        c = self.classifier.classify(
            "Сделай промпт для генерации изображения обложки и напиши текст "
            "поста для анонса в соцсетях"
        )
        # Неоднозначности нет — обе категории выбраны как multi-label.
        assert c.is_ambiguous is False
        assert "photo_generation" in c.selected
        assert "marketing" in c.selected
        assert set(c.artifacts) == {"image_prompt", "text_prompt"}
        # Обязательные поля обеих категорий объединяются.
        required = {f for f in c.required_fields}
        assert TaskField.TARGET_MODEL in required  # от photo_generation
        assert TaskField.AUDIENCE in required      # от marketing

    def test_prompt_optimization_service_category(self):
        c = self.classifier.classify(
            "Оптимизируй промпт: Ты эксперт по продажам. Напиши письмо."
        )
        assert c.primary == "prompt_optimization"

    def test_classification_is_honest_about_rule_analysis(self):
        c = self.classifier.classify(PYTHON_TASK)
        assert c.analyzer_kind == "rule"
        assert c.confidence in ("low", "medium", "high", "unknown")


# ---------------------------------------------------------------------------
# Clarification Engine: обязательные/необязательные, без повторов, пропуски
# ---------------------------------------------------------------------------


class TestClarificationEngine:
    def setup_method(self):
        self.engine = ClarificationEngine()
        self.classifier = RuleTaskClassifier()

    def test_required_questions_for_incomplete_request(self):
        analyzer = RuleIntentAnalyzer()
        spec = TaskSpec(raw_request=PYTHON_TASK)
        from gepa_studio.task.service import _merge_analysis
        _merge_analysis(spec, analyzer.analyze(PYTHON_TASK), "rule")
        classification = self.classifier.classify(PYTHON_TASK)
        questions = self.engine.build_questions(spec, classification)
        required = [q for q in questions if q.required]
        assert "q:source_data" in [q.question_id for q in required]
        # Цель извлечена из запроса — вопрос про цель не задаётся.
        assert "q:goal" not in [q.question_id for q in questions]

    def test_no_questions_for_full_request_required_fields(self):
        spec = TaskSpec(raw_request=MARKETING_FULL)
        analyzer = RuleIntentAnalyzer()
        from gepa_studio.task.service import _merge_analysis
        _merge_analysis(spec, analyzer.analyze(MARKETING_FULL), "rule")
        classification = self.classifier.classify(MARKETING_FULL)
        questions = self.engine.build_questions(spec, classification)
        assert [q for q in questions if q.required] == []

    def test_answered_and_declined_not_repeated(self):
        spec = TaskSpec(raw_request=PYTHON_TASK)
        classification = self.classifier.classify(PYTHON_TASK)
        first = self.engine.build_questions(spec, classification)
        assert any(q.question_id == "q:source_data" for q in first)
        # Пользователь ответил — вопрос больше не появляется.
        spec.set_user_fact(TaskField.SOURCE_DATA, "CSV-файл", origin="answer")
        second = self.engine.build_questions(spec, classification)
        assert all(q.question_id != "q:source_data" for q in second)
        # Пользователь отклонил — тоже не повторяется.
        spec2 = TaskSpec(raw_request=PYTHON_TASK)
        spec2.declare_declined(TaskField.SOURCE_DATA)
        third = self.engine.build_questions(spec2, classification)
        assert all(q.question_id != "q:source_data" for q in third)

    def test_decline_marker_detection(self):
        assert is_decline(None) is True
        assert is_decline("не знаю") is True
        assert is_decline("  Пропустить ") is True
        assert is_decline("нет данных") is True
        assert is_decline("") is True
        assert is_decline("владельцы малого бизнеса") is False
        assert is_decline("нет") is False  # «нет» — валидный ответ, не отказ

    def test_category_question_for_ambiguous(self):
        classification = self.classifier.classify(
            "Нужно что-то для соцсетей и что-то для сайта"
        )
        spec = TaskSpec(raw_request="x")
        questions = self.engine.build_questions(spec, classification)
        category_q = [q for q in questions if q.field == CATEGORY_FIELD]
        assert len(category_q) == 1
        assert category_q[0].required is True
        assert set(category_q[0].options) == {"marketing", "website"}

    def test_category_question_not_repeated_after_answer(self):
        classification = self.classifier.classify(
            "Нужно что-то для соцсетей и что-то для сайта"
        )
        spec = TaskSpec(raw_request="x")
        self.engine.build_questions(spec, classification)
        resolved = resolve_ambiguity(classification, ["marketing"], by="answer")
        questions = self.engine.build_questions(
            spec, resolved, answered_question_ids=frozenset({"q:category"})
        )
        assert all(q.field != CATEGORY_FIELD for q in questions)

    def test_max_questions_cap(self):
        spec = TaskSpec(raw_request=VAGUE_TASK)
        classification = self.classifier.classify(VAGUE_TASK)
        questions = self.engine.build_questions(spec, classification, max_questions=3)
        assert len(questions) == 3
        # Обязательные — первыми.
        assert all(q.required for q in questions[:2])

    def test_assumption_confirmation_hint(self):
        spec = TaskSpec(raw_request=VAGUE_TASK)
        spec.add_assumption(TaskField.OUTPUT_LANGUAGE, "русский",
                            inferred_by="rule", reason="язык запроса")
        classification = self.classifier.classify(VAGUE_TASK)
        questions = self.engine.build_questions(spec, classification)
        lang_q = [q for q in questions if q.question_id == "q:output_language"]
        assert len(lang_q) == 1
        assert lang_q[0].required is False  # предположение не блокирует
        assert "русский" in lang_q[0].hint  # помечено как предположение


# ---------------------------------------------------------------------------
# Единый сервис: состояния, поток, строгие ответы
# ---------------------------------------------------------------------------


class TestTaskPreparationService:
    def setup_method(self):
        self.service = TaskPreparationService()

    # -- примеры владельца --------------------------------------------------

    def test_marketing_full_request_ready(self):
        state = self.service.submit(MARKETING_FULL)
        assert state.status == TaskPreparationStatus.READY
        assert state.needs_clarification is False
        assert state.classification.primary == "marketing"
        assert state.analysis_kind == "rule"
        assert "готова к следующему шагу" in state.status_note.lower()
        # Обязательных открытых вопросов нет.
        assert [q for q in state.questions if q.required] == []

    def test_python_task_flow(self):
        state = self.service.submit(PYTHON_TASK)
        assert state.status == TaskPreparationStatus.NEEDS_CLARIFICATION
        assert "нужны уточнения" in state.status_note.lower()
        assert state.classification.primary == "programming"
        required_ids = [q.question_id for q in state.questions if q.required]
        assert "q:source_data" in required_ids
        state = self.service.answer(state.task_id, {
            "q:source_data": "входные данные: CSV со столбцами дата, сумма",
        })
        assert state.status == TaskPreparationStatus.READY
        assert state.spec.is_user_confirmed(TaskField.SOURCE_DATA)

    def test_agent_instruction_flow(self):
        state = self.service.submit(AGENT_TASK)
        assert state.classification.primary == "agent_system_prompt"
        assert state.status == TaskPreparationStatus.NEEDS_CLARIFICATION
        state = self.service.answer(state.task_id, {
            "q:audience": "клиенты магазина",
        })
        assert state.status == TaskPreparationStatus.READY

    def test_skill_md_flow(self):
        state = self.service.submit(SKILL_TASK)
        assert state.classification.primary == "skill_md"
        assert state.status == TaskPreparationStatus.READY

    def test_vague_request_full_flow(self):
        state = self.service.submit(VAGUE_TASK)
        assert state.status == TaskPreparationStatus.NEEDS_CLARIFICATION
        # Категория не определена — это отражено явно.
        assert state.classification.primary == UNKNOWN_CATEGORY
        required_ids = [q.question_id for q in state.questions if q.required]
        assert "q:category" in required_ids
        # Отвечаем свободным текстом — переклассификация по каталогу.
        state = self.service.answer(state.task_id, {
            "q:category": "промпт для генерации фото для инстаграма",
        })
        assert state.classification.primary == "photo_generation"
        assert state.status == TaskPreparationStatus.NEEDS_CLARIFICATION
        # target_model стал обязательным после уточнения категории.
        required_ids = [q.question_id for q in state.questions if q.required]
        assert "q:target_model" in required_ids
        state = self.service.answer(state.task_id, {
            "q:target_model": "Midjourney",
            "q:output_format": "промпт с параметрами",
        })
        assert state.status == TaskPreparationStatus.READY
        # Цель осталась словом пользователя, язык — помеченное предположение.
        assert state.spec.value(TaskField.GOAL) == "Сделай красиво"
        assert state.spec.is_user_confirmed(TaskField.GOAL)
        assert state.spec.value(TaskField.OUTPUT_LANGUAGE) == "русский"
        assert state.spec.is_user_confirmed(TaskField.OUTPUT_LANGUAGE) is False

    # -- требования проверки -------------------------------------------------

    def test_constraints_survive_answers(self):
        state = self.service.submit(MARKETING_FULL)
        constraints_before = state.spec.value(TaskField.CONSTRAINTS)
        # Отвечаем на необязательный вопрос о целевой модели.
        state = self.service.answer(state.task_id, {"q:target_model": "GPT-5"})
        constraints_after = state.spec.value(TaskField.CONSTRAINTS)
        assert constraints_before == constraints_after
        fact = state.spec.user_facts[TaskField.CONSTRAINTS]
        assert fact.origin == "request"
        # Доказательства ограничений — фрагменты исходного запроса.
        assert "без обещаний дохода" in fact.evidence

    def test_ambiguous_category_resolution_via_answer(self):
        state = self.service.submit("Нужно что-то для соцсетей и что-то для сайта")
        assert state.classification.is_ambiguous
        category_q = [q for q in state.questions if q.field == CATEGORY_FIELD][0]
        assert set(category_q.options) == {"marketing", "website"}
        state = self.service.answer(state.task_id, {"q:category": "marketing"})
        assert state.classification.primary == "marketing"
        assert state.classification.is_ambiguous is False
        assert state.classification.category_resolved_by == "answer"

    def test_multi_artifact_answers_cover_both_categories(self):
        state = self.service.submit(
            "Сделай промпт для генерации изображения обложки и напиши текст "
            "поста для анонса в соцсетях"
        )
        assert set(state.classification.artifacts) == {"image_prompt", "text_prompt"}
        required_ids = {q.question_id for q in state.questions if q.required}
        # Обязательные вопросы ОБЕИХ категорий.
        assert "q:target_model" in required_ids
        assert "q:audience" in required_ids
        state = self.service.answer(state.task_id, {
            "q:target_model": "Midjourney",
            "q:audience": "подписчики",
            "q:output_format": "пост + промпт",
        })
        assert state.status == TaskPreparationStatus.READY
        assert set(state.classification.artifacts) == {"image_prompt", "text_prompt"}

    def test_answers_applied_and_not_repeated(self):
        state = self.service.submit(PYTHON_TASK)
        # Формат уже извлечён из запроса («скрипт на Python») — вопрос
        # про формат не задаётся.
        assert state.spec.value(TaskField.OUTPUT_FORMAT) == "скрипт на Python"
        state = self.service.answer(state.task_id, {
            "q:source_data": "CSV-файл со статистикой",
        })
        # Ответ применён.
        assert state.spec.value(TaskField.SOURCE_DATA) == ("CSV-файл со статистикой",)
        # Отвеченный вопрос не повторяется.
        remaining_ids = [q.question_id for q in state.questions]
        assert "q:source_data" not in remaining_ids
        assert "q:source_data" in state.answered_question_ids
        assert state.status == TaskPreparationStatus.READY

    def test_decline_and_dont_know(self):
        state = self.service.submit(PYTHON_TASK)
        state = self.service.answer(state.task_id, {"q:source_data": "не знаю"})
        # «Не знаю» = явный отказ: поле записано, вопрос не повторяется.
        assert state.declined_fields == ("source_data",)
        assert all(q.question_id != "q:source_data" for q in state.questions)
        assert state.spec.value(TaskField.SOURCE_DATA) is None
        # ИЗМЕНЕНО в revision 1 (раскрытие семантики): раньше ожидался READY
        # после отклонения обязательного поля — это закрепляло ошибочное
        # поведение («отказ = готовность»). Теперь отказ от обязательного
        # поля даёт явный статус incomplete со списком препятствий.
        assert state.status == TaskPreparationStatus.INCOMPLETE
        assert "source_data" in state.status_note

    def test_none_answer_is_decline(self):
        state = self.service.submit(PYTHON_TASK)
        state = self.service.answer(state.task_id, {"q:source_data": None})
        assert state.declined_fields == ("source_data",)

    def test_incorrect_model_analyzer_response(self):
        # Модель возвращает мусор — сервис не падает и ничего не выдумывает.
        service = TaskPreparationService(
            analyzer=ProviderTaskAnalyzer(
                FakeModelProvider("какая-то болтовня вместо JSON"), label="bad"
            )
        )
        state = service.submit("напиши пост")
        assert state.status == TaskPreparationStatus.ANALYSIS_FAILED
        assert state.analysis_error  # русское описание ошибки
        assert state.classification is None
        assert state.questions == ()
        # Запрос сохранён, данные не выдуманы.
        assert state.spec.raw_request == "напиши пост"
        assert state.spec.user_facts == {}
        assert state.spec.assumptions == {}

    def test_provider_error_from_analyzer_becomes_failed_state(self):
        service = TaskPreparationService(
            analyzer=ProviderTaskAnalyzer(
                FakeModelProvider("", error=ProviderError("бюджет исчерпан")),
                label="p",
            )
        )
        state = service.submit("запрос")
        assert state.status == TaskPreparationStatus.ANALYSIS_FAILED
        assert "бюджет исчерпан" in state.analysis_error

    def test_malformed_analyzer_object_becomes_failed_state(self):
        class BadAnalyzer:
            kind = "broken"

            def analyze(self, request):
                return "не IntentAnalysis"  # неверный тип результата

        service = TaskPreparationService(analyzer=BadAnalyzer())
        state = service.submit("запрос")
        assert state.status == TaskPreparationStatus.ANALYSIS_FAILED

    # -- строгость ответов ---------------------------------------------------

    def test_unknown_task_id_rejected(self):
        with pytest.raises(KeyError):
            self.service.answer("нет-такого", {"q:goal": "x"})

    def test_unknown_question_id_rejected(self):
        state = self.service.submit(PYTHON_TASK)
        with pytest.raises(ValueError):
            self.service.answer(state.task_id, {"q:несуществующий": "ответ"})

    def test_double_answer_rejected(self):
        state = self.service.submit(PYTHON_TASK)
        state = self.service.answer(state.task_id, {"q:source_data": "CSV"})
        with pytest.raises(ValueError):
            self.service.answer(state.task_id, {"q:source_data": "ещё раз"})

    def test_invalid_category_option_rejected(self):
        state = self.service.submit("Нужно что-то для соцсетей и что-то для сайта")
        with pytest.raises(ValueError):
            self.service.answer(state.task_id, {"q:category": "quantum_physics"})

    def test_empty_request_rejected(self):
        with pytest.raises(TaskSpecError):
            self.service.submit("   ")

    def test_get_state_by_id(self):
        state = self.service.submit(VAGUE_TASK)
        again = self.service.get(state.task_id)
        assert again.task_id == state.task_id
        assert again.status == state.status

    def test_analysis_failed_state_can_be_inspected_via_get(self):
        service = TaskPreparationService(
            analyzer=ProviderTaskAnalyzer(FakeModelProvider("мусор"), label="bad")
        )
        state = service.submit("запрос")
        again = service.get(state.task_id)
        assert again.status == TaskPreparationStatus.ANALYSIS_FAILED
