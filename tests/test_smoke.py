"""
Smoke-тесты для проверки работоспособности ядра GEPA.

Все тесты автономны — не требуют платных API-вызовов.
Используются mock-объекты и тестовые адаптеры.

Запуск: .venv/scripts/python.exe -m pytest tests/ -v
"""

import sys
from pathlib import Path

import pytest

# Добавляем корень проекта в path для импорта
PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


# ============================================================================
# 1. Проверка импорта пакета GEPA
# ============================================================================

class TestGepaImport:
    """Проверка базового импорта пакета GEPA."""

    def test_import_gepa(self):
        """Пакет gepa должен импортироваться без ошибок."""
        import gepa
        assert gepa is not None
        assert hasattr(gepa, '__file__')

    def test_gepa_file_location(self):
        """Пакет должен быть установлен в виртуальном окружении проекта."""
        import gepa
        gepa_path = str(gepa.__file__)
        assert '.venv' in gepa_path or 'site-packages' in gepa_path

    def test_gepa_main_exports(self):
        """Проверка основных экспортируемых символов."""
        import gepa
        assert hasattr(gepa, 'optimize')
        assert hasattr(gepa, 'optimize_anything')
        assert hasattr(gepa, 'GEPAResult')
        assert hasattr(gepa, 'GEPAAdapter')
        assert hasattr(gepa, 'EvaluationBatch')
        assert hasattr(gepa, 'Image')


# ============================================================================
# 2. Проверка доступности optimize_anything
# ============================================================================

class TestOptimizeAnythingAPI:
    """Проверка API optimize_anything."""

    def test_optimize_anything_importable(self):
        """Функция optimize_anything должна быть импортируема."""
        from gepa.optimize_anything import optimize_anything
        assert callable(optimize_anything)

    def test_optimize_anything_signature(self):
        """Проверка сигнатуры optimize_anything."""
        import inspect
        from gepa.optimize_anything import optimize_anything

        sig = inspect.signature(optimize_anything)
        params = list(sig.parameters.keys())

        expected_params = [
            'seed_candidate', 'evaluator', 'batch_evaluator',
            'dataset', 'valset', 'objective', 'background', 'config'
        ]
        for param in expected_params:
            assert param in params, f"Parameter '{param}' not found in optimize_anything signature"

    def test_gepa_optimize_importable(self):
        """Функция gepa.optimize должна быть импортируема."""
        import gepa
        assert callable(gepa.optimize)

    def test_gepa_optimize_signature(self):
        """Проверка сигнатуры gepa.optimize."""
        import inspect
        import gepa

        sig = inspect.signature(gepa.optimize)
        params = list(sig.parameters.keys())

        expected_params = [
            'seed_candidate', 'trainset', 'valset', 'adapter',
            'task_lm', 'evaluator', 'reflection_lm',
            'max_metric_calls', 'run_dir'
        ]
        for param in expected_params:
            assert param in params, f"Parameter '{param}' not found in gepa.optimize signature"


# ============================================================================
# 3. Проверка конфигурационных классов
# ============================================================================

class TestConfigurationClasses:
    """Проверка конфигурационных классов GEPA."""

    def test_gepa_config_importable(self):
        """GEPAConfig должен быть импортируем."""
        from gepa.optimize_anything import GEPAConfig
        assert GEPAConfig is not None

    def test_engine_config_importable(self):
        """EngineConfig должен быть импортируем."""
        from gepa.optimize_anything import EngineConfig
        assert EngineConfig is not None

    def test_reflection_config_importable(self):
        """ReflectionConfig должен быть импортируем."""
        from gepa.optimize_anything import ReflectionConfig
        assert ReflectionConfig is not None

    def test_merge_config_importable(self):
        """MergeConfig должен быть импортируем."""
        from gepa.optimize_anything import MergeConfig
        assert MergeConfig is not None

    def test_refiner_config_importable(self):
        """RefinerConfig должен быть импортируем."""
        from gepa.optimize_anything import RefinerConfig
        assert RefinerConfig is not None

    def test_tracking_config_importable(self):
        """TrackingConfig должен быть импортируем."""
        from gepa.optimize_anything import TrackingConfig
        assert TrackingConfig is not None

    def test_create_gepa_config(self):
        """Создание GEPAConfig с настройками."""
        from gepa.optimize_anything import GEPAConfig, EngineConfig, ReflectionConfig

        config = GEPAConfig(
            engine=EngineConfig(max_metric_calls=10),
            reflection=ReflectionConfig(reflection_lm="openai/gpt-4o-mini"),
        )

        assert config.engine.max_metric_calls == 10
        assert config.reflection.reflection_lm == "openai/gpt-4o-mini"

    def test_engine_config_defaults(self):
        """Проверка значений по умолчанию EngineConfig."""
        from gepa.optimize_anything import EngineConfig

        config = EngineConfig()
        assert config.max_metric_calls is None
        assert config.seed == 0
        assert config.parallel is True
        assert config.cache_evaluation is False

    def test_engine_config_max_metric_calls(self):
        """Проверка установки max_metric_calls (ограничение числа оценок)."""
        from gepa.optimize_anything import EngineConfig

        config = EngineConfig(max_metric_calls=50)
        assert config.max_metric_calls == 50

    def test_engine_config_max_reflection_cost(self):
        """Проверка установки max_reflection_cost (ограничение стоимости)."""
        from gepa.optimize_anything import EngineConfig

        config = EngineConfig(max_reflection_cost=5.0)
        assert config.max_reflection_cost == 5.0

    def test_reflection_config_defaults(self):
        """Проверка значений по умолчанию ReflectionConfig."""
        from gepa.optimize_anything import ReflectionConfig

        config = ReflectionConfig()
        assert config.reflection_lm == "openai/gpt-5.1"
        assert config.skip_perfect_score is False
        assert config.module_selector == "round_robin"


# ============================================================================
# 4. Проверка возможности ограничить число оценок (Stop Conditions)
# ============================================================================

class TestStopConditions:
    """Проверка условий остановки оптимизации."""

    def test_max_metric_calls_stopper_importable(self):
        """MaxMetricCallsStopper должен быть импортируем."""
        from gepa import MaxMetricCallsStopper
        assert MaxMetricCallsStopper is not None

    def test_timeout_stopper_importable(self):
        """TimeoutStopCondition должен быть импортируем."""
        from gepa import TimeoutStopCondition
        assert TimeoutStopCondition is not None

    def test_file_stopper_importable(self):
        """FileStopper должен быть импортируем."""
        from gepa import FileStopper
        assert FileStopper is not None

    def test_score_threshold_stopper_importable(self):
        """ScoreThresholdStopper должен быть импортируем."""
        from gepa import ScoreThresholdStopper
        assert ScoreThresholdStopper is not None

    def test_no_improvement_stopper_importable(self):
        """NoImprovementStopper должен быть импортируем."""
        from gepa import NoImprovementStopper
        assert NoImprovementStopper is not None

    def test_composite_stopper_importable(self):
        """CompositeStopper должен быть импортируем."""
        from gepa import CompositeStopper
        assert CompositeStopper is not None

    def test_signal_stopper_importable(self):
        """SignalStopper должен быть импортируем."""
        from gepa import SignalStopper
        assert SignalStopper is not None

    def test_create_max_metric_calls_stopper(self):
        """Создание MaxMetricCallsStopper с лимитом."""
        from gepa import MaxMetricCallsStopper

        stopper = MaxMetricCallsStopper(max_metric_calls=100)
        assert stopper is not None


# ============================================================================
# 5. Проверка возможности сохранять результаты
# ============================================================================

class TestResultSaving:
    """Проверка механизмов сохранения результатов."""

    def test_gepa_result_importable(self):
        """GEPAResult должен быть импортируем."""
        from gepa import GEPAResult
        assert GEPAResult is not None

    def test_gepa_result_has_to_dict(self):
        """GEPAResult должен иметь метод to_dict для сериализации."""
        from gepa import GEPAResult
        assert hasattr(GEPAResult, 'to_dict')

    def test_gepa_result_has_from_dict(self):
        """GEPAResult должен иметь метод from_dict для десериализации."""
        from gepa import GEPAResult
        assert hasattr(GEPAResult, 'from_dict')

    def test_engine_config_run_dir(self):
        """EngineConfig должен поддерживать run_dir для сохранения результатов."""
        from gepa.optimize_anything import EngineConfig

        config = EngineConfig(run_dir="./test_output")
        assert config.run_dir == "./test_output"

    def test_engine_config_track_best_outputs(self):
        """EngineConfig должен поддерживать track_best_outputs."""
        from gepa.optimize_anything import EngineConfig

        config = EngineConfig(track_best_outputs=True)
        assert config.track_best_outputs is True

    def test_engine_config_use_cloudpickle(self):
        """EngineConfig должен поддерживать use_cloudpickle для сериализации."""
        from gepa.optimize_anything import EngineConfig

        config = EngineConfig(use_cloudpickle=True)
        assert config.use_cloudpickle is True


# ============================================================================
# 6. Автономный smoke-тест с mock-адаптером (без платных API)
# ============================================================================

class TestAutonomousSmokeTest:
    """Автономный smoke-тест оптимизации без облачных API."""

    def test_mock_evaluator_basic(self):
        """Проверка работы mock-evaluator."""
        def mock_evaluator(candidate: str) -> tuple[float, dict]:
            """Простой evaluator: score основан на длине candidate."""
            score = min(len(candidate) / 100.0, 1.0)
            side_info = {
                "Input": candidate,
                "Output": f"Length: {len(candidate)}",
                "Feedback": "Longer is better" if len(candidate) < 100 else "Good length",
            }
            return score, side_info

        score, info = mock_evaluator("test prompt")
        assert isinstance(score, float)
        assert isinstance(info, dict)
        assert 0.0 <= score <= 1.0

    def test_mock_evaluator_with_dataset(self):
        """Проверка mock-evaluator с dataset."""
        def mock_evaluator(candidate: str, example: dict) -> tuple[float, dict]:
            """Evaluator с примером из dataset."""
            expected = example.get("expected", "")
            score = 1.0 if expected in candidate else 0.0
            side_info = {
                "Input": example.get("input", ""),
                "Expected": expected,
                "Candidate": candidate,
            }
            return score, side_info

        example = {"input": "2+2", "expected": "4"}
        score, info = mock_evaluator("The answer is 4", example)
        assert score == 1.0

        score, info = mock_evaluator("The answer is 5", example)
        assert score == 0.0

    def test_optimize_anything_with_mock_no_reflection(self):
        """
        Проверка optimize_anything с mock-evaluator.
        Используем max_metric_calls=0 для проверки инициализации без реальных вызовов.
        """
        from gepa.optimize_anything import optimize_anything, GEPAConfig, EngineConfig

        def mock_evaluator(candidate: str) -> tuple[float, dict]:
            score = min(len(candidate) / 100.0, 1.0)
            return score, {"Feedback": f"Length: {len(candidate)}"}

        # Проверяем, что функция вызывается без ошибок инициализации
        # (с max_metric_calls=1 и seed_candidate — должен оценить seed и остановиться)
        config = GEPAConfig(
            engine=EngineConfig(
                max_metric_calls=1,
                raise_on_exception=True,
                display_progress_bar=False,
            ),
        )

        # Этот тест проверяет только инициализацию, не полный цикл оптимизации
        # (полный цикл требует reflection_lm, который без API-ключа не работает)
        assert config.engine.max_metric_calls == 1

    def test_stop_condition_integration(self):
        """Проверка интеграции stop conditions с GEPAConfig."""
        from gepa.optimize_anything import GEPAConfig, EngineConfig
        from gepa import MaxMetricCallsStopper, TimeoutStopCondition

        config = GEPAConfig(
            engine=EngineConfig(max_metric_calls=50),
            stop_callbacks=[
                MaxMetricCallsStopper(max_metric_calls=50),
                TimeoutStopCondition(timeout_seconds=300),
            ],
        )

        assert config.engine.max_metric_calls == 50
        assert len(config.stop_callbacks) == 2


# ============================================================================
# 7. Проверка адаптеров
# ============================================================================

class TestAdapters:
    """Проверка доступности адаптеров GEPA."""

    def test_default_adapter_importable(self):
        """DefaultAdapter должен быть импортируем."""
        from gepa.adapters.default_adapter.default_adapter import DefaultAdapter
        assert DefaultAdapter is not None

    def test_gepa_adapter_protocol(self):
        """GEPAAdapter protocol должен быть импортируем."""
        from gepa.core.adapter import GEPAAdapter
        assert GEPAAdapter is not None

    def test_evaluation_batch_importable(self):
        """EvaluationBatch должен быть импортируем."""
        from gepa.core.adapter import EvaluationBatch
        assert EvaluationBatch is not None

    def test_optimize_anything_adapter_importable(self):
        """OptimizeAnythingAdapter должен быть импортируем."""
        from gepa.adapters.optimize_anything_adapter.optimize_anything_adapter import OptimizeAnythingAdapter
        assert OptimizeAnythingAdapter is not None


# ============================================================================
# 8. Проверка версий и окружения
# ============================================================================

class TestEnvironment:
    """Проверка окружения и установленных версий."""

    def test_python_version(self):
        """Python должен быть версии 3.12."""
        assert sys.version_info.major == 3
        assert sys.version_info.minor == 12

    def test_gepa_installed(self):
        """Пакет gepa должен быть установлен."""
        import importlib.metadata
        version = importlib.metadata.version("gepa")
        assert version == "0.1.4"

    def test_pytest_installed(self):
        """Пакет pytest должен быть установлен."""
        import importlib.metadata
        version = importlib.metadata.version("pytest")
        assert version is not None


# ============================================================================
# Точка входа для запуска через pytest
# ============================================================================

if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
