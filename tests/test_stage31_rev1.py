"""ЭТАП 3.1, revision 1 — регрессионные тесты по подтверждённым ошибкам.

Три группы:
1. Ответы применялись до завершения валидации пакета (неверный ответ
   блокировал исправление; частичные изменения при ошибке пакета).
2. «ready» не означало готовность: предположения анализатора на обязательных
   полях не требовали подтверждения; пропуск обязательного вопроса
   автоматически означал готовность.
3. Повреждение кода и идентификаторов: общая очистка пробелов уничтожала
   переносы и отступы кода; точка внутри идентификатора принималась за конец
   предложения.

Все проверки — через публичный API (submit / answer / get), автономно,
с подменённым модельным анализатором.
"""

from __future__ import annotations

import json

import pytest

from gepa_studio.task import (
    ProviderTaskAnalyzer,
    TaskField,
    TaskPreparationService,
    TaskPreparationStatus,
)


class FakeModelProvider:
    """Подменённый провайдер: заготовленный ответ, счётчик вызовов."""

    def __init__(self, answer: str):
        self.answer = answer
        self.chat_calls = 0

    def chat(self, messages, **kwargs):
        self.chat_calls += 1
        return self.answer


def _model_service(answer: str) -> TaskPreparationService:
    return TaskPreparationService(
        analyzer=ProviderTaskAnalyzer(FakeModelProvider(answer), label="fake")
    )


MARKETING_MODEL_JSON = json.dumps({
    "goal": "записать людей на вебинар",
    "audience": "владельцы малого бизнеса",
    "output_format": "пост для Telegram",
    "output_language": "русский",
    "source_data": [],
    "constraints": [],
    "evaluation_criteria": [],
}, ensure_ascii=False)

PYTHON_TASK = "Напиши скрипт на Python, который считает статистику по CSV-файлу"

PYTHON_CODE_BLOCK = (
    "Напиши тесты для функции:\n"
    "```python\n"
    "def greet(name):\n"
    "    if name:\n"
    "        return \"hi \" + name\n"
    "```\n"
)


# ---------------------------------------------------------------------------
# Группа 1: валидация пакета ответов до применения
# ---------------------------------------------------------------------------


class TestAnswerValidationBeforeApply:
    def setup_method(self):
        self.service = TaskPreparationService()
        self.state = self.service.submit(PYTHON_TASK)

    def test_invalid_answer_does_not_block_correction(self):
        """Воспроизведение А: неверный ответ не помечает вопрос отвеченным."""
        with pytest.raises(ValueError):
            self.service.answer(self.state.task_id, {"q:source_data": 123})
        # Вопрос остался открытым — корректный ответ принимается.
        state = self.service.answer(self.state.task_id, {
            "q:source_data": "входные данные: CSV со столбцами дата, сумма",
        })
        assert state.spec.value(TaskField.SOURCE_DATA) == (
            "входные данные: CSV со столбцами дата, сумма",
        )
        assert state.status == TaskPreparationStatus.READY

    def test_batch_error_leaves_session_unchanged(self):
        """Воспроизведение Б: ошибка пакета не сохраняет частичные изменения."""
        with pytest.raises(ValueError):
            self.service.answer(self.state.task_id, {
                "q:source_data": "корректный ответ",
                "q:unknown": "что-то ещё",
            })
        state = self.service.get(self.state.task_id)
        # Корректный ответ из пакета НЕ применён.
        assert state.spec.value(TaskField.SOURCE_DATA) is None
        assert state.status == TaskPreparationStatus.NEEDS_CLARIFICATION
        # Вопрос всё ещё открыт, и на него можно ответить.
        state = self.service.answer(self.state.task_id, {
            "q:source_data": "корректный ответ",
        })
        assert state.spec.value(TaskField.SOURCE_DATA) == ("корректный ответ",)

    def test_invalid_category_choice_rejected_and_retryable(self):
        state = self.service.submit("Нужно что-то для соцсетей и что-то для сайта")
        assert state.classification.is_ambiguous
        with pytest.raises(ValueError):
            self.service.answer(state.task_id, {"q:category": "quantum_physics"})
        # Классификация и открытый вопрос не изменились.
        state = self.service.get(state.task_id)
        assert state.classification.is_ambiguous
        assert any(q.field == "__category__" for q in state.questions)
        # После ошибки корректный выбор принимается.
        state = self.service.answer(state.task_id, {"q:category": "marketing"})
        assert state.classification.primary == "marketing"

    def test_double_correct_answer_still_rejected(self):
        """Явный контракт: корректно принятый ответ не принимается второй раз."""
        state = self.service.answer(self.state.task_id, {
            "q:source_data": "CSV-файл",
        })
        with pytest.raises(ValueError):
            self.service.answer(state.task_id, {"q:source_data": "другой CSV"})
        # Первое значение не перезаписано.
        assert state.spec.value(TaskField.SOURCE_DATA) == ("CSV-файл",)

    def test_empty_string_answer_is_decline_not_error(self):
        state = self.service.answer(self.state.task_id, {"q:source_data": "   "})
        assert state.declined_fields == ("source_data",)


# ---------------------------------------------------------------------------
# Группа 2: семантика готовности
# ---------------------------------------------------------------------------


class TestReadinessSemantics:
    def test_required_model_assumptions_block_ready(self):
        """Сценарий А: предположения на обязательных полях требуют подтверждения."""
        service = _model_service(MARKETING_MODEL_JSON)
        state = service.submit("нужен пост для телеграм-канала о курсах")
        # Ничего от пользователя нет — только предположения анализатора.
        assert state.spec.user_facts == {}
        assert len(state.spec.assumptions) == 4
        # Статус НЕ «ready»: обязательные поля заполнены только предположениями.
        assert state.status == TaskPreparationStatus.NEEDS_CLARIFICATION
        confirm_ids = [q.question_id for q in state.questions if q.required]
        assert "q:goal" in confirm_ids
        assert "q:audience" in confirm_ids
        assert "q:output_format" in confirm_ids
        # Подтверждение переводит предположение в факт пользователя.
        state = service.answer(state.task_id, {
            "q:goal": "записать людей на вебинар",
            "q:audience": "владельцы малого бизнеса",
            "q:output_format": "пост для Telegram",
        })
        assert state.status == TaskPreparationStatus.READY
        assert state.spec.is_user_confirmed(TaskField.GOAL)
        assert state.spec.assumptions.get(TaskField.GOAL) is None

    def test_declined_required_field_is_incomplete_not_ready(self):
        """Сценарий Б: пропуск обязательного вопроса ≠ готовность."""
        service = TaskPreparationService()
        state = service.submit("Что-то непонятное")
        required_ids = [q.question_id for q in state.questions if q.required]
        assert set(required_ids) == {"q:category", "q:goal", "q:output_format"}
        state = service.answer(state.task_id, {
            "q:category": None,
            "q:goal": "не знаю",
            "q:output_format": "пропустить",
        })
        # НЕ «ready»: обязательные сведения не получены.
        assert state.status == TaskPreparationStatus.INCOMPLETE
        assert state.spec.value(TaskField.GOAL) is None
        # Список препятствий явный; вопрос не повторяется.
        assert all(q.question_id not in required_ids for q in state.questions)
        blocker_fields = {b.field for b in state.blockers}
        assert {"category", "goal", "output_format"} <= blocker_fields

    def test_declined_optional_field_does_not_block(self):
        service = TaskPreparationService()
        state = service.submit(PYTHON_TASK)
        state = service.answer(state.task_id, {
            "q:source_data": "входные данные: CSV со столбцами дата, сумма",
            "q:target_model": "не важно",
        })
        # Отказ от НЕОБЯЗАТЕЛЬНОГО поля не мешает готовности.
        assert "target_model" in state.declined_fields
        assert state.status == TaskPreparationStatus.READY
        assert all(b.field != "target_model" for b in state.blockers)

    def test_readiness_over_whole_spec_not_shown_portion(self):
        """Лимит порции вопросов не скрывает обязательные требования.

        При max_questions=2 скрытый обязательный вопрос q:target_model
        появляется только после ответа на показанную порцию; готовность
        невозможна, пока он не закрыт.
        """
        service = TaskPreparationService(max_questions=2)
        state = service.submit("Сделай красиво")
        shown_ids = [q.question_id for q in state.questions]
        assert len(shown_ids) <= 2  # порция ограничена
        assert "q:target_model" not in shown_ids  # скрыт лимитом порции
        assert state.status == TaskPreparationStatus.NEEDS_CLARIFICATION
        answers = {}
        for q in state.questions:
            if not q.required:
                continue
            answers[q.question_id] = ("промпт для генерации фото"
                                      if q.field == "__category__"
                                      else "промпт с параметрами")
        state = service.answer(state.task_id, answers)
        # Категория уточнилась (photo_generation), её обязательный
        # target_model скрыт порцией ранее — готовости НЕТ.
        assert state.classification.primary == "photo_generation"
        assert state.status == TaskPreparationStatus.NEEDS_CLARIFICATION
        blocker_fields = {b.field for b in state.blockers}
        assert "target_model" in blocker_fields
        # Закрываем оставшееся обязательное — только тогда готово.
        state = service.answer(state.task_id, {"q:target_model": "Midjourney"})
        assert state.status == TaskPreparationStatus.READY

    def test_incomplete_state_lists_blockers(self):
        service = TaskPreparationService()
        state = service.submit(PYTHON_TASK)
        state = service.answer(state.task_id, {"q:source_data": "не знаю"})
        assert state.status == TaskPreparationStatus.INCOMPLETE
        descriptions = " | ".join(b.description for b in state.blockers)
        assert "source_data" in descriptions


# ---------------------------------------------------------------------------
# Группа 3: сохранение кода и идентификаторов
# ---------------------------------------------------------------------------


class TestValuePreservation:
    def test_multiline_python_code_preserved_exactly(self):
        """Воспроизведение А: переносы и отступы кода не уничтожаются."""
        service = TaskPreparationService()
        state = service.submit(PYTHON_CODE_BLOCK)
        stored = state.spec.value(TaskField.SOURCE_DATA)
        assert isinstance(stored, tuple) and len(stored) == 1
        expected = (
            "def greet(name):\n"
            "    if name:\n"
            "        return \"hi \" + name"
        )
        assert stored[0] == expected

    def test_multiline_json_preserved_exactly(self):
        request = (
            "Составь отчёт по этим данным:\n"
            "```json\n"
            "{\n"
            "    \"месяц\": \"январь\",\n"
            "    \"сумма\": 12.5\n"
            "}\n"
            "```\n"
        )
        service = TaskPreparationService()
        state = service.submit(request)
        stored = state.spec.value(TaskField.SOURCE_DATA)
        assert stored[0] == (
            "{\n"
            "    \"месяц\": \"январь\",\n"
            "    \"сумма\": 12.5\n"
            "}"
        )

    def test_inline_json_source_data_preserved(self):
        request = ('Исходные данные: {"город": "Москва", "температура": -5.5} — '
                   "сделай сводку погоды")
        service = TaskPreparationService()
        state = service.submit(request)
        stored = state.spec.value(TaskField.SOURCE_DATA)
        assert any(item == '{"город": "Москва", "температура": -5.5}'
                   for item in stored)

    def test_model_id_with_dots_preserved(self):
        """Воспроизведение Б: точка внутри Model ID не рвёт значение."""
        request = "Создай промпт. Модель: qwen2.5-coder. Формат: JSON."
        service = TaskPreparationService()
        state = service.submit(request)
        assert state.spec.value(TaskField.TARGET_MODEL) == "qwen2.5-coder"

    def test_model_id_with_dots_via_dlya_markera(self):
        request = "Нужен промпт для модели gemini-2.5-pro, чтобы проверить код"
        service = TaskPreparationService()
        state = service.submit(request)
        assert state.spec.value(TaskField.TARGET_MODEL) == "gemini-2.5-pro"

    def test_decimal_in_constraint_preserved(self):
        request = "Напиши аннотацию. Ограничения: не более 0.5 страницы текста."
        service = TaskPreparationService()
        state = service.submit(request)
        constraints = state.spec.value(TaskField.CONSTRAINTS)
        assert any("0.5" in c for c in constraints)

    def test_url_in_constraint_not_cut(self):
        request = ("Составь письмо. Ограничения: без ссылок вида "
                   "https://example.com/promo в тексте.")
        service = TaskPreparationService()
        state = service.submit(request)
        constraints = state.spec.value(TaskField.CONSTRAINTS)
        assert any("https://example.com/promo" in c for c in constraints)

    def test_model_value_from_model_analyzer_preserves_dots(self):
        answer = json.dumps({
            "goal": "проверить код",
            "target_model": "qwen2.5-coder-32b-instruct",
        }, ensure_ascii=False)
        state = _model_service(answer).submit("проверь код")
        assert state.spec.value(TaskField.TARGET_MODEL) == (
            "qwen2.5-coder-32b-instruct"
        )

    def test_raw_request_untouched(self):
        service = TaskPreparationService()
        state = service.submit(PYTHON_CODE_BLOCK)
        assert state.spec.raw_request == PYTHON_CODE_BLOCK
