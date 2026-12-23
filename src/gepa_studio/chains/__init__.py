"""Chains: template decomposition, validation and sequential execution.

Workstream B of the «Рабочий цикл» block (.dev_contracts3.md §B).

Public API:

- Chain / ChainStep / ModelSelector — the data model (ordered sequential
  steps; run-state lives on the steps);
- template_decompose — TEMPLATE decomposition of a prepared task into a
  chain (reference 4-step бриф → структура → черновик → проверка for
  textual/marketing categories, generic 3 steps otherwise). It is шаблонная
  декомпозиция, НЕ модельный анализ: no network, no model output;
- validate_chain / ChainValidationError — Russian problem lists for editing
  and for run-time (for_run=True);
- ChainExecutor / ChainRunResult / ChainRunStatus — sequential execution
  through INJECTED providers (one per step via task_provider_resolver),
  stop_event checks before every step and every call, previous results
  substituted AS DATA only, no automatic retries. Chain execution is NOT
  GEPA-optimization and claims nothing about improvement;
- ChainStore / InMemoryChainStore — the storage INTERFACE (the real store
  is storage/history.py, added by workstream A) and an in-memory
  implementation for tests.

The HTTP layer lives in gepa_studio.app.chains_api (APIRouter + register).
"""

from .model import (
    INPUT_MODES,
    INPUT_MODE_FROM_STEP,
    INPUT_MODE_LITERAL,
    INPUT_MODE_TASK_FIELDS,
    ORIGINS,
    ORIGIN_MANUAL,
    ORIGIN_TEMPLATE,
    SCHEMA_VERSION,
    STATE_DONE,
    STATE_FAILED,
    STATE_PENDING,
    STATE_RUNNING,
    STATE_SKIPPED,
    STATE_STOPPED,
    STEP_STATES,
    Chain,
    ChainModelError,
    ChainStep,
    ModelSelector,
    new_chain_id,
    new_step_id,
)
from .decomposer import TEXT_MATERIAL_CATEGORIES, template_decompose
from .validation import ChainValidationError, validate_chain
from .executor import (
    ChainExecutor,
    ChainRunResult,
    ChainRunStatus,
    ChainStopped,
    PREV_RESULT_HEADER,
    build_step_message,
)
from .store import ChainStore, InMemoryChainStore, missing_chain_methods

__all__ = [
    # model
    "SCHEMA_VERSION", "INPUT_MODES", "INPUT_MODE_LITERAL",
    "INPUT_MODE_TASK_FIELDS", "INPUT_MODE_FROM_STEP", "ORIGINS",
    "ORIGIN_TEMPLATE", "ORIGIN_MANUAL", "STEP_STATES", "STATE_PENDING",
    "STATE_RUNNING", "STATE_DONE", "STATE_FAILED", "STATE_STOPPED",
    "STATE_SKIPPED", "Chain", "ChainStep", "ModelSelector",
    "ChainModelError", "new_chain_id", "new_step_id",
    # decomposer
    "template_decompose", "TEXT_MATERIAL_CATEGORIES",
    # validation
    "validate_chain", "ChainValidationError",
    # executor
    "ChainExecutor", "ChainRunResult", "ChainRunStatus", "ChainStopped",
    "build_step_message", "PREV_RESULT_HEADER",
    # storage interface
    "ChainStore", "InMemoryChainStore", "missing_chain_methods",
]
