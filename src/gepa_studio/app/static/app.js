/*
 * GEPA Prompt Studio — static frontend (role C).
 *
 * Vanilla JavaScript: no frameworks, no build step, no external assets.
 * All requests go to the same origin over relative URLs only.
 *
 * Contents:
 *   1. Tiny DOM helpers
 *   2. API wrapper (adds X-Studio-Request to mutating requests)
 *   3. Shared state and Russian label dictionaries
 *   4. Toast, inline errors, loading/empty/error builders
 *   5. Generic value renderer (tables, key-value) for transparent results
 *   6. Router (hash navigation over 4 sections)
 *   7. Section "New task"
 *   8. Section "Prompt and experiment" (prompt, budget preview, run, poll)
 *   9. Section "History"
 *  10. Section "AI providers and models"
 *  11. Init
 */

'use strict';

(function () {
  // ============================================================
  // 1. Tiny DOM helpers
  // ============================================================

  const PROP_ATTRS = new Set(['value', 'checked', 'selected', 'disabled', 'readOnly']);

  function el(tag, attrs) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const pair of Object.entries(attrs)) {
        const key = pair[0];
        const value = pair[1];
        if (value === null || value === undefined || value === false) continue;
        if (key === 'class') node.className = value;
        else if (key === 'text') node.textContent = value;
        else if (PROP_ATTRS.has(key)) node[key] = value === true ? true : value;
        else if (key.slice(0, 2) === 'on' && typeof value === 'function') node.addEventListener(key.slice(2).toLowerCase(), value);
        else node.setAttribute(key, value === true ? '' : String(value));
      }
    }
    for (let i = 2; i < arguments.length; i += 1) {
      appendChildren(node, arguments[i]);
    }
    return node;
  }

  function appendChildren(node, child) {
    if (child === null || child === undefined || child === false || child === true) return;
    if (Array.isArray(child)) {
      child.forEach((item) => appendChildren(node, item));
      return;
    }
    if (child.nodeType) {
      node.append(child);
    } else {
      node.append(document.createTextNode(String(child)));
    }
  }

  function $(selector, root) {
    return (root || document).querySelector(selector);
  }

  function clear(node) {
    if (!node) return;
    node.replaceChildren();
    node.removeAttribute('aria-busy');
  }

  // ============================================================
  // 2. API wrapper: relative URLs only, X-Studio-Request on mutations
  // ============================================================

  class ApiError extends Error {
    constructor(message, status, data) {
      super(message);
      this.name = 'ApiError';
      this.status = status || 0;
      this.data = data || null;
    }
  }

  const MUTATING_METHODS = new Set(['POST', 'PATCH', 'PUT', 'DELETE']);

  async function api(path, options) {
    const opts = options || {};
    if (/^https?:\/\//i.test(path)) {
      // Local application: external addresses are never requested.
      throw new ApiError('Внешние адреса запрещены: интерфейс работает только с API этого приложения.', 0, null);
    }
    const method = String(opts.method || 'GET').toUpperCase();
    const headers = { Accept: 'application/json' };
    if (MUTATING_METHODS.has(method)) {
      headers['X-Studio-Request'] = '1';
    }
    let body;
    if (opts.body !== undefined) {
      headers['Content-Type'] = 'application/json';
      body = JSON.stringify(opts.body);
    }
    let response;
    try {
      response = await fetch(path, { method, headers, body, credentials: 'same-origin' });
    } catch (err) {
      throw new ApiError(
        'Не удалось связаться с сервером GEPA Studio. Проверьте подключение и обновите страницу.',
        0,
        null
      );
    }
    let data = null;
    const raw = await response.text();
    if (raw) {
      try {
        data = JSON.parse(raw);
      } catch (err) {
        data = null;
      }
    }
    if (!response.ok) {
      const detail = data && typeof data.detail === 'string' && data.detail
        ? data.detail
        : 'Ошибка запроса (код ' + response.status + '). Попробуйте ещё раз или обновите страницу.';
      throw new ApiError(detail, response.status, data);
    }
    return data;
  }

  // ============================================================
  // 3. Shared state and Russian label dictionaries
  // ============================================================

  const POLL_INTERVAL_MS = 1000;

  const appState = {
    demoMode: false,
    liveCallsEnabled: false,
    authRequired: false,
    activeRun: null,
    examplesLoaded: false,
    mode: 'QUICK',
    currentTaskId: null,
    generated: {},
    previewKey: null,
    confirmKey: null,
    pendingConfirm: null,
    launchChoices: [],
    launchSelection: {},
    providers: {},
    promptPendingConfirm: null,
    promptVersionId: null,
    versions: [],
    versionsTaskId: null,
    editorDirty: false,
    pollRunId: null,
    pollTimer: null,
    historyTasks: [],
    historyRuns: [],
    chainRunId: null,
    chainRunChainId: null,
    chainRunStatus: null,
    chainPollTimer: null,
    chainPendingConfirm: null,
    // Простое подключение: результат последнего теста до сохранения.
    connectionTest: null,
    connectionTestModels: [],
    connectionManualModels: [],
    editingConnectionId: null,
  };

  // Модели нужны только тем режимам, которые реально вызывают провайдеров.
  const ROLES_BY_MODE = {
    QUICK: [],
    PRO: ['reflection'],
    DEEP: ['task', 'reflection', 'evaluator'],
  };

  const VERSION_SOURCE_LABELS = {
    template: 'шаблон',
    manual: 'вручную',
    restore: 'восстановлена',
    model: 'модель',
    experiment: 'эксперимент',
  };

  const TASK_STATUS_LABELS = {
    needs_clarification: 'Требуются уточнения',
    ready: 'Готова к генерации промпта',
    incomplete: 'Недостаточно данных',
    analysis_failed: 'Анализ не удался',
  };

  const TASK_STATUS_KIND = {
    needs_clarification: 'info',
    ready: 'ok',
    incomplete: 'warn',
    analysis_failed: 'err',
  };

  const RUN_STATUS = {
    queued: { text: 'В очереди', kind: 'info' },
    running: { text: 'Выполняется', kind: 'info' },
    completed: { text: 'Завершён', kind: 'ok' },
    stopped_by_user: { text: 'Остановлен пользователем', kind: 'warn' },
    stopped_by_budget: { text: 'Остановлен по бюджету', kind: 'warn' },
    error: { text: 'Ошибка', kind: 'err' },
    unsupported: { text: 'Не поддерживается', kind: 'muted' },
    interrupted: { text: 'прервано (перезапуск приложения)', kind: 'warn' },
  };

  const PROVIDER_STATUS = {
    'NOT CONFIGURED': { text: 'Не настроен', kind: 'muted' },
    'CONFIGURED': { text: 'Ключ задан (не проверен)', kind: 'warn' },
    'TESTED': { text: 'Проверен живым вызовом', kind: 'ok' },
  };

  const ROLE_LABELS = {
    task: 'Модель задачи',
    reflection: 'Модель рефлексии',
    evaluator: 'Модель оценки',
  };

  // Task C: the 6 known model roles (ModelRole values from the backend) —
  // Russian titles for the roles select of the models block.
  const MODEL_ROLE_LABELS = {
    task_model: 'Выполнение задач',
    reflection_model: 'Рефлексия',
    evaluator_model: 'Оценка',
    vision_model: 'Анализ изображений',
    audio_model: 'Аудио',
    prompt_generator_model: 'Генерация промптов',
  };

  // Availability is honest: only a real live check may move a model out of
  // «Не проверена», and this build performs no live checks at all.
  const MODEL_AVAILABILITY = {
    unknown: { text: 'Не проверена', kind: 'muted' },
    available: { text: 'Доступна', kind: 'ok' },
    unavailable: { text: 'Недоступна', kind: 'warn' },
  };

  const MODES = [
    {
      id: 'QUICK',
      title: 'QUICK — быстрый',
      description: 'Без оптимизации и без вызовов моделей: исходный промпт плюс честные правила применения. Улучшение не доказывается.',
    },
    {
      id: 'PRO',
      title: 'PRO — оптимизация текста',
      description: 'GEPA улучшает текст промпта по явным критериям (несколько вызовов модели рефлексии). Заявляется только изменение оценки текста, не результата генерации.',
    },
    {
      id: 'DEEP',
      title: 'DEEP — глубокое сравнение',
      description: 'Исходный и оптимизированный промпты выполняются на одинаковых примерах, ответы сравниваются по критериям. Результат может не улучшиться — это честно фиксируется.',
    },
  ];

  const AUTH_TYPE_LABELS = {
    bearer: 'Bearer-токен (Authorization)',
    'x-api-key': 'Заголовок x-api-key',
    x_api_key: 'Заголовок x-api-key',
    custom_header: 'Особый секретный заголовок',
    none: 'Без авторизации',
  };

  // Значение auth_type из API (x_api_key) → значение <select> в форме.
  const AUTH_SELECT_VALUE = {
    bearer: 'bearer',
    x_api_key: 'x-api-key',
    'x-api-key': 'x-api-key',
    custom_header: 'custom_header',
    none: 'none',
  };

  const CANDIDATE_SOURCE = {
    seed: 'исходный (seed)',
    gepa: 'GEPA',
    executed: 'выполненный',
  };

  const FIELD_LABELS = {
    goal: 'Цель',
    audience: 'Аудитория',
    tone: 'Тон и стиль',
    style: 'Стиль',
    constraints: 'Ограничения',
    output_format: 'Формат результата',
    output_language: 'Язык результата',
    language: 'Язык',
    length: 'Объём',
    source_data: 'Исходные данные',
    input_data: 'Входные данные',
    evaluation_criteria: 'Критерии оценки',
    success_criteria: 'Критерии успеха',
    artifacts: 'Артефакты',
    examples: 'Примеры',
    context: 'Контекст',
    topic: 'Тема',
    platform: 'Платформа',
    role: 'Роль',
    domain: 'Область',
    task_type: 'Тип задачи',
    format: 'Формат',
  };

  const ARTIFACT_LABELS = {
    text_prompt: 'Текстовый промпт',
    system_prompt: 'Системная инструкция',
    skill_md: 'SKILL.md',
    prompt_chain: 'Цепочка промптов',
    code: 'Код',
  };

  const KEY_LABELS = {
    seed: 'Исходный промпт',
    optimized: 'Оптимизированный',
    total: 'Итого',
    avg: 'Среднее',
    mean: 'Среднее',
    criterion: 'Критерий',
    criteria: 'Критерии',
    score: 'Оценка',
    examples: 'Примеры',
    improvement: 'Изменение',
    name: 'Название',
    description: 'Описание',
    weight: 'Вес',
    summary: 'Итог',
    verdict: 'Вывод',
    note: 'Примечание',
    per_criterion: 'По критериям',
    max_cost_usd: 'Максимальная стоимость, $',
    max_calls: 'Максимум вызовов',
    max_metric_calls: 'Максимум оценок (metric calls)',
    max_prompt_tokens: 'Максимум входных токенов',
    max_completion_tokens: 'Максимум выходных токенов',
    timeout_seconds: 'Тайм-аут, сек',
    max_retries: 'Повторы',
    max_attempts: 'Максимум попыток',
    unknown_cost_policy: 'Политика неизвестных цен',
    scope_connection_id: 'Только подключение',
    scope_model_id: 'Только модель',
  };

  function fieldLabel(name) {
    return FIELD_LABELS[name] || String(name);
  }

  function keyLabel(name) {
    return KEY_LABELS[name] || String(name);
  }

  function badge(text, kind) {
    return el('span', { class: 'badge badge-' + (kind || 'muted'), text: text });
  }

  function runStatusBadge(run) {
    const info = RUN_STATUS[run.status] || { text: run.status, kind: 'muted' };
    return badge(info.text, info.kind);
  }

  function strValue(value) {
    if (value === null || value === undefined || value === '') return '—';
    if (Array.isArray(value)) {
      return value.length
        ? value.map((item) => (item !== null && typeof item === 'object' ? safeJson(item) : String(item))).join(' · ')
        : '—';
    }
    if (typeof value === 'object') return safeJson(value);
    return String(value);
  }

  function fmtDate(iso) {
    if (!iso) return '—';
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return String(iso);
    return date.toLocaleString('ru-RU', {
      day: '2-digit',
      month: '2-digit',
      year: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    });
  }

  function fmtUsd(value) {
    const num = Number(value);
    if (!Number.isFinite(num)) return String(value);
    let text = num.toFixed(6);
    if (text.indexOf('.') !== -1) {
      text = text.replace(/0+$/, '').replace(/\.$/, '');
    }
    return '$' + text;
  }

  function fmtNum(value) {
    const num = Number(value);
    if (!Number.isFinite(num)) return String(value);
    return String(Math.round(num * 1000) / 1000);
  }

  function truncate(text, limit) {
    const str = String(text);
    return str.length > limit ? str.slice(0, limit - 1) + '…' : str;
  }

  function safeJson(value) {
    try {
      return JSON.stringify(value, null, 1);
    } catch (err) {
      return String(value);
    }
  }

  function kvRow(key, value) {
    const node = value && value.nodeType ? value : el('span', { text: strValue(value) });
    return el('div', { class: 'kv-row' },
      el('span', { class: 'kv-key', text: key }),
      el('span', { class: 'kv-val' }, node));
  }

  function codeBlock(text) {
    return el('pre', { class: 'prompt-pre', text: text === null || text === undefined ? '' : String(text) });
  }

  function errorBox(message) {
    return el('div', { class: 'error-box', role: 'alert' }, message);
  }

  function warnBox(message) {
    return el('div', { class: 'warn-box' }, message);
  }

  function successBox(message) {
    return el('div', { class: 'success-box', role: 'status' }, message);
  }

  function infoBox(message) {
    return el('div', { class: 'info-box' }, message);
  }

  function emptyState(message) {
    return el('div', { class: 'empty-state' }, message);
  }

  function renderLoading(container, message) {
    clear(container);
    container.setAttribute('aria-busy', 'true');
    container.append(el('div', { class: 'empty-state' },
      el('span', { class: 'spinner', 'aria-hidden': 'true' }),
      el('span', { text: message || 'Загрузка…' })));
  }

  function setInlineError(slot, message) {
    if (!slot) return;
    if (message) {
      slot.textContent = message;
      slot.hidden = false;
    } else {
      slot.textContent = '';
      slot.hidden = true;
    }
  }

  // ============================================================
  // 4. Toast and clipboard
  // ============================================================

  let toastTimer = null;

  function showToast(message, kind) {
    const node = $('#notice');
    if (!node) return;
    node.className = 'notice notice-' + (kind || 'info');
    node.textContent = message;
    node.hidden = false;
    if (toastTimer) window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(() => { node.hidden = true; }, 6000);
  }

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (err) {
      // Fallback for browsers without the async clipboard API.
      const helper = document.createElement('textarea');
      helper.value = text;
      helper.setAttribute('readonly', '');
      helper.style.position = 'fixed';
      helper.style.left = '-9999px';
      document.body.append(helper);
      helper.select();
      let copied = false;
      try {
        copied = document.execCommand('copy');
      } catch (innerErr) {
        copied = false;
      }
      helper.remove();
      return copied;
    }
  }

  function copyToClipboard(text) {
    copyText(text).then((ok) => {
      showToast(ok ? 'Скопировано в буфер обмена.' : 'Не удалось скопировать — выделите текст вручную.', ok ? 'success' : 'error');
    });
  }

  // ============================================================
  // 5. Generic value renderer (transparent results)
  // ============================================================

  function renderValue(value, depth) {
    const d = depth || 0;
    if (value === null || value === undefined) return el('span', { class: 'muted', text: '—' });
    const type = typeof value;
    if (type === 'string') return document.createTextNode(value);
    if (type === 'number' || type === 'boolean') return document.createTextNode(String(value));
    if (type !== 'object') return document.createTextNode(String(value));
    if (d >= 3) return el('code', { class: 'mono small', text: safeJson(value) });
    if (Array.isArray(value)) {
      if (!value.length) return el('span', { class: 'muted', text: 'нет данных' });
      const allObjects = value.every((item) => item !== null && typeof item === 'object' && !Array.isArray(item));
      if (allObjects) return renderObjectTable(value, d);
      return el('ul', { class: 'plain-list' }, value.map((item) => el('li', {}, renderValue(item, d + 1))));
    }
    const entries = Object.entries(value);
    if (!entries.length) return el('span', { class: 'muted', text: 'нет данных' });
    return el('div', { class: 'kv' }, entries.map((entry) =>
      el('div', { class: 'kv-row' },
        el('span', { class: 'kv-key', text: keyLabel(entry[0]) }),
        el('span', { class: 'kv-val' }, renderValue(entry[1], d + 1)))));
  }

  function renderObjectTable(rows, depth) {
    const d = depth || 0;
    const keys = [];
    rows.forEach((row) => {
      Object.keys(row || {}).forEach((key) => {
        if (!keys.includes(key)) keys.push(key);
      });
    });
    return el('table', { class: 'data-table' },
      el('thead', {}, el('tr', {}, keys.map((key) => el('th', { scope: 'col', text: keyLabel(key) })))),
      el('tbody', {}, rows.map((row) => el('tr', {}, keys.map((key) => {
        const value = (row || {})[key];
        const cell = value !== null && typeof value === 'object'
          ? el('code', { class: 'mono small', text: safeJson(value) })
          : renderValue(value, d + 1);
        return el('td', {}, cell);
      })))));
  }

  // ============================================================
  // 6. Router: 4 sections via location.hash
  // ============================================================

  const SECTIONS = { new: true, prompt: true, history: true, providers: true, chains: true };

  function currentSectionName() {
    const name = (window.location.hash || '').replace(/^#/, '');
    return SECTIONS[name] ? name : 'new';
  }

  function showSection(name) {
    Object.keys(SECTIONS).forEach((key) => {
      const section = document.getElementById('section-' + key);
      if (section) section.hidden = key !== name;
    });
    document.querySelectorAll('[data-nav-link]').forEach((link) => {
      if (link.getAttribute('data-nav-link') === name) {
        link.setAttribute('aria-current', 'page');
      } else {
        link.removeAttribute('aria-current');
      }
    });
    window.scrollTo({ top: 0, behavior: 'auto' });
    onSectionShown(name);
  }

  function onSectionShown(name) {
    if (name === 'new') {
      if (!appState.examplesLoaded) loadExamples();
    } else if (name === 'prompt') {
      loadTasks();
      loadLaunchChoices();
    } else if (name === 'history') {
      loadHistory();
    } else if (name === 'providers') {
      loadProvidersSection();
    } else if (name === 'chains') {
      loadChains();
      loadLaunchChoices();
    }
  }

  // ============================================================
  // 7. Section "New task"
  // ============================================================

  async function loadExamples() {
    const box = $('#examples-list');
    renderLoading(box, 'Загружаем примеры…');
    try {
      const data = await api('api/examples');
      appState.examplesLoaded = true;
      clear(box);
      const examples = data.examples || [];
      if (!examples.length) {
        box.append(el('span', { class: 'muted small', text: 'Примеры недоступны.' }));
        return;
      }
      examples.forEach((example) => {
        box.append(el('button', {
          class: 'chip chip-btn',
          type: 'button',
          text: example.title || example.id,
          title: 'Подставить пример в поле запроса',
          onclick: () => {
            $('#request-text').value = example.request || '';
            $('#request-text').focus();
          },
        }));
      });
    } catch (err) {
      clear(box);
      box.append(el('span', { class: 'muted small', text: 'Не удалось загрузить примеры: ' + err.message }));
    }
  }

  async function submitTask() {
    const raw = $('#request-text').value.trim();
    if (!raw) {
      setInlineError($('#new-error'), 'Введите текст запроса: опишите, какой промпт нужен.');
      return;
    }
    setInlineError($('#new-error'), null);
    renderLoading($('#task-state'), 'Анализируем запрос…');
    try {
      const state = await api('api/tasks', {
        method: 'POST',
        body: { raw_request: raw, analysis_kind: $('#analysis-kind').value || 'rule' },
      });
      appState.currentTaskId = state.task_id;
      renderTaskState($('#task-state'), state, { questions: true, readyButton: true });
      $('#task-state').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    } catch (err) {
      clear($('#task-state'));
      setInlineError($('#new-error'), err.message);
    }
  }

  function renderTaskState(container, state, options) {
    const opts = options || {};
    clear(container);
    if (!state) {
      container.append(emptyState('Состояние задачи недоступно.'));
      return;
    }
    container.append(el('div', { class: 'card' },
      el('div', { class: 'task-head' },
        badge(TASK_STATUS_LABELS[state.status] || state.status, TASK_STATUS_KIND[state.status] || 'muted'),
        el('span', { class: 'mono small muted', text: 'Задача: ' + (state.task_id || '—') })),
      state.status_note ? el('p', { text: state.status_note }) : null,
      state.from_history
        ? el('p', { class: 'muted small', text: 'Показан снимок из истории: только просмотр, уточняющие вопросы в снимке не сохраняются.' })
        : null));

    if (state.session_error) {
      container.append(errorBox('Продолжение невозможно: ' + state.session_error));
    }
    if (state.status === 'analysis_failed' && state.analysis_error) {
      container.append(errorBox('Анализ не удался: ' + state.analysis_error));
    }

    const spec = state.spec || {};
    const grid = el('div', { class: 'two-col' });
    grid.append(renderFactsBox(spec));
    grid.append(renderAssumptionsBox(spec));
    container.append(grid);

    appendFieldsOverview(container, spec);
    appendDeclinedBox(container, spec);
    appendBlockersBox(container, state);

    if (opts.questions !== false && !state.from_history) {
      const questions = state.questions || [];
      if (questions.length) {
        container.append(renderQuestions(container, state, opts));
      }
    }

    if (state.status === 'ready' && opts.readyButton) {
      container.append(el('div', { class: 'card subcard ready-box' },
        el('p', { text: 'Задача готова: обязательных данных хватает, чтобы сгенерировать промпт.' }),
        el('button', {
          class: 'btn btn-primary',
          type: 'button',
          text: 'К промпту',
          onclick: () => {
            appState.currentTaskId = state.task_id;
            window.location.hash = '#prompt';
          },
        })));
    }

    if (opts.hideButton) {
      container.append(el('div', { class: 'row-gap' },
        state.from_history
          ? badge('только просмотр', 'muted')
          : badge('можно продолжить: ответы и генерация работают', 'ok'),
        !state.from_history
          ? el('button', {
            class: 'btn btn-primary btn-small',
            type: 'button',
            text: 'К промпту',
            onclick: () => {
              appState.currentTaskId = state.task_id;
              window.location.hash = '#prompt';
            },
          })
          : null,
        el('button', {
          class: 'btn btn-ghost btn-small',
          type: 'button',
          text: 'Скрыть',
          onclick: () => clear(container),
        })));
    }
  }

  function renderFactsBox(spec) {
    const box = el('div', { class: 'card subcard' }, el('h3', { text: 'Факты от пользователя' }));
    const facts = spec.user_facts || [];
    if (!facts.length) {
      box.append(el('p', { class: 'muted', text: 'Пока нет подтверждённых фактов.' }));
      return box;
    }
    const list = el('ul', { class: 'plain-list' });
    facts.forEach((fact) => {
      list.append(el('li', {},
        el('strong', { text: fieldLabel(fact.field) + ': ' }),
        el('span', { text: strValue(fact.value) }),
        fact.evidence ? el('span', { class: 'muted small', text: ' (основание: ' + fact.evidence + ')' }) : null,
        fact.origin === 'answer' ? el('span', { class: 'muted small', text: ' — из вашего ответа' }) : null));
    });
    box.append(list);
    return box;
  }

  function renderAssumptionsBox(spec) {
    const box = el('div', { class: 'card subcard' }, el('h3', { text: 'Предположения' }));
    const assumptions = spec.assumptions || [];
    if (!assumptions.length) {
      box.append(el('p', { class: 'muted', text: 'Анализатор не сделал предположений.' }));
      return box;
    }
    const list = el('ul', { class: 'plain-list' });
    assumptions.forEach((assumption) => {
      list.append(el('li', {},
        el('strong', { text: fieldLabel(assumption.field) + ': ' }),
        el('span', { text: strValue(assumption.value) + ' ' }),
        el('span', { class: 'badge badge-warn', text: 'предположение анализатора' }),
        assumption.reason ? el('span', { class: 'muted small', text: ' (' + assumption.reason + ')' }) : null));
    });
    box.append(list);
    return box;
  }

  function appendFieldsOverview(container, spec) {
    const fields = spec.fields || {};
    const keys = Object.keys(fields);
    if (!keys.length) return;
    const box = el('div', { class: 'card subcard' }, el('h3', { text: 'Разобранные поля запроса' }));
    const kv = el('div', { class: 'kv' });
    keys.forEach((key) => {
      const field = fields[key] || {};
      const chips = [];
      if (field.origin === 'user_fact') chips.push(badge('факт пользователя', 'ok'));
      else if (field.origin === 'assumption') chips.push(badge('предположение анализатора', 'warn'));
      else chips.push(badge('нет данных', 'muted'));
      if (field.confirmed) chips.push(badge('подтверждено', 'ok'));
      kv.append(el('div', { class: 'kv-row' },
        el('span', { class: 'kv-key', text: fieldLabel(key) }),
        el('span', { class: 'kv-val' }, el('span', { text: strValue(field.value) }), ' ', chips)));
    });
    box.append(kv);
    container.append(box);
  }

  function appendDeclinedBox(container, spec) {
    const declined = spec.declined || [];
    if (!declined.length) return;
    container.append(el('div', { class: 'card subcard' },
      el('h3', { text: 'Поля, отмеченные «не знаю»' }),
      el('p', { class: 'chips' }, declined.map((name) => el('span', { class: 'chip chip-plain', text: fieldLabel(name) })))));
  }

  function appendBlockersBox(container, state) {
    const blockers = state.blockers || [];
    if (!blockers.length) return;
    const box = el('div', { class: 'card subcard' }, el('h3', { text: 'Что мешает готовности' }));
    const list = el('ul', { class: 'plain-list' });
    blockers.forEach((blocker) => {
      list.append(el('li', {},
        el('strong', { text: fieldLabel(blocker.field) + ': ' }),
        el('span', { text: blocker.description || '' }),
        blocker.askable === false
          ? el('span', { class: 'muted small', text: ' (уточнить вопросом нельзя — дополните запрос сами)' })
          : null));
    });
    box.append(list);
    container.append(box);
  }

  function renderQuestions(container, state, options) {
    const opts = options || {};
    const questions = state.questions || [];
    const pending = new Map();
    const box = el('div', { class: 'card subcard' },
      el('h3', { text: 'Уточняющие вопросы' }),
      el('p', { class: 'muted small', text: 'Ответьте текстом, выберите вариант или отметьте «Не знаю» — это честнее догадки анализатора.' }));
    const errorSlot = el('div', { class: 'error-box', role: 'alert', hidden: true });
    const list = el('div', { class: 'questions' });

    questions.forEach((question, index) => {
      const fieldId = 'question-input-' + index;
      const hasOptions = Array.isArray(question.options) && question.options.length > 0;
      const control = hasOptions
        ? el('select', { id: fieldId, class: 'input' },
            el('option', { value: '', text: '— выберите вариант —' }),
            question.options.map((option, optionIndex) => el('option', {
              value: option,
              text: (question.option_titles && question.option_titles[optionIndex]) || option,
            })))
        : el('input', { id: fieldId, class: 'input', type: 'text', autocomplete: 'off' });
      const noneNote = el('p', {
        class: 'muted small',
        text: 'Отмечено: «Не знаю» — это поле будет пропущено.',
        hidden: true,
      });
      const card = el('div', { class: 'question-card' });
      const onInput = () => {
        if (control.value.trim() !== '') {
          pending.set(question.question_id, { kind: 'value', value: control.value });
        } else {
          pending.delete(question.question_id);
        }
        card.classList.remove('answered-none');
        noneNote.hidden = true;
      };
      control.addEventListener('input', onInput);
      control.addEventListener('change', onInput);

      const noneBtn = el('button', { class: 'btn btn-ghost btn-small', type: 'button', text: 'Не знаю' });
      noneBtn.addEventListener('click', () => {
        pending.set(question.question_id, { kind: 'none' });
        control.value = '';
        card.classList.add('answered-none');
        noneNote.hidden = false;
      });

      card.append(
        el('label', { for: fieldId },
          el('strong', { text: 'Вопрос ' + (index + 1) + ' из ' + questions.length + '. ' }),
          question.text || ''),
        el('div', { class: 'row-gap' },
          question.required ? badge('Обязательный', 'warn') : badge('Необязательный', 'muted')),
        control,
        question.hint ? el('p', { class: 'field-hint', text: question.hint }) : null,
        el('div', { class: 'question-actions' }, noneBtn),
        noneNote);
      list.append(card);
    });

    const submitBtn = el('button', { class: 'btn btn-primary', type: 'button', text: 'Ответить' });
    submitBtn.addEventListener('click', async () => {
      const missing = questions.filter((question) => !pending.has(question.question_id));
      if (missing.length) {
        errorSlot.hidden = false;
        errorSlot.textContent = 'Ответьте на все вопросы (осталось: ' + missing.length + ') или отметьте «Не знаю».';
        return;
      }
      const answers = {};
      pending.forEach((value, questionId) => {
        answers[questionId] = value.kind === 'none' ? null : value.value;
      });
      submitBtn.disabled = true;
      errorSlot.hidden = true;
      try {
        const updated = await api('api/tasks/' + encodeURIComponent(state.task_id) + '/answers', {
          method: 'POST',
          body: { answers },
        });
        renderTaskState(container, updated, opts);
        if (updated.status === 'ready') {
          showToast('Уточнений больше нет — задача готова к генерации промпта.', 'success');
        }
        container.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      } catch (err) {
        submitBtn.disabled = false;
        errorSlot.hidden = false;
        errorSlot.textContent = err.message;
      }
    });

    box.append(list, errorSlot, submitBtn);
    return box;
  }

  // ============================================================
  // 8. Section "Prompt and experiment"
  // ============================================================

  async function loadTasks() {
    const select = $('#task-select');
    const hint = $('#prompt-task-hint');
    setInlineError($('#prompt-error'), null);
    try {
      const data = await api('api/tasks');
      const tasks = data.tasks || [];
      const previous = appState.currentTaskId;
      select.replaceChildren();
      if (!tasks.length) {
        select.append(el('option', { value: '', text: 'Пока нет задач — создайте задачу в разделе «Новая задача»' }));
        select.disabled = true;
        $('#btn-generate').disabled = true;
        hint.hidden = false;
        hint.textContent = 'Начните с раздела «Новая задача»: опишите запрос, ответьте на уточняющие вопросы и вернитесь сюда.';
        appState.currentTaskId = null;
        updateLaunchState();
        return;
      }
      select.disabled = false;
      $('#btn-generate').disabled = false;
      hint.hidden = true;
      select.append(el('option', { value: '', text: '— выберите задачу —' }));
      tasks.forEach((task) => {
        const label = truncate(task.request_preview || task.task_id, 90)
          + ' · ' + (TASK_STATUS_LABELS[task.status] || task.status)
          + ' · ' + fmtDate(task.created_at);
        select.append(el('option', { value: task.task_id, text: label }));
      });
      const ids = tasks.map((task) => task.task_id);
      if (previous && ids.indexOf(previous) !== -1) {
        select.value = previous;
        onPromptTaskChange();
      } else {
        appState.currentTaskId = null;
        updateLaunchState();
      }
    } catch (err) {
      select.replaceChildren(el('option', { value: '', text: 'Не удалось загрузить задачи' }));
      select.disabled = true;
      $('#btn-generate').disabled = true;
      hint.hidden = false;
      hint.textContent = err.message;
      updateLaunchState();
    }
  }

  function onPromptTaskChange() {
    appState.currentTaskId = $('#task-select').value || null;
    clear($('#prompt-output'));
    clear($('#run-progress'));
    clear($('#run-result'));
    clear($('#budget-preview'));
    clear($('#versions-list'));
    clear($('#compare-result'));
    appState.previewKey = null;
    appState.confirmKey = null;
    appState.pendingConfirm = null;
    resetPromptConfirmUi();
    appState.promptVersionId = null;
    appState.versions = [];
    appState.versionsTaskId = appState.currentTaskId;
    appState.editorDirty = false;
    const editor = $('#version-editor');
    if (editor) editor.value = '';
    updateVersionEditorNote(null);
    $('#confirm-row').hidden = true;
    $('#confirm-paid').checked = false;
    $('#btn-launch').textContent = 'Запустить эксперимент';
    renderVersionExport();
    renderVersionCompareControls();
    const cached = appState.currentTaskId ? appState.generated[appState.currentTaskId] : null;
    if (cached) {
      renderPrompt($('#prompt-output'), cached);
      if (cached.version_id) {
        appState.promptVersionId = cached.version_id;
        if (editor) editor.value = cached.prompt_text || '';
      }
    }
    updateLaunchState();
    if (appState.currentTaskId) {
      refreshPreview();
      loadVersions();
      hydrateTask(appState.currentTaskId);
    }
  }

  // Чтение задачи восстанавливает её сессию на сервере после перезапуска;
  // если у задачи уже есть сохранённый seed-промпт — показываем его.
  async function hydrateTask(taskId) {
    try {
      const state = await api('api/tasks/' + encodeURIComponent(taskId));
      if (appState.currentTaskId !== taskId) return;
      const seed = state && state.seed_prompt;
      if (seed && seed.prompt_text && !appState.generated[taskId]) {
        appState.generated[taskId] = seed;
        renderPrompt($('#prompt-output'), seed);
        if (seed.version_id && !appState.promptVersionId) {
          appState.promptVersionId = seed.version_id;
          const editor = $('#version-editor');
          if (editor) editor.value = seed.prompt_text || '';
          await loadVersions();
        }
        updateLaunchState();
      }
    } catch (err) {
      // Восстановление сессии — best-effort: ошибка покажется при действии.
    }
  }

  function generationMethodLabel(method) {
    if (method === 'template') return 'Шаблонная генерация (офлайн, без моделей)';
    if (method === 'demo') return 'Демо-генерация (данные подменены)';
    if (typeof method === 'string' && method.indexOf('provider:') === 0) {
      return 'Модельная генерация: ' + method.slice('provider:'.length);
    }
    return method ? String(method) : '—';
  }

  function resetPromptConfirmUi() {
    const row = $('#prompt-confirm-row');
    if (row) row.hidden = true;
    const check = $('#prompt-confirm-paid');
    if (check) check.checked = false;
    clear($('#prompt-plan-preview'));
    const btn = $('#btn-generate');
    if (btn) btn.textContent = 'Сгенерировать промпт';
    appState.promptPendingConfirm = null;
  }

  async function updatePromptGeneratorUi() {
    const kind = $('#generator-kind') ? $('#generator-kind').value : 'template';
    const field = $('#prompt-gen-model-field');
    if (field) field.hidden = kind !== 'provider';
    appState.promptPendingConfirm = null;
    const plan = $('#prompt-plan-preview');
    if (plan) clear(plan);
    const row = $('#prompt-confirm-row');
    if (row) row.hidden = true;
    const check = $('#prompt-confirm-paid');
    if (check) check.checked = false;
    const btn = $('#btn-generate');
    if (btn) btn.textContent = 'Сгенерировать промпт';
    if (kind === 'provider') await renderPromptGenModels();
  }

  async function renderPromptGenModels() {
    const select = $('#prompt-gen-model');
    if (!select) return;
    const previous = select.value;
    clear(select);
    select.append(el('option', { value: '', text: 'Загружаем модели подключений…' }));
    const hint = $('#prompt-gen-model-hint');
    if (!appState.liveCallsEnabled) {
      if (hint) hint.textContent = 'Живые вызовы отключены: модельная генерация недоступна, пока облачный режим выключен (запуск без --enable-live). Шаблонная генерация работает без сети.';
    } else if (hint) {
      hint.textContent = 'Модельная генерация — один платный запрос к выбранному провайдеру: при объявленной цене выше нуля потребуется подтвердить план запроса, неизвестная цена блокирует запрос. Ключ в браузер не возвращается.';
    }
    let choices = [];
    try {
      const data = await api('api/launch/choices');
      choices = (data && data.choices) || [];
    } catch (err) {
      clear(select);
      select.append(el('option', { value: '', text: 'Не удалось загрузить модели: ' + err.message }));
      return;
    }
    clear(select);
    select.append(el('option', { value: '', text: '— выберите подключение и модель —' }));
    const realChoices = choices.filter((choice) => !choice.demo);
    realChoices.forEach((choice) => {
      const reason = choiceDisabledReason(choice);
      const option = el('option', { value: choiceValue(choice), text: choiceLabel(choice) });
      if (reason) option.disabled = true;
      select.append(option);
    });
    if (previous) {
      select.value = previous;
    } else {
      // Основная модель, сохранённая через «Сохранить и использовать»,
      // подставляется автоматически — ручное назначение ролей не нужно.
      // Другая модель, тем более платная, автоматически не выбирается.
      const primary = realChoices.find((choice) => choice.is_primary && !choiceDisabledReason(choice));
      if (primary) select.value = choiceValue(primary);
    }
  }

  async function generatePrompt() {
    const taskId = appState.currentTaskId;
    if (!taskId) {
      setInlineError($('#prompt-error'), 'Сначала выберите задачу.');
      return;
    }
    setInlineError($('#prompt-error'), null);
    const kind = $('#generator-kind') ? $('#generator-kind').value : 'template';
    let body = {
      generator: kind,
      allow_not_ready: $('#allow-not-ready').checked,
    };
    if (kind === 'provider') {
      const select = $('#prompt-gen-model');
      const value = select ? select.value : '';
      if (!value) {
        setInlineError($('#prompt-error'), 'Выберите подключение и модель для генерации промпта моделью.');
        return;
      }
      const parts = value.split('|');
      const selection = { connection_id: parts[0] || '', model_id: parts.slice(1).join('|') };
      body.selection = selection;
      const pending = appState.promptPendingConfirm;
      if (pending && pending.taskId === taskId) {
        const check = $('#prompt-confirm-paid');
        if (!check || !check.checked) {
          setInlineError($('#prompt-error'), 'Подтвердите запрос к модели: отметьте галочку подтверждения и нажмите «Подтвердить и сгенерировать».');
          return;
        }
        body = Object.assign({}, pending.body, { confirm_paid: true, confirm_hash: pending.hash });
      }
    }
    renderLoading($('#prompt-output'), 'Генерируем промпт…');
    const genBtn = $('#btn-generate');
    if (genBtn) genBtn.disabled = true;
    try {
      const prompt = await api('api/tasks/' + encodeURIComponent(taskId) + '/prompt', {
        method: 'POST',
        body,
      });
      const usedKind = kind;
      resetPromptConfirmUi();
      appState.generated[taskId] = prompt;
      renderPrompt($('#prompt-output'), prompt);
      if (prompt.version_id) {
        appState.promptVersionId = prompt.version_id;
        appState.editorDirty = false;
        const editor = $('#version-editor');
        if (editor) editor.value = prompt.prompt_text || '';
        updateVersionEditorNote({
          version_id: prompt.version_id,
          version_number: prompt.version_number,
          source: usedKind === 'provider' ? 'model' : 'template',
        });
        showToast('Промпт создан: сохранена версия №' + (prompt.version_number || '—') + ' (выбрана для запуска).', 'info');
        loadVersions();
      }
      updateLaunchState();
      if (prompt.ready === false) {
        showToast('Промпт создан, но задача не готова: результат помечен предупреждениями.', 'info');
      }
    } catch (err) {
      if ((err.status === 403 || err.status === 409) && err.data && err.data.planned && kind === 'provider') {
        const planned = err.data.planned;
        appState.promptPendingConfirm = { hash: planned.hash, body, taskId };
        renderPlan($('#prompt-plan-preview'), planned, { title: 'План запроса к модели — подтвердите его перед генерацией' });
        const row = $('#prompt-confirm-row');
        if (row) row.hidden = false;
        const check = $('#prompt-confirm-paid');
        if (check) check.checked = false;
        if (genBtn) genBtn.textContent = 'Подтвердить и сгенерировать';
        setInlineError($('#prompt-error'), err.message);
        clear($('#prompt-output'));
      } else {
        setInlineError($('#prompt-error'), err.message);
        clear($('#prompt-output'));
      }
      updateLaunchState();
    } finally {
      if (genBtn) genBtn.disabled = false;
    }
  }

  function renderPrompt(container, prompt) {
    clear(container);
    const wrap = el('div', { class: 'prompt-result' });
    wrap.append(el('p', { class: 'muted small', text: 'Метод: ' + generationMethodLabel(prompt.generation_method)
      + (prompt.version_number ? ' · сохранено как версия №' + prompt.version_number : '') }));
    if (prompt.ready === false) {
      wrap.append(warnBox('Промпт создан для неготовой задачи (явное решение пользователя): данных может не хватать.'));
    }
    const warnings = prompt.warnings || [];
    if (warnings.length) {
      wrap.append(el('div', { class: 'warn-box' },
        el('strong', { text: 'Предупреждения:' }),
        el('ul', { class: 'plain-list' }, warnings.map((warning) => el('li', { text: warning })))));
    }

    wrap.append(el('h4', { text: 'Исходный (seed) промпт' }));
    wrap.append(codeBlock(prompt.prompt_text));
    wrap.append(el('div', { class: 'row-gap' },
      el('button', {
        class: 'btn btn-ghost btn-small',
        type: 'button',
        text: 'Скопировать промпт',
        onclick: () => copyToClipboard(prompt.prompt_text),
      })));

    const parts = prompt.parts || [];
    if (parts.length) {
      wrap.append(el('h4', { text: 'Части промпта (' + parts.length + ')' }));
      parts.forEach((part) => {
        wrap.append(el('details', { class: 'part-card' },
          el('summary', {},
            el('strong', { text: part.title || 'Часть' }), ' ',
            badge(ARTIFACT_LABELS[part.artifact_kind] || part.artifact_kind || '', 'muted')),
          codeBlock(part.text)));
      });
    }

    const meta = el('div', { class: 'kv' });
    meta.append(kvRow('Цель', prompt.goal));
    if (Array.isArray(prompt.constraints) && prompt.constraints.length) {
      meta.append(kvRow('Ограничения', el('ul', { class: 'plain-list' },
        prompt.constraints.map((constraint) => el('li', { text: constraint })))));
    }
    if (prompt.output_format) meta.append(kvRow('Формат результата', prompt.output_format));
    if (prompt.output_language) meta.append(kvRow('Язык результата', prompt.output_language));
    wrap.append(el('h4', { text: 'Данные, использованные при генерации' }), meta);

    const usedFacts = prompt.used_facts || [];
    const usedAssumptions = prompt.used_assumptions || [];
    if (usedFacts.length || usedAssumptions.length) {
      const chipsRow = el('p', { class: 'chips' });
      usedFacts.forEach((name) => chipsRow.append(el('span', { class: 'chip', text: fieldLabel(name) })));
      usedAssumptions.forEach((assumption) => chipsRow.append(el('span', {
        class: 'chip chip-warn',
        text: fieldLabel(assumption.field) + ': ' + strValue(assumption.value) + ' (предположение анализатора)',
      })));
      wrap.append(el('p', { class: 'muted small', text: 'Использованные факты и предположения:' }), chipsRow);
    }

    container.append(wrap);
  }

  function renderModes(container) {
    clear(container);
    MODES.forEach((mode) => {
      const radioId = 'mode-' + mode.id.toLowerCase();
      const card = el('div', { class: 'mode-card' + (mode.id === appState.mode ? ' selected' : '') },
        el('div', { class: 'field-check' },
          el('input', {
            type: 'radio',
            name: 'experiment-mode',
            id: radioId,
            value: mode.id,
            checked: mode.id === appState.mode,
          }),
          el('label', { for: radioId }, el('strong', { text: mode.title }))),
        el('p', { class: 'muted small', text: mode.description }));
      const input = card.querySelector('input[type="radio"]');
      input.addEventListener('change', () => {
        appState.mode = mode.id;
        onModeChanged();
      });
      container.append(card);
    });
  }

  function onModeChanged() {
    renderModes($('#modes-list'));
    clear($('#budget-preview'));
    appState.previewKey = null;
    appState.confirmKey = null;
    appState.pendingConfirm = null;
    $('#confirm-row').hidden = true;
    $('#confirm-paid').checked = false;
    $('#btn-launch').textContent = 'Запустить эксперимент';
    renderLaunchRoles();
    updateLaunchState();
    if (appState.currentTaskId) refreshPreview();
  }

  async function refreshPreview() {
    const container = $('#budget-preview');
    const taskId = appState.currentTaskId;
    const mode = appState.mode || 'QUICK';
    if (!taskId) {
      clear(container);
      container.append(el('p', { class: 'muted small', text: 'Выберите задачу, чтобы увидеть предварительную оценку бюджета.' }));
      updateLaunchState();
      return;
    }
    renderLoading(container, 'Считаем предварительную оценку бюджета…');
    try {
      const data = await api('api/budget-preview?task_id=' + encodeURIComponent(taskId) + '&mode=' + encodeURIComponent(mode));
      renderPreview(container, data.planned);
      appState.previewKey = taskId + '|' + mode;
    } catch (err) {
      clear(container);
      container.append(errorBox(err.message));
      appState.previewKey = null;
    }
    updateLaunchState();
  }

  function renderPreview(container, planned) {
    clear(container);
    if (!planned || typeof planned !== 'object') {
      container.append(el('p', { class: 'muted small', text: 'Оценка бюджета недоступна.' }));
      return;
    }
    const wrap = el('div', { class: 'preview-box' });

    const models = Array.isArray(planned.models) ? planned.models : [];
    if (models.length) {
      wrap.append(el('div', { class: 'table-wrap' }, el('table', { class: 'data-table' },
        el('thead', {}, el('tr', {},
          el('th', { scope: 'col', text: 'Роль' }),
          el('th', { scope: 'col', text: 'Подключение' }),
          el('th', { scope: 'col', text: 'Model ID' }),
          el('th', { scope: 'col', text: 'Цена входа, $ за 1 млн' }),
          el('th', { scope: 'col', text: 'Цена выхода, $ за 1 млн' }),
          el('th', { scope: 'col', text: 'Статус цены' }))),
        el('tbody', {}, models.map((model) => el('tr', {},
          el('td', { text: ROLE_LABELS[model.role] || model.role || '—' }),
          el('td', { text: model.connection || '—' }),
          el('td', { class: 'mono', text: model.model || '—' }),
          el('td', { text: model.price_input_per_1m === null || model.price_input_per_1m === undefined ? 'цена неизвестна' : fmtUsd(model.price_input_per_1m) }),
          el('td', { text: model.price_output_per_1m === null || model.price_output_per_1m === undefined ? 'цена неизвестна' : fmtUsd(model.price_output_per_1m) }),
          el('td', { text: model.price_state === 'declared' ? 'заявленная цена (не подтверждена биллингом)' : 'цена неизвестна' })))))));
    } else {
      wrap.append(el('p', { class: 'muted small', text: 'Модели для этого режима не указаны.' }));
    }

    const limits = planned.limits;
    if (limits && typeof limits === 'object' && !Array.isArray(limits)) {
      const entries = Object.entries(limits);
      if (entries.length) {
        wrap.append(el('h4', { text: 'Лимиты' }),
          el('div', { class: 'kv' }, entries.map((entry) => kvRow(keyLabel(entry[0]), entry[1]))));
      }
    }

    wrap.append(el('p', { class: 'muted' },
      'Оценка стоимости: ',
      planned.estimate_usd === null || planned.estimate_usd === undefined
        ? 'заранее неизвестна'
        : fmtUsd(planned.estimate_usd)));

    if (planned.note) {
      wrap.append(el('p', { class: 'claim-note' }, el('strong', { text: 'Важно. ' }), planned.note));
    }
    container.append(wrap);
  }

  function planPriceText(item) {
    if (item.price_state === 'declared') {
      const input = item.price_input === null || item.price_input === undefined ? 'неизвестна' : fmtUsd(item.price_input);
      const output = item.price_output === null || item.price_output === undefined ? 'неизвестна' : fmtUsd(item.price_output);
      return 'заявленная цена (не подтверждена биллингом): вход ' + input + ', выход ' + output + ' за 1 млн';
    }
    return 'цена неизвестна';
  }

  // План запуска (снимок planned из 403/409 или GET /api/budget-preview):
  // роли с подключением/моделью/ценой, бюджет, заметки и хеш подтверждения.
  function renderPlan(container, planned, options) {
    const opts = options || {};
    clear(container);
    if (!planned || typeof planned !== 'object') {
      container.append(el('p', { class: 'muted small', text: 'План запуска недоступен.' }));
      return;
    }
    const wrap = el('div', { class: 'preview-box' });
    wrap.append(el('h4', { text: opts.title || 'План запуска' }));
    const roles = Array.isArray(planned.roles) ? planned.roles : [];
    if (roles.length) {
      const table = el('table', { class: 'data-table' },
        el('thead', {}, el('tr', {},
          el('th', { scope: 'col', text: 'Роль' }),
          el('th', { scope: 'col', text: 'Подключение' }),
          el('th', { scope: 'col', text: 'Model ID' }),
          el('th', { scope: 'col', text: 'Цена' }),
          el('th', { scope: 'col', text: 'Состояние' }))),
        el('tbody', {}, roles.map((item) => el('tr', {},
          el('td', { text: ROLE_LABELS[item.role] || item.role || '—' }),
          el('td', { text: (item.connection_name || item.connection_id || '—') + (item.demo ? ' · ДЕМО' : '') }),
          el('td', { class: 'mono', text: item.model_id || '—' }),
          el('td', { text: planPriceText(item) }),
          el('td', { text: item.enabled === false ? 'отключено' : 'включено' })))));
      wrap.append(el('div', { class: 'table-wrap' }, table));
    } else {
      wrap.append(el('p', { class: 'muted small', text: 'Модели для этого запуска не требуются (режим без вызовов моделей).' }));
    }
    const budget = planned.budget && typeof planned.budget === 'object' ? planned.budget : {};
    const budgetEntries = Object.entries(budget).filter((entry) => entry[1] !== null && entry[1] !== undefined);
    if (budgetEntries.length) {
      wrap.append(el('h4', { text: 'Бюджет' }),
        el('div', { class: 'kv' }, budgetEntries.map((entry) => kvRow(keyLabel(entry[0]), entry[1]))));
    }
    const notes = Array.isArray(planned.notes) ? planned.notes : [];
    if (notes.length) {
      wrap.append(el('h4', { text: 'Важно' }),
        el('ul', { class: 'plain-list' }, notes.map((note) => el('li', { text: note }))));
    }
    if (planned.hash) {
      wrap.append(el('p', { class: 'muted small mono break-all', text: 'Хеш подтверждения: ' + planned.hash }));
    }
    container.append(wrap);
  }

  function updateLaunchState() {
    const launchBtn = $('#btn-launch');
    const hint = $('#launch-hint');
    if (!launchBtn || !hint) return;
    const taskId = appState.currentTaskId;
    const mode = appState.mode || 'QUICK';
    const roles = ROLES_BY_MODE[mode] || [];
    const busy = appState.pollRunId !== null;
    const hasSeed = Boolean(taskId && (appState.generated[taskId] || appState.promptVersionId));
    const previewReady = appState.previewKey === taskId + '|' + mode;
    // Живые вызовы не нужны режиму QUICK: он не вызывает модели.
    const liveOff = !appState.demoMode && !appState.liveCallsEnabled && roles.length > 0;
    const missing = roles.length ? missingRoles() : [];
    const needsSelection = !appState.demoMode && roles.length > 0 && missing.length > 0;
    const pending = appState.pendingConfirm;
    const confirmNeeded = Boolean(
      (pending && pending.taskId === taskId && pending.mode === mode && !$('#confirm-paid').checked)
      || (!pending && appState.confirmKey === taskId + '|' + mode && !$('#confirm-paid').checked)
    );
    let reason = '';
    if (busy) {
      reason = 'Эксперимент выполняется — дождитесь завершения или нажмите «Остановить».';
    } else if (!taskId) {
      reason = 'Выберите задачу выше.';
    } else if (!hasSeed) {
      reason = 'Сначала сгенерируйте промпт: он станет исходным (seed) для эксперимента.';
    } else if (!appState.promptVersionId) {
      reason = 'Выберите версию промпта в блоке «Версии промпта»: запуск использует выбранную версию.';
    } else if (liveOff) {
      reason = 'Живые вызовы отключены: облачный режим не включён, запуск на реальных моделях недоступен. Доступен деморежим.';
    } else if (needsSelection) {
      reason = 'Выберите модели для ролей: ' + missing.map((role) => ROLE_LABELS[role] || role).join(', ') + '.';
    } else if (!previewReady) {
      reason = 'Покажите оценку бюджета перед запуском.';
    } else if (confirmNeeded) {
      reason = 'Подтвердите запуск: отметьте галочку «Подтверждаю запуск» и нажмите «Подтвердить и запустить».';
    }
    launchBtn.disabled = Boolean(reason);
    hint.textContent = reason || 'Готово к запуску. Помните: гарантированного жёсткого лимита нет.';
  }

  async function launchRun() {
    const taskId = appState.currentTaskId;
    const mode = appState.mode || 'QUICK';
    const errorSlot = $('#prompt-error');
    setInlineError(errorSlot, null);
    if (!taskId) {
      setInlineError(errorSlot, 'Сначала выберите задачу.');
      return;
    }
    if (!appState.promptVersionId) {
      setInlineError(errorSlot, 'Выберите версию промпта: запуск использует выбранную версию.');
      return;
    }
    const baseBody = {
      task_id: taskId,
      mode,
      budget: {},
      prompt_version_id: appState.promptVersionId,
      // Для QUICK модели не нужны: selection пустой.
      selection: mode === 'QUICK' ? {} : collectLaunchSelection(),
    };
    let body = baseBody;
    const pending = appState.pendingConfirm;
    const confirmed = Boolean(
      pending && pending.taskId === taskId && pending.mode === mode
      && pending.hash && $('#confirm-paid').checked
    );
    if (confirmed) {
      body = Object.assign({}, pending.body || baseBody, {
        confirm_paid: true,
        confirm_hash: pending.hash,
      });
    }
    const launchBtn = $('#btn-launch');
    if (launchBtn) launchBtn.disabled = true;
    try {
      const data = await api('api/runs', { method: 'POST', body });
      appState.pendingConfirm = null;
      appState.confirmKey = null;
      $('#confirm-row').hidden = true;
      $('#confirm-paid').checked = false;
      $('#btn-launch').textContent = 'Запустить эксперимент';
      clear($('#run-progress'));
      clear($('#run-result'));
      appState.activeRun = { run_id: data.run_id, status: 'queued' };
      startPolling(data.run_id);
      showToast('Эксперимент запущен.', 'info');
    } catch (err) {
      if ((err.status === 403 || err.status === 409) && err.data && err.data.planned) {
        // Подтверждение плана: показываем снимок planned и запоминаем хеш.
        const planned = err.data.planned;
        appState.pendingConfirm = {
          hash: planned.hash,
          body: baseBody,
          taskId,
          mode,
        };
        appState.confirmKey = taskId + '|' + mode;
        appState.previewKey = taskId + '|' + mode;
        renderPlan($('#budget-preview'), planned, { title: 'План запуска — подтвердите его перед стартом' });
        $('#confirm-row').hidden = false;
        $('#confirm-paid').checked = false;
        $('#btn-launch').textContent = 'Подтвердить и запустить';
        setInlineError(errorSlot, err.message);
      } else {
        setInlineError(errorSlot, err.message);
        if (err.status === 409) {
          try {
            applyAppState(await api('api/state'));
          } catch (stateErr) {
            // state refresh is best-effort
          }
        }
      }
      updateLaunchState();
    }
  }

  function startPolling(runId) {
    stopPollingTimer();
    appState.pollRunId = runId;
    $('#active-run-note').hidden = true;
    $('#btn-stop').disabled = false;
    updateLaunchState();
    pollTick(runId);
  }

  function stopPollingTimer() {
    if (appState.pollTimer !== null) {
      window.clearTimeout(appState.pollTimer);
      appState.pollTimer = null;
    }
  }

  async function pollTick(runId) {
    if (appState.pollRunId !== runId) return;
    try {
      const run = await api('api/runs/' + encodeURIComponent(runId));
      if (appState.pollRunId !== runId) return;
      if (run.status === 'queued' || run.status === 'running') {
        appState.activeRun = { run_id: runId, status: run.status };
        renderRunProgress(run);
        appState.pollTimer = window.setTimeout(() => pollTick(runId), POLL_INTERVAL_MS);
        return;
      }
      appState.pollRunId = null;
      appState.pollTimer = null;
      clear($('#run-progress'));
      renderRunResult($('#run-result'), run);
      $('#btn-stop').disabled = true;
      updateLaunchState();
      try {
        applyAppState(await api('api/state'));
      } catch (err) {
        appState.activeRun = null;
      }
      showToast('Эксперимент завершён. Статус: ' + (RUN_STATUS[run.status] ? RUN_STATUS[run.status].text.toLowerCase() : run.status) + '.', 'info');
    } catch (err) {
      if (appState.pollRunId !== runId) return;
      appState.pollRunId = null;
      appState.pollTimer = null;
      $('#btn-stop').disabled = true;
      updateLaunchState();
      setInlineError($('#prompt-error'), 'Опрос статуса прерван: ' + err.message);
    }
  }

  function renderRunProgress(run) {
    const box = $('#run-progress');
    clear(box);
    const candidates = run.candidates || [];
    box.append(el('div', { class: 'row-gap' },
      el('span', { class: 'spinner', 'aria-hidden': 'true' }),
      el('strong', { text: 'Статус: ' + (RUN_STATUS[run.status] ? RUN_STATUS[run.status].text : run.status) }),
      badge('Режим ' + (run.mode || '—'), 'muted'),
      run.demo ? badge('ДЕМО', 'demo') : null,
      candidates.length ? el('span', { class: 'muted', text: 'Кандидатов: ' + candidates.length }) : null));
    box.append(el('p', { class: 'muted small', text: 'Статус обновляется примерно раз в секунду. Остановку можно запросить в любой момент — она сработает между вызовами модели.' }));
  }

  async function stopRun() {
    const runId = appState.pollRunId;
    if (!runId) return;
    try {
      await api('api/runs/' + encodeURIComponent(runId) + '/stop', { method: 'POST' });
      showToast('Сигнал остановки отправлен. Эксперимент завершится между вызовами модели — ждём финальный статус.', 'info');
    } catch (err) {
      showToast(err.message, 'error');
    }
  }

  function chainStepKind(state) {
    if (state === 'done') return 'ok';
    if (state === 'failed') return 'err';
    if (state === 'running') return 'info';
    if (state === 'stopped' || state === 'skipped') return 'warn';
    return 'muted';
  }

  // Шаги цепочки в результате запуска (общий рендер для «Выполнения
  // цепочки» и для истории/результата запуска).
  function renderChainResultSteps(container, chain) {
    const steps = Array.isArray(chain.steps) ? chain.steps : [];
    if (!steps.length) {
      container.append(el('p', { class: 'muted small', text: 'Шаги цепочки пока не зафиксированы.' }));
      return;
    }
    const list = el('ul', { class: 'item-list' });
    steps.forEach((step, index) => {
      const stateLabel = CHAIN_STATUS_LABELS[step.state] || step.state || '—';
      const item = el('li', { class: 'item-card chain-step' });
      item.append(el('div', { class: 'row-gap' },
        el('strong', { text: 'Шаг ' + (index + 1) + ': ' + (step.title || step.step_id || 'без названия') }),
        badge(stateLabel, chainStepKind(step.state)),
        step.calls !== undefined && step.calls !== null
          ? el('span', { class: 'muted small', text: 'вызовов: ' + step.calls })
          : null));
      if (step.goal) item.append(el('p', { class: 'muted small', text: 'Цель: ' + step.goal }));
      if (step.error) item.append(errorBox('Ошибка шага: ' + step.error));
      if (step.result_text) {
        item.append(el('details', { class: 'part-card' },
          el('summary', {}, el('strong', { text: 'Результат шага' })),
          codeBlock(step.result_text)));
      }
      if (step.cost_note) item.append(el('p', { class: 'muted small', text: step.cost_note }));
      list.append(item);
    });
    container.append(list);
  }

  function renderChainSummary(container, run) {
    const chain = run.chain;
    if (!chain || typeof chain !== 'object') return;
    const box = el('div', { class: 'chain-result' });
    box.append(el('h4', { text: 'Шаги цепочки' }),
      el('p', { class: 'muted small', text: 'Статус цепочки: ' + (chain.status || '—') }));
    if (chain.note) box.append(el('p', { class: 'claim-note', text: chain.note }));
    if (chain.error) box.append(errorBox('Ошибка цепочки: ' + chain.error));
    if (chain.calls_used !== undefined && chain.calls_used !== null) {
      box.append(el('p', { class: 'muted small', text: 'Использовано вызовов: ' + chain.calls_used }));
    }
    const stepsBox = el('div', {});
    renderChainResultSteps(stepsBox, chain);
    box.append(stepsBox);
    if (chain.cost_summary) {
      box.append(el('h4', { text: 'Расходы цепочки' }), renderValue(chain.cost_summary));
    }
    container.append(box);
  }

  function renderRunResult(container, run) {
    clear(container);
    const wrap = el('div', { class: 'card run-result' });
    wrap.append(el('div', { class: 'task-head' },
      el('h3', { text: 'Итог эксперимента' }),
      runStatusBadge(run),
      badge('Режим ' + (run.mode || '—'), 'muted'),
      run.demo ? badge('ДЕМО', 'demo') : null));

    if (run.error) wrap.append(errorBox('Ошибка: ' + run.error));
    if (run.status === 'unsupported') {
      wrap.append(warnBox('Этот тип задачи не поддерживается экспериментами этой сборки (например, генерация изображений, видео или аудио). Провайдеры не вызывались.'));
    }

    if (run.claim_note) {
      wrap.append(el('div', { class: 'claim-note' },
        el('strong', { text: 'Честное заявление о результате. ' }),
        run.claim_note));
    }

    renderChainSummary(wrap, run);

    if (run.best_prompt_text) {
      wrap.append(el('h4', { text: 'Лучший промпт' }));
      wrap.append(codeBlock(run.best_prompt_text));
      wrap.append(el('div', { class: 'row-gap' },
        el('button', {
          class: 'btn btn-ghost btn-small',
          type: 'button',
          text: 'Скопировать',
          onclick: () => copyToClipboard(run.best_prompt_text),
        })));
    } else {
      wrap.append(el('p', { class: 'muted', text: 'Отдельный лучший промпт не сформирован — для режима QUICK это ожидаемо: возвращается исходный промпт.' }));
    }

    if (run.seed_prompt_text) {
      wrap.append(el('details', { class: 'part-card' },
        el('summary', {}, el('strong', { text: 'Исходный (seed) промпт' })),
        codeBlock(run.seed_prompt_text)));
    }

    const candidates = run.candidates || [];
    wrap.append(el('h4', { text: 'Версии промпта (кандидаты): ' + candidates.length }));
    if (candidates.length) {
      const list = el('div', { class: 'candidates' });
      candidates.forEach((candidate) => {
        list.append(el('details', { class: 'candidate-card' },
          el('summary', {},
            el('strong', { text: 'Итерация ' + (candidate.iteration === undefined ? '—' : candidate.iteration) }), ' ',
            badge(CANDIDATE_SOURCE[candidate.source] || candidate.source || '—', 'muted'), ' ',
            el('span', { class: 'muted', text: 'Оценка: ' + (candidate.score === undefined || candidate.score === null ? '—' : fmtNum(candidate.score)) })),
          codeBlock(candidate.text)));
      });
      wrap.append(list);
    } else {
      wrap.append(el('p', { class: 'muted', text: 'Кандидаты не зафиксированы.' }));
    }

    const criteria = run.criteria || [];
    if (criteria.length) {
      wrap.append(el('h4', { text: 'Критерии оценки' }));
      wrap.append(renderObjectTable(criteria));
    }

    const evaluations = run.evaluations || [];
    if (evaluations.length) {
      wrap.append(el('h4', { text: 'Оценки (прозрачно, по критериям)' }));
      wrap.append(renderValue(evaluations));
    }

    if (run.comparison) {
      wrap.append(el('h4', { text: 'Сравнение: исходный против оптимизированного' }));
      wrap.append(renderValue(run.comparison));
    }

    const cost = run.cost || {};
    const costParts = [];
    if (cost.total_cost_usd !== undefined) {
      costParts.push('стоимость: ' + (cost.total_cost_usd === null ? 'неизвестна' : fmtUsd(cost.total_cost_usd)));
    }
    if (cost.calls !== undefined) costParts.push('вызовов: ' + (cost.calls === null ? '—' : cost.calls));
    if (cost.attempts !== undefined) costParts.push('попыток: ' + (cost.attempts === null ? '—' : cost.attempts));
    if (cost.reserved_cost_usd) costParts.push('зарезервировано: ' + fmtUsd(cost.reserved_cost_usd));
    wrap.append(el('h4', { text: 'Расходы' }));
    wrap.append(el('p', { class: 'muted small', text: 'Расходы: ' + (costParts.join(' · ') || 'нет данных') + '.' }));
    if (cost.has_unknown_cost) {
      wrap.append(warnBox('Есть вызовы с неизвестной ценой: итоговая стоимость может быть неточной. Бесплатность запуска не гарантируется.'));
    }

    wrap.append(el('h4', { text: 'Экспорт результата' }));
    const exportRow = el('div', { class: 'row-gap' });
    [['md', 'Скачать Markdown'], ['json', 'Скачать JSON'], ['txt', 'Скачать TXT']].forEach((pair) => {
      exportRow.append(el('a', {
        class: 'btn btn-ghost btn-small',
        href: 'api/runs/' + encodeURIComponent(run.run_id) + '/export?format=' + pair[0],
        download: '',
      }, pair[1]));
    });
    wrap.append(exportRow);

    container.append(wrap);
  }

  // ============================================================
  // 9. Section "History"
  // ============================================================

  async function loadHistory() {
    renderLoading($('#history-tasks'), 'Загружаем задачи…');
    renderLoading($('#history-runs'), 'Загружаем запуски…');
    try {
      const tasksData = await api('api/tasks');
      const runsData = await api('api/runs');
      appState.historyTasks = tasksData.tasks || [];
      appState.historyRuns = runsData.runs || [];
      renderHistoryTasks();
      rebuildHistoryFilter();
      renderHistoryRuns();
    } catch (err) {
      clear($('#history-tasks'));
      $('#history-tasks').append(errorBox(err.message));
      clear($('#history-runs'));
      $('#history-runs').append(errorBox(err.message));
    }
  }

  // Continuable tasks are marked honestly: a task with a saved session can
  // be continued, an old snapshot only shows its stored data.
  function renderHistoryTasks() {
    const box = $('#history-tasks');
    clear(box);
    const tasks = appState.historyTasks || [];
    if (!tasks.length) {
      box.append(emptyState('Пока нет задач. Создайте первую в разделе «Новая задача».'));
      return;
    }
    const list = el('ul', { class: 'item-list' });
    tasks.forEach((task) => {
      const card = el('li', { class: 'item-card' });
      card.append(el('div', { class: 'row-gap' },
        badge(TASK_STATUS_LABELS[task.status] || task.status, TASK_STATUS_KIND[task.status] || 'muted'),
        el('span', { class: 'muted small', text: fmtDate(task.created_at) })),
        el('p', { class: 'item-text', text: truncate(task.request_preview || '(текст запроса недоступен)', 160) }));
      const actions = el('div', { class: 'row-gap' });
      const openBtn = el('button', {
        class: 'btn btn-ghost btn-small',
        type: 'button',
        text: 'Открыть задачу',
        onclick: () => openHistoryTask(task.task_id),
      });
      actions.append(openBtn);
      card.append(actions);
      // The continuation mark is filled in after the session check (async):
      // restorable=false means a view-only snapshot, never «можно продолжить».
      api('api/tasks/' + encodeURIComponent(task.task_id) + '/session')
        .then((data) => {
          const restorable = Boolean(data && data.restorable !== false);
          const mark = restorable
            ? el('span', { class: 'chip chip-ok', text: 'можно продолжить' })
            : el('span', { class: 'chip chip-plain', text: 'только просмотр' });
          card.prepend(mark);
        })
        .catch(() => {
          const mark = el('span', { class: 'chip chip-plain', text: 'только просмотр' });
          card.prepend(mark);
        });
      list.append(card);
    });
    box.append(list);
  }

  function rebuildHistoryFilter() {
    const filter = $('#history-task-filter');
    const current = filter.value || '';
    filter.replaceChildren(el('option', { value: '', text: 'Все задачи' }));
    (appState.historyTasks || []).forEach((task) => {
      filter.append(el('option', {
        value: task.task_id,
        text: truncate(task.request_preview || task.task_id, 60),
      }));
    });
    filter.value = current;
  }

  function renderHistoryRuns() {
    const box = $('#history-runs');
    clear(box);
    const filter = $('#history-task-filter').value || '';
    const runs = (appState.historyRuns || []).filter((run) => !filter || run.task_id === filter);
    if (!runs.length) {
      box.append(emptyState(filter ? 'Для этой задачи запусков пока нет.' : 'Пока нет запусков экспериментов.'));
      return;
    }
    const list = el('ul', { class: 'item-list' });
    runs.forEach((run) => {
      const isChain = (run.mode || '') === 'CHAIN';
      const actions = el('div', { class: 'row-gap' });
      actions.append(el('button', {
        class: 'btn btn-ghost btn-small',
        type: 'button',
        text: isChain ? 'Открыть шаги и результат' : 'Открыть результат',
        onclick: () => openHistoryRun(run.run_id),
      }));
      if (!isChain) {
        actions.append(el('button', {
          class: 'btn btn-ghost btn-small',
          type: 'button',
          text: 'Повторить запуск',
          onclick: () => rerunRun(run.run_id),
        }));
      }
      list.append(el('li', { class: 'item-card' },
        el('div', { class: 'row-gap' },
          runStatusBadge(run),
          isChain ? badge('цепочка', 'muted') : null,
          badge('Режим ' + (run.mode || '—'), 'muted'),
          run.demo ? badge('ДЕМО', 'demo') : null,
          el('span', { class: 'muted small', text: fmtDate(run.created_at) })),
        actions));
    });
    box.append(list);
  }

  async function openHistoryTask(taskId) {
    const box = $('#history-details');
    renderLoading(box, 'Загружаем задачу…');
    try {
      const state = await api('api/tasks/' + encodeURIComponent(taskId));
      // Живая восстановленная сессия: вопросы и продолжение работают прямо
      // здесь; снимок без сессии — честное «только просмотр».
      renderTaskState(box, state, { questions: true, readyButton: false, hideButton: true });
      box.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    } catch (err) {
      clear(box);
      box.append(errorBox(err.message));
    }
  }

  async function openHistoryRun(runId) {
    const box = $('#history-details');
    renderLoading(box, 'Загружаем результат запуска…');
    try {
      const run = await api('api/runs/' + encodeURIComponent(runId));
      renderRunResult(box, run);
      box.append(el('div', { class: 'row-gap' },
        (run.mode || '') !== 'CHAIN'
          ? el('button', {
            class: 'btn btn-ghost btn-small', type: 'button', text: 'Повторить запуск',
            onclick: () => rerunRun(runId),
          })
          : null,
        el('button', { class: 'btn btn-ghost btn-small', type: 'button', text: 'Скрыть', onclick: () => clear(box) })));
      box.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    } catch (err) {
      clear(box);
      box.append(errorBox(err.message));
    }
  }

  // Повторный запуск: создаёт НОВЫЙ запуск, старый не меняется.
  async function rerunRun(runId, confirmHash) {
    const box = $('#history-details');
    const body = {};
    if (confirmHash) {
      body.confirm_paid = true;
      body.confirm_hash = confirmHash;
    }
    try {
      const data = await api('api/runs/' + encodeURIComponent(runId) + '/rerun', { method: 'POST', body });
      showToast('Повторный запуск создан: новый run_id ' + data.run_id + '.', 'info');
      appState.activeRun = { run_id: data.run_id, status: 'queued' };
      renderActiveRunNote();
      startPolling(data.run_id);
      loadHistory();
    } catch (err) {
      if ((err.status === 403 || err.status === 409) && err.data && err.data.planned) {
        renderRerunConfirm(box, runId, err.data.planned, err.message);
      } else {
        showToast(err.message, 'error');
        box.append(errorBox(err.message));
      }
    }
  }

  function renderRerunConfirm(container, runId, planned, message) {
    clear(container);
    container.append(el('h3', { text: 'Повторный запуск требует подтверждения' }));
    if (message) container.append(el('p', { text: message }));
    const planBox = el('div', {});
    renderPlan(planBox, planned, { title: 'План повторного запуска' });
    container.append(planBox);
    const checkId = 'history-confirm-paid';
    const check = el('input', { type: 'checkbox', id: checkId });
    const confirmBtn = el('button', {
      class: 'btn btn-primary btn-small',
      type: 'button',
      text: 'Подтвердить и повторить запуск',
      disabled: true,
      onclick: () => rerunRun(runId, planned.hash),
    });
    check.addEventListener('change', () => { confirmBtn.disabled = !check.checked; });
    container.append(el('div', { class: 'field-check confirm-row' },
      check,
      el('label', { for: checkId, text: 'Подтверждаю запуск: на подключениях с платными или неизвестными ценами расход средств возможен' })));
    container.append(el('div', { class: 'row-gap' },
      confirmBtn,
      el('button', { class: 'btn btn-ghost btn-small', type: 'button', text: 'Отмена', onclick: () => clear(container) })));
  }

  // ============================================================
  // 10. Section "AI providers and models"
  // ============================================================

  async function loadProvidersSection(options) {
    const opts = options || {};
    renderLoading($('#providers-catalog'), 'Загружаем каталог провайдеров…');
    renderLoading($('#connections-list'), 'Загружаем подключения…');
    // Состояние (live_calls_enabled) перечитывается при каждом открытии
    // раздела: страница, открытая до перезапуска сервера, больше не держит
    // устаревший false и не блокирует кнопки.
    if (opts.refreshState !== false) {
      await refreshAppState();
    } else {
      updateProvidersLiveNote();
    }
    updateConnectionTestLiveState();
    try {
      const providersData = await api('api/providers');
      const connectionsData = await api('api/connections');
      const providers = providersData.providers || [];
      appState.providers = {};
      providers.forEach((provider) => { appState.providers[provider.name] = provider; });
      populateProviderSelect(providers);
      renderCatalog($('#providers-catalog'), providers);
      renderConnections($('#connections-list'), connectionsData.connections || []);
    } catch (err) {
      clear($('#providers-catalog'));
      $('#providers-catalog').append(errorBox(err.message));
      clear($('#connections-list'));
      $('#connections-list').append(errorBox(err.message));
    }
  }

  async function refreshAppState() {
    try {
      const state = await api('api/state');
      applyAppState(state);
      return state;
    } catch (err) {
      showToast('Не удалось обновить состояние: ' + err.message, 'error');
      return null;
    }
  }

  async function refreshProvidersState() {
    const state = await refreshAppState();
    if (state) showToast('Состояние сервера обновлено.', 'success');
    await loadProvidersSection({ refreshState: false });
  }

  function isLiveGateError(message) {
    const text = String(message || '');
    return text.indexOf('Живые вызовы отключены') !== -1
      || text.indexOf('облачный режим') !== -1;
  }

  function updateConnectionTestLiveState() {
    const reason = $('#connection-live-reason');
    const button = $('#btn-test-connection');
    if (button) button.disabled = !appState.liveCallsEnabled;
    if (!reason) return;
    if (appState.liveCallsEnabled) {
      reason.hidden = true;
      reason.textContent = '';
      return;
    }
    reason.hidden = false;
    reason.textContent = 'Тест подключения недоступен: облачный режим не включён на этом экземпляре (запуск без --enable-live). Если сервер уже перезапущен с --enable-live, нажмите «Обновить состояние».';
  }

  function updateProvidersLiveNote() {
    const box = $('#providers-live-note');
    if (!box) return;
    clear(box);
    if (appState.liveCallsEnabled) {
      box.append(el('strong', { text: 'Облачный режим включён. ' }),
        'Проверка подключения и получение списка моделей — метаданные-запросы без генерации токенов (учитываются лимиты вызовов подключения). Генерация промпта и запуски PRO/DEEP — платные вызовы: при объявленной цене выше нуля требуется подтвердить план, неизвестная цена блокирует вызов. Запросы выполняются только по вашему явному действию.');
    } else {
      box.append(el('strong', { text: 'Живые вызовы моделей отключены. ' }),
        'Облачный режим выключен на этом экземпляре (запуск без --enable-live): проверка и получение моделей недоступны, сетевых запросов к провайдерам нет. Ключи можно сохранить — это запись в защищённое хранилище на сервере.');
    }
    updateConnectionTestLiveState();
  }

  // ------------------------------------------------------------------
  // Простое подключение модели: тест до сохранения, метаданные, авто-primary
  // ------------------------------------------------------------------

  function formatTokenCount(value) {
    const num = Number(value);
    if (!Number.isFinite(num)) return String(value);
    return Math.round(num).toLocaleString('ru-RU');
  }

  function modelContextText(model) {
    const value = model ? model.context_window : null;
    if (value === null || value === undefined) {
      return 'Контекст: не сообщается провайдером';
    }
    return 'Контекст: ' + formatTokenCount(value) + ' токенов';
  }

  function modelDeclaredPriceText(model) {
    if (!model) return '';
    const pIn = model.price_input_per_1m;
    const pOut = model.price_output_per_1m;
    const inMissing = pIn === null || pIn === undefined;
    const outMissing = pOut === null || pOut === undefined;
    if (inMissing && outMissing) return '';
    const source = model.price_source === 'provider_api'
      ? 'по данным API провайдера'
      : 'заявленная цена (не подтверждена биллингом)';
    return 'Цена за 1 млн токенов: вход ' + (inMissing ? 'неизвестна' : fmtUsd(pIn))
      + ', выход ' + (outMissing ? 'неизвестна' : fmtUsd(pOut)) + ' — ' + source;
  }

  function collectConnectionAdvanced() {
    const providerNode = $('#conn-provider');
    const provider = providerNode ? String(providerNode.value || '').trim() : '';
    const authType = $('#conn-auth-type') ? $('#conn-auth-type').value : 'bearer';
    const authHeaderName = $('#conn-auth-header-name') ? $('#conn-auth-header-name').value.trim() : '';
    let safeHeaders = {};
    let secretHeaders = {};
    try {
      safeHeaders = parseHeaderLines($('#conn-safe-headers') ? $('#conn-safe-headers').value : '');
      secretHeaders = parseHeaderLines($('#conn-secret-headers') ? $('#conn-secret-headers').value : '');
    } catch (err) {
      return { error: err.message };
    }
    return { provider, authType, authHeaderName, safeHeaders, secretHeaders };
  }

  function collectConnectionAdvancedNumbers() {
    const pairs = [
      ['max_cost_usd', '#conn-max-cost'],
      ['max_calls', '#conn-max-calls'],
      ['price_input_per_1m', '#conn-price-in'],
      ['price_output_per_1m', '#conn-price-out'],
      ['temperature', '#conn-temperature'],
      ['max_tokens', '#conn-max-tokens'],
      ['context_window', '#conn-context-window'],
    ];
    const values = {};
    for (const pair of pairs) {
      const node = $(pair[1]);
      if (!node) continue;
      const result = parseNumericField(node.value);
      if (result.error) {
        setFieldInvalid(node, true);
        return { error: result.error };
      }
      setFieldInvalid(node, false);
      // Пустое поле на сохранении не отправляется: не стирает прежнее значение.
      if (result.value !== null) values[pair[0]] = result.value;
    }
    return { values };
  }

  function invalidateConnectionTest(message) {
    const hasState = Boolean(appState.connectionTest
      || appState.connectionTestModels.length
      || appState.connectionManualModels.length);
    if (!hasState) return;
    appState.connectionTest = null;
    appState.connectionTestModels = [];
    appState.connectionManualModels = [];
    const box = $('#connection-test-models');
    if (box) box.hidden = true;
    const list = $('#connection-models-list');
    if (list) clear(list);
    const summary = $('#connection-test-summary');
    if (summary) summary.textContent = '';
    const filter = $('#conn-model-filter');
    if (filter) filter.value = '';
    const manual = $('#conn-manual-model-id');
    if (manual) manual.value = '';
    const result = $('#connection-test-result');
    if (result) {
      clear(result);
      if (message) result.append(infoBox(message));
    }
  }

  function connectionModelOption(item, defaultChecked) {
    const id = String(item.model_id || '');
    const checkId = 'conn-model-opt-' + id.replace(/[^a-zA-Z0-9_-]/g, '-');
    const checkbox = el('input', {
      type: 'checkbox',
      id: checkId,
      value: id,
      class: 'model-option-check',
      'data-model-id': id,
    });
    if (defaultChecked) checkbox.checked = true;
    const contextText = modelContextText(item);
    const priceText = modelDeclaredPriceText(item);
    const caps = Array.isArray(item.capabilities) && item.capabilities.length
      ? 'Возможности (по данным API): ' + item.capabilities.join(', ')
      : '';
    const meta = el('div', { class: 'model-option-meta' },
      el('span', { class: 'model-option-id mono', text: id }),
      el('span', { class: 'model-option-context', text: contextText }),
      priceText ? el('span', { class: 'model-option-price', text: priceText }) : null,
      caps ? el('span', { class: 'model-option-caps', text: caps }) : null);
    const row = el('label', { class: 'model-option', for: checkId }, checkbox, meta);
    row.setAttribute('data-search', (id + ' ' + contextText + ' ' + priceText + ' ' + caps).toLowerCase());
    return row;
  }

  function applyConnectionModelFilter() {
    const filter = $('#conn-model-filter');
    const needle = filter ? filter.value.trim().toLowerCase() : '';
    const list = $('#connection-models-list');
    if (!list) return;
    list.querySelectorAll('.model-option').forEach((row) => {
      const hay = row.getAttribute('data-search') || '';
      row.hidden = Boolean(needle) && hay.indexOf(needle) === -1;
    });
  }

  function renderConnectionTestModels(data) {
    const box = $('#connection-test-models');
    const list = $('#connection-models-list');
    const summary = $('#connection-test-summary');
    const title = $('#connection-test-models-title');
    if (!box || !list) return;
    clear(list);
    const models = appState.connectionTestModels || [];
    if (title) {
      title.textContent = models.length
        ? 'Модели от провайдера (' + models.length + ')'
        : 'Модели от провайдера';
    }
    if (summary) {
      const parts = [];
      if (data && data.provider) parts.push('Провайдер: ' + data.provider);
      if (data && data.truncated) parts.push('показаны первые ' + models.length);
      parts.push('Отметьте нужные модели — первая отмеченная станет основной.');
      summary.textContent = parts.join(' · ');
    }
    if (!models.length) {
      list.append(el('p', {
        class: 'muted small',
        text: 'Провайдер не вернул список моделей — укажите Model ID вручную ниже.',
      }));
    }
    models.forEach((item, index) => {
      list.append(connectionModelOption(item, index === 0));
    });
    const filter = $('#conn-model-filter');
    if (filter) filter.value = '';
    box.hidden = false;
    const saveBtn = $('#btn-save-and-use');
    if (saveBtn) saveBtn.disabled = false;
    applyConnectionModelFilter();
  }

  function addManualModelFromInput() {
    const input = $('#conn-manual-model-id');
    const list = $('#connection-models-list');
    if (!input || !list) return;
    const id = input.value.trim();
    if (!id) {
      showToast('Укажите Model ID.', 'error');
      input.focus();
      return;
    }
    if (!appState.connectionTest) {
      showToast('Сначала выполните «Тест подключения».', 'error');
      return;
    }
    const existing = Array.from(list.querySelectorAll('.model-option-check'))
      .find((checkbox) => checkbox.value === id);
    if (existing) {
      existing.checked = true;
      input.value = '';
      return;
    }
    if (appState.connectionManualModels.indexOf(id) === -1) {
      appState.connectionManualModels.push(id);
    }
    const item = {
      model_id: id,
      context_window: null,
      context_source: null,
      price_input_per_1m: null,
      price_output_per_1m: null,
      price_source: null,
      capabilities: [],
    };
    const option = connectionModelOption(item, true);
    option.setAttribute('data-manual', '1');
    list.append(option);
    applyConnectionModelFilter();
    input.value = '';
  }

  async function runConnectionTest() {
    const resultSlot = $('#connection-test-result');
    if (!resultSlot) return;
    clear(resultSlot);
    if (!appState.liveCallsEnabled) {
      updateConnectionTestLiveState();
      resultSlot.append(errorBox(
        'Живые вызовы отключены: облачный режим не включён. Нажмите «Обновить состояние», если сервер уже перезапущен.'));
      return;
    }
    const baseUrl = $('#conn-base-url') ? $('#conn-base-url').value.trim() : '';
    const apiKey = $('#conn-api-key') ? $('#conn-api-key').value : '';
    if (!baseUrl) {
      resultSlot.append(errorBox('Укажите Base URL: адрес API провайдера обязателен.'));
      if ($('#conn-base-url')) $('#conn-base-url').focus();
      return;
    }
    const editingId = appState.editingConnectionId;
    if (!apiKey && !editingId) {
      resultSlot.append(errorBox('Укажите API-ключ: без него провайдер не подтвердит доступ.'));
      if ($('#conn-api-key')) $('#conn-api-key').focus();
      return;
    }
    const advanced = collectConnectionAdvanced();
    if (advanced.error) {
      resultSlot.append(errorBox(advanced.error));
      return;
    }
    const body = { base_url: baseUrl };
    // Провайдер и тип авторизации отправляются только при явном выборе в
    // «Дополнительно» (или нестандартном типе): иначе сервер сам определяет
    // известного провайдера по Base URL (например, x-api-key для Anthropic).
    if (advanced.provider) {
      body.provider = advanced.provider;
      body.auth_type = advanced.authType || 'bearer';
    } else if (advanced.authType && advanced.authType !== 'bearer') {
      body.auth_type = advanced.authType;
    }
    if (apiKey) body.api_key = apiKey;
    if (editingId) body.connection_id = editingId;
    if (advanced.authType === 'custom_header' && advanced.authHeaderName) {
      body.auth_header_name = advanced.authHeaderName;
    }
    if (Object.keys(advanced.safeHeaders).length) body.safe_headers = advanced.safeHeaders;
    const testBtn = $('#btn-test-connection');
    const saveBtn = $('#btn-save-and-use');
    const box = $('#connection-test-models');
    if (testBtn) testBtn.disabled = true;
    if (saveBtn) saveBtn.disabled = true;
    if (box) box.hidden = true;
    resultSlot.textContent = 'Проверяем подключение: запрос списка моделей к провайдеру…';
    try {
      const data = await api('api/connections/test', { method: 'POST', body });
      clear(resultSlot);
      if (data && data.ok) {
        appState.connectionTest = {
          connectionId: editingId || null,
          baseUrl: baseUrl,
          provider: data.provider || 'custom',
          authType: data.auth_type || 'bearer',
          apiKeyEntered: Boolean(apiKey),
        };
        appState.connectionTestModels = Array.isArray(data.models) ? data.models : [];
        appState.connectionManualModels = [];
        resultSlot.append(successBox(
          'Подключение работает: провайдер ответил, доступно моделей: '
          + (data.count === undefined ? appState.connectionTestModels.length : data.count)
          + (data.latency_ms === undefined ? '' : ' (' + data.latency_ms + ' мс)') + '. '
          + (data.note || '')
        ));
        renderConnectionTestModels(data);
      } else {
        appState.connectionTest = null;
        appState.connectionTestModels = [];
        appState.connectionManualModels = [];
        const detail = (data && data.detail) || 'неизвестная ошибка';
        resultSlot.append(errorBox('Проверка не прошла: ' + detail));
        if (box) box.hidden = true;
        if (isLiveGateError(detail)) {
          await refreshAppState();
          updateConnectionTestLiveState();
        }
      }
    } catch (err) {
      clear(resultSlot);
      appState.connectionTest = null;
      appState.connectionTestModels = [];
      appState.connectionManualModels = [];
      if (box) box.hidden = true;
      resultSlot.append(errorBox('Проверка не выполнена: ' + err.message));
      if (isLiveGateError(err.message)) {
        await refreshAppState();
        updateConnectionTestLiveState();
      }
    } finally {
      if (testBtn) testBtn.disabled = !appState.liveCallsEnabled;
    }
  }

  async function saveConnectionAndModels() {
    const resultSlot = $('#connection-test-result');
    const saveBtn = $('#btn-save-and-use');
    if (!resultSlot) return;
    clear(resultSlot);
    if (!appState.connectionTest) {
      resultSlot.append(errorBox('Сначала выполните «Тест подключения»: сохранение без проверки недоступно.'));
      return;
    }
    const baseUrl = $('#conn-base-url') ? $('#conn-base-url').value.trim() : '';
    if (appState.connectionTest.baseUrl !== baseUrl) {
      invalidateConnectionTest('Base URL изменился после теста — выполните «Тест подключения» заново.');
      return;
    }
    const apiKey = $('#conn-api-key') ? $('#conn-api-key').value : '';
    const list = $('#connection-models-list');
    const chosen = [];
    const manualIds = appState.connectionManualModels || [];
    if (list) {
      list.querySelectorAll('.model-option-check').forEach((checkbox) => {
        if (!checkbox.checked) return;
        const id = checkbox.value;
        const detail = (appState.connectionTestModels || []).find((item) => item.model_id === id);
        const isManual = !detail && manualIds.indexOf(id) !== -1;
        if (!detail && !isManual) return;
        chosen.push({
          model_id: id,
          context_window: detail ? detail.context_window : null,
          context_source: detail ? (detail.context_source || null) : null,
          price_input_per_1m: detail ? detail.price_input_per_1m : null,
          price_output_per_1m: detail ? detail.price_output_per_1m : null,
          price_source: detail ? (detail.price_source || null) : null,
          price_declared_at: detail ? (detail.price_declared_at || null) : null,
          capabilities: detail && Array.isArray(detail.capabilities) ? detail.capabilities : [],
          metadata: detail && detail.metadata && typeof detail.metadata === 'object' ? detail.metadata : {},
          added_manually: Boolean(detail && detail.added_manually) || isManual,
        });
      });
    }
    if (!chosen.length && !appState.editingConnectionId) {
      resultSlot.append(errorBox('Отметьте хотя бы одну модель (или добавьте Model ID вручную).'));
      return;
    }
    const advanced = collectConnectionAdvanced();
    if (advanced.error) {
      resultSlot.append(errorBox(advanced.error));
      return;
    }
    const numbers = collectConnectionAdvancedNumbers();
    if (numbers.error) {
      resultSlot.append(errorBox(numbers.error));
      return;
    }
    const body = {
      base_url: baseUrl,
      provider: appState.connectionTest.provider || advanced.provider || 'custom',
      auth_type: appState.connectionTest.authType || advanced.authType || 'bearer',
      models: chosen,
    };
    if (chosen.length) {
      body.default_model = chosen[0].model_id;
      body.primary_model_id = chosen[0].model_id;
    }
    if (apiKey) body.api_key = apiKey;
    if (appState.editingConnectionId) body.connection_id = appState.editingConnectionId;
    const name = $('#conn-name') ? $('#conn-name').value.trim() : '';
    if (name) body.name = name;
    if (advanced.authType === 'custom_header' && advanced.authHeaderName) {
      body.auth_header_name = advanced.authHeaderName;
    }
    if (Object.keys(advanced.safeHeaders).length) body.safe_headers = advanced.safeHeaders;
    if (Object.keys(advanced.secretHeaders).length) body.secret_headers = advanced.secretHeaders;
    Object.assign(body, numbers.values);
    if (saveBtn) saveBtn.disabled = true;
    resultSlot.textContent = 'Сохраняем подключение и выбранные модели…';
    try {
      const saved = await api('api/connections/save', { method: 'POST', body });
      clear(resultSlot);
      const primaryId = saved && saved.primary_model_id
        ? saved.primary_model_id : (chosen.length ? chosen[0].model_id : '');
      showToast(primaryId
        ? 'Подключение сохранено. Основная модель: ' + primaryId + '.'
        : 'Подключение сохранено.', 'success');
      resetConnectionForm();
      await loadProvidersSection({ refreshState: false });
    } catch (err) {
      clear(resultSlot);
      resultSlot.append(errorBox('Не удалось сохранить: ' + err.message));
      if (isLiveGateError(err.message)) {
        await refreshAppState();
        updateConnectionTestLiveState();
      }
      if (saveBtn) saveBtn.disabled = false;
    }
  }

  function startEditConnection(connection) {
    if (!connection || connection.demo) return;
    clearFormFieldValues();
    appState.editingConnectionId = connection.id;
    appState.connectionTest = null;
    appState.connectionTestModels = [];
    appState.connectionManualModels = [];
    const list = $('#connection-models-list');
    if (list) clear(list);
    const box = $('#connection-test-models');
    if (box) box.hidden = true;
    const result = $('#connection-test-result');
    if (result) clear(result);
    setInputValue('#conn-base-url', connection.base_url || '');
    const keyInput = $('#conn-api-key');
    if (keyInput) keyInput.value = '';
    setInputValue('#conn-name', connection.name || '');
    setInputValue('#conn-provider', connection.provider || '');
    setInputValue('#conn-auth-type', AUTH_SELECT_VALUE[connection.auth_type] || 'bearer');
    setInputValue('#conn-auth-header-name', connection.auth_header_name || '');
    setInputValue('#conn-max-cost', connection.max_cost_usd);
    setInputValue('#conn-max-calls', connection.max_calls);
    setInputValue('#conn-price-in', connection.price_input_per_1m);
    setInputValue('#conn-price-out', connection.price_output_per_1m);
    setInputValue('#conn-temperature', connection.temperature);
    setInputValue('#conn-max-tokens', connection.max_tokens);
    setInputValue('#conn-context-window', connection.context_window);
    updateAuthHeaderFieldVisibility();
    const card = $('#connection-form-card');
    if (card) {
      card.open = true;
      if (typeof card.scrollIntoView === 'function') card.scrollIntoView({ block: 'start' });
    }
    const note = $('#connection-edit-note');
    if (note) {
      note.hidden = false;
      note.textContent = 'Редактируется подключение «' + (connection.name || connection.id)
        + '». Пустое поле ключа — используется сохранённый ключ.';
    }
    if (keyInput) keyInput.focus();
  }

  function resetConnectionForm() {
    clearFormFieldValues();
    appState.connectionTest = null;
    appState.connectionTestModels = [];
    appState.connectionManualModels = [];
    appState.editingConnectionId = null;
    const box = $('#connection-test-models');
    if (box) box.hidden = true;
    const list = $('#connection-models-list');
    if (list) clear(list);
    const result = $('#connection-test-result');
    if (result) clear(result);
    const formStatus = $('#connection-form-status');
    if (formStatus) clear(formStatus);
    const note = $('#connection-edit-note');
    if (note) {
      note.hidden = true;
      note.textContent = '';
    }
  }

  function populateProviderSelect(providers) {
    const select = $('#conn-provider');
    if (!select) return;
    const previous = select.value;
    clear(select);
    select.append(el('option', { value: '', text: '— выберите провайдера из каталога —' }));
    providers.forEach((provider) => {
      select.append(el('option', {
        value: provider.name,
        text: (provider.title || provider.name)
          + (provider.adapter_supported === false ? ' — адаптер не реализован' : ''),
      }));
    });
    select.append(el('option', { value: 'custom', text: 'Свой OpenAI-совместимый API (custom)' }));
    if (previous) select.value = previous;
  }

  function setInputValue(selector, value) {
    const node = $(selector);
    if (!node) return;
    node.value = value === null || value === undefined ? '' : String(value);
  }

  // Provider choice -> known Base URL / auth / default model / declared prices.
  // Explicit user edits afterwards are never overwritten automatically.
  function applyProviderToForm(providerName) {
    const hint = $('#conn-provider-hint');
    const defaultHint = 'При выборе провайдера известные Base URL, тип авторизации и модель по умолчанию заполнятся автоматически — их можно изменить.';
    if (!providerName) {
      if (hint) hint.textContent = defaultHint;
      return;
    }
    if (providerName === 'custom') {
      if (hint) hint.textContent = 'Свой OpenAI-совместимый API: укажите Base URL и Model ID вручную.';
      return;
    }
    const meta = (appState.providers || {})[providerName];
    if (!meta) {
      if (hint) hint.textContent = 'Провайдер не найден в каталоге: выберите из списка.';
      return;
    }
    const nameInput = $('#conn-name');
    if (nameInput && !nameInput.value.trim()) nameInput.value = meta.title || meta.name || providerName;
    setInputValue('#conn-base-url', meta.base_url || '');
    setInputValue('#conn-default-model', meta.default_model || '');
    const auth = $('#conn-auth-type');
    if (auth) auth.value = meta.auth_type || 'bearer';
    setInputValue('#conn-auth-header-name', meta.auth_header_name || '');
    updateAuthHeaderFieldVisibility();
    setInputValue('#conn-price-in', meta.price_input_per_1m);
    setInputValue('#conn-price-out', meta.price_output_per_1m);
    const defaultHeaders = meta.default_headers && typeof meta.default_headers === 'object'
      ? meta.default_headers : {};
    const headerKeys = Object.keys(defaultHeaders);
    if (headerKeys.length) {
      const safeInput = $('#conn-safe-headers');
      if (safeInput) {
        safeInput.value = headerKeys.map((key) => key + ': ' + defaultHeaders[key]).join('\n');
      }
    }
    if (hint) {
      if (meta.adapter_supported === false) {
        hint.textContent = 'Внимание: ' + (meta.title || providerName)
          + ' — проприетарный протокол, адаптер не реализован. Подключение можно сохранить, но проверка, получение моделей и запросы работать не будут.';
      } else {
        let text = 'Заполнено из каталога: Base URL, тип авторизации, модель по умолчанию';
        if (meta.price_state === 'declared') {
          text += ', заявленные цены (можно изменить).';
        } else {
          text += '. Цены у провайдера не заданы: при необходимости укажите заявленные цены — иначе неизвестная цена блокирует вызовы.';
        }
        if (headerKeys.length) text += ' Дополнительные заголовки провайдера добавлены в «Обычные заголовки».';
        hint.textContent = text;
      }
    }
  }

  function fillFormFromProvider(providerName) {
    const select = $('#conn-provider');
    if (select) select.value = providerName;
    applyProviderToForm(providerName);
    const details = $('#connection-form-card');
    if (details) {
      details.open = true;
      if (typeof details.scrollIntoView === 'function') details.scrollIntoView({ block: 'start' });
    }
    const nameInput = $('#conn-name');
    if (nameInput) nameInput.focus();
  }

  function connectionLiveDisabledReason(connection) {
    if (connection.demo) return 'Демо-подключение только для просмотра: сетевые проверки не выполняются.';
    if (connection.adapter_supported === false) return 'Адаптер этого провайдера не реализован: проверка и получение моделей недоступны.';
    if (!appState.liveCallsEnabled) return 'Живые вызовы отключены: облачный режим не включён на этом экземпляре (запуск без --enable-live).';
    if (connection.enabled === false) return 'Подключение отключено: включите его перед проверкой.';
    if (connection.auth_type !== 'none' && !connection.has_api_key) return 'Сначала сохраните API-ключ для этого подключения.';
    return '';
  }

  function setLiveButtonsBusy(card, busy) {
    if (!card) return;
    const buttons = card.querySelectorAll('.live-actions button');
    buttons.forEach((button) => {
      if (busy) {
        button.disabled = true;
      } else {
        const reason = connectionLiveDisabledReason(card._connection || {});
        button.disabled = Boolean(reason);
      }
    });
  }

  async function checkConnectionLive(connection, card, statusSlot) {
    clear(statusSlot);
    statusSlot.textContent = 'Проверяем подключение: запрос списка моделей к провайдеру…';
    setLiveButtonsBusy(card, true);
    try {
      const data = await api('api/connections/' + encodeURIComponent(connection.id) + '/check', {
        method: 'POST',
        body: {},
      });
      clear(statusSlot);
      if (data && data.ok) {
        statusSlot.append(successBox(
          'Проверка пройдена: провайдер ответил, доступно моделей: '
          + (data.models_count === undefined ? '—' : data.models_count)
          + (data.latency_ms === undefined ? '' : ' (' + data.latency_ms + ' мс)') + '. '
          + (data.note || '')
        ));
        if (Array.isArray(data.sample) && data.sample.length) {
          statusSlot.append(el('p', { class: 'muted small break-all', text: 'Примеры моделей: ' + data.sample.join(', ') }));
        }
      } else {
        statusSlot.append(errorBox('Проверка не прошла: ' + ((data && data.detail) || 'неизвестная ошибка')));
      }
    } catch (err) {
      clear(statusSlot);
      if (isLiveGateError(err.message)) {
        // Ошибка живого гейта: перечитываем /api/state и обновляем кнопки.
        await refreshAppState();
        showToast('Проверка не выполнена: ' + err.message, 'error');
        await loadProvidersSection({ refreshState: false });
        return;
      }
      statusSlot.append(errorBox('Проверка не выполнена: ' + err.message));
    } finally {
      setLiveButtonsBusy(card, false);
    }
  }

  async function fetchConnectionModels(connection, card, box, statusSlot) {
    clear(statusSlot);
    clear(box);
    statusSlot.textContent = 'Запрашиваем список моделей у провайдера…';
    setLiveButtonsBusy(card, true);
    try {
      const data = await api('api/connections/' + encodeURIComponent(connection.id) + '/fetch-models', {
        method: 'POST',
        body: {},
      });
      clear(statusSlot);
      const models = Array.isArray(data.models) ? data.models : [];
      statusSlot.append(successBox(
        'Получено моделей: ' + (data.count === undefined ? models.length : data.count)
        + (data.truncated ? ' (показаны первые ' + models.length + ')' : '') + '. ' + (data.note || '')
      ));
      if (!models.length) {
        box.append(el('p', { class: 'muted small', text: 'Провайдер вернул пустой список моделей — укажите Model ID вручную в блоке «Модели».' }));
        return;
      }
      const filter = el('input', {
        class: 'input', type: 'text', autocomplete: 'off',
        placeholder: 'Фильтр по Model ID (например, gpt или deepseek)',
        'aria-label': 'Фильтр полученных моделей',
      });
      const select = el('select', {
        class: 'input',
        'aria-label': 'Модели, полученные от провайдера',
        size: String(Math.min(Math.max(models.length, 2), 8)),
      });
      models.forEach((id) => select.append(el('option', { value: id, text: id })));
      filter.addEventListener('input', () => {
        const needle = filter.value.trim().toLowerCase();
        Array.from(select.options).forEach((option) => {
          option.hidden = Boolean(needle) && option.value.toLowerCase().indexOf(needle) === -1;
        });
      });
      box.append(
        el('h4', { class: 'models-title', text: 'Модели от провайдера (' + models.length + ')' }),
        el('div', { class: 'row-gap' }, filter, el('button', {
          class: 'btn btn-primary btn-small',
          type: 'button',
          text: 'Добавить выбранную модель',
          onclick: async () => {
            const modelId = select.value;
            if (!modelId) return;
            try {
              await api('api/connections/' + encodeURIComponent(connection.id) + '/models', {
                method: 'POST',
                body: { model_id: modelId },
              });
              showToast('Модель «' + modelId + '» добавлена в каталог подключения (статус «Не проверена»).', 'success');
              loadProvidersSection();
            } catch (err) {
              statusSlot.append(errorBox('Не удалось добавить модель: ' + err.message));
            }
          },
        })),
        select,
        el('p', { class: 'muted small', text: 'Выберите модель в списке (или отфильтруйте) и нажмите «Добавить выбранную модель». Можно также ввести Model ID вручную в блоке «Модели».' })
      );
    } catch (err) {
      clear(statusSlot);
      if (isLiveGateError(err.message)) {
        await refreshAppState();
        showToast('Не удалось получить модели: ' + err.message, 'error');
        await loadProvidersSection({ refreshState: false });
        return;
      }
      statusSlot.append(errorBox('Не удалось получить модели: ' + err.message));
    } finally {
      setLiveButtonsBusy(card, false);
    }
  }

  function renderCatalog(container, providers) {
    clear(container);
    if (!providers.length) {
      container.append(emptyState('Каталог провайдеров пуст.'));
      return;
    }
    providers.forEach((provider) => {
      const status = PROVIDER_STATUS[provider.status] || { text: provider.status, kind: 'muted' };
      const card = el('div', { class: 'card provider-card' },
        el('h4', { text: provider.title || provider.name || 'Провайдер' }),
        el('p', { class: 'mono small muted', text: provider.name || '' }),
        el('div', { class: 'row-gap' },
          badge(status.text, status.kind),
          badge('В каталоге', 'muted'),
          provider.adapter_supported === false ? badge('адаптер не реализован', 'warn') : null),
        provider.notes ? el('p', { class: 'muted small', text: provider.notes }) : null);
      if (provider.adapter_supported !== false) {
        card.append(el('button', {
          class: 'btn btn-ghost btn-small',
          type: 'button',
          text: 'Заполнить форму подключения',
          onclick: () => fillFormFromProvider(provider.name),
        }));
      } else {
        card.append(el('p', { class: 'muted small', text: 'Подключение через этот каталог невозможно: адаптер не реализован.' }));
      }
      container.append(card);
    });
  }

  function renderConnections(container, connections) {
    clear(container);
    if (appState.demoMode) {
      container.append(infoBox('Показаны демо-подключения с меткой «ДЕМО»: они подменяют реальные модели и доступны только для просмотра.'));
    }
    if (!connections.length) {
      container.append(emptyState('Пока нет подключений. Добавьте своё подключение через форму выше или запустите приложение в деморежиме (--demo).'));
      return;
    }
    connections.forEach((connection) => {
      container.append(connectionCard(connection));
    });
  }

  function priceText(connection) {
    const inputPrice = connection.price_input_per_1m;
    const outputPrice = connection.price_output_per_1m;
    if (connection.price_state === 'declared' && (inputPrice !== null || outputPrice !== null)) {
      return 'вход: ' + (inputPrice === null || inputPrice === undefined ? 'цена неизвестна' : fmtUsd(inputPrice))
        + ', выход: ' + (outputPrice === null || outputPrice === undefined ? 'цена неизвестна' : fmtUsd(outputPrice))
        + ' за 1 млн (заявленные, не подтверждены биллингом)';
    }
    return 'цена неизвестна';
  }

  function connectionCard(connection) {
    const card = el('div', { class: 'card connection-card' });
    card.append(el('div', { class: 'task-head' },
      el('h4', { text: connection.name || connection.id || 'Подключение' }),
      connection.demo ? badge('ДЕМО', 'demo') : null,
      connection.enabled === false ? badge('Отключено', 'muted') : badge('Включено', 'ok')));

    const kv = el('div', { class: 'kv' });
    kv.append(kvRow('Провайдер', connection.provider || '—'));
    if (connection.base_url) {
      kv.append(kvRow('Base URL', el('span', { class: 'mono break-all', text: connection.base_url })));
    }
    kv.append(kvRow('Model ID по умолчанию', el('span', { class: 'mono', text: connection.default_model || '—' })));
    kv.append(kvRow('Тип авторизации', AUTH_TYPE_LABELS[connection.auth_type] || connection.auth_type || '—'));
    kv.append(kvRow('Ключ', connection.has_api_key
      ? 'Задан, маска: ' + (connection.api_key_mask || '—') + ' (сам ключ не показывается)'
      : 'Не задан'));
    kv.append(kvRow('Лимит стоимости', connection.max_cost_usd === null || connection.max_cost_usd === undefined ? 'не задан' : fmtUsd(connection.max_cost_usd)));
    kv.append(kvRow('Лимит вызовов', connection.max_calls === null || connection.max_calls === undefined ? 'не задан' : String(connection.max_calls)));
    kv.append(kvRow('Цены за 1 млн токенов', priceText(connection)));
    kv.append(kvRow('Моделей в каталоге подключения', String(connection.models_count === null || connection.models_count === undefined ? 0 : connection.models_count)));
    card.append(kv);

    // Explicit user actions via the existing adapter: live check and model
    // listing. Disabled with an honest Russian reason when not applicable.
    card._connection = connection;
    const liveStatus = el('div', { class: 'inline-status', role: 'status', 'aria-live': 'polite' });
    const liveBox = el('div', { class: 'live-models-box' });
    const liveReason = connectionLiveDisabledReason(connection);
    const checkBtn = el('button', {
      class: 'btn btn-ghost btn-small', type: 'button',
      text: 'Проверить подключение',
      disabled: Boolean(liveReason),
    });
    const fetchBtn = el('button', {
      class: 'btn btn-ghost btn-small', type: 'button',
      text: 'Получить модели',
      disabled: Boolean(liveReason),
    });
    if (liveReason) {
      checkBtn.title = liveReason;
      fetchBtn.title = liveReason;
    } else {
      checkBtn.addEventListener('click', () => checkConnectionLive(connection, card, liveStatus));
      fetchBtn.addEventListener('click', () => fetchConnectionModels(connection, card, liveBox, liveStatus));
    }
    card.append(el('div', { class: 'row-gap live-actions' }, checkBtn, fetchBtn));
    if (liveReason) {
      // Причина недоступности — крупно и рядом с кнопками, а не только в tooltip.
      card.append(el('div', { class: 'live-reason', role: 'note' },
        el('strong', { text: 'Проверка и получение моделей недоступны. ' }), liveReason));
    } else {
      card.append(el('p', {
        class: 'muted small live-actions-hint',
        text: 'Запрос к провайдеру выполняется только по нажатию кнопки: метаданные, без генерации токенов.',
      }));
    }
    card.append(liveStatus, liveBox);

    // Task C: the per-connection «Модели» block — list plus manual
    // management (add, enable/disable, primary, roles, limit, delete).
    // The status slot lives OUTSIDE the reloaded box so «Сохранено»
    // survives the re-render after every action.
    const modelsStatus = el('div', { class: 'inline-status', role: 'status', 'aria-live': 'polite' });
    const modelsBox = el('div', { class: 'registry-models' });
    card.append(el('h4', { class: 'models-title', text: 'Модели' }));
    card.append(modelsStatus);
    card.append(modelsBox);
    loadConnectionModels(connection, modelsBox, modelsStatus);

    if (connection.demo) {
      card.append(el('p', { class: 'muted small', text: 'ДЕМО-подключение доступно только для просмотра: изменить или удалить его нельзя.' }));
    } else {
      card.append(el('div', { class: 'row-gap' },
        el('button', {
          class: 'btn btn-ghost btn-small',
          type: 'button',
          text: 'Изменить подключение',
          onclick: () => startEditConnection(connection),
        }),
        el('button', {
          class: 'btn btn-ghost btn-small',
          type: 'button',
          text: 'Сменить ключ',
          onclick: () => showKeyForm(card, connection),
        }),
        el('button', {
          class: 'btn btn-ghost btn-small',
          type: 'button',
          text: 'Изменить лимиты и цены',
          onclick: () => showPatchForm(card, connection),
        }),
        el('button', {
          class: 'btn btn-danger btn-small',
          type: 'button',
          text: 'Удалить',
          onclick: () => deleteConnection(connection),
        })));
    }
    return card;
  }

  function safeDomId(prefix, rawId) {
    return prefix + '-' + String(rawId).replace(/[^a-zA-Z0-9_-]/g, '-');
  }

  // ------------------------------------------------------------------
  // Task C: per-connection models block (manual management, no live calls)
  // ------------------------------------------------------------------

  async function loadConnectionModels(connection, box, status) {
    clear(box);
    renderLoading(box, 'Читаем каталог моделей…');
    try {
      const data = await api('api/models?connection_id=' + encodeURIComponent(connection.id));
      clear(box);
      const models = data && Array.isArray(data.models) ? data.models : [];
      if (connection.demo) {
        box.append(el('p', { class: 'muted small', text: 'Демо-подключение: модели только для просмотра.' }));
      }
      if (!models.length) {
        box.append(connection.demo
          ? emptyState('В демо-каталоге нет моделей.')
          : emptyState('В каталоге пока нет моделей: добавьте Model ID ниже.'));
      }
      models.forEach((model) => {
        box.append(modelRow(connection, model, box, status));
      });
      if (!connection.demo) {
        box.append(modelAddForm(connection, box, status));
      }
    } catch (err) {
      clear(box);
      box.append(errorBox(err.message));
    }
  }

  // Every mutation is followed by a fresh read of the list (GET) and the
  // «Сохранено» indicator; errors show the Russian detail from the API.
  async function runModelAction(connection, box, status, action) {
    if (status) status.textContent = '';
    try {
      await action();
      await loadConnectionModels(connection, box, status);
      if (status) status.textContent = 'Сохранено.';
    } catch (err) {
      if (status) status.textContent = err.message;
      showToast(err.message, 'error');
    }
  }

  function modelsUrl(connection, modelId) {
    return 'api/connections/' + encodeURIComponent(connection.id)
      + '/models/' + encodeURIComponent(modelId);
  }

  function modelRow(connection, model, box, status) {
    const modelId = String(model.model_id || '');
    const row = el('div', { class: 'model-row' });

    const head = el('div', { class: 'model-row-head' });
    head.append(el('span', { class: 'mono', text: modelId }));
    const availability = MODEL_AVAILABILITY[model.availability] || MODEL_AVAILABILITY.unknown;
    head.append(badge(availability.text, availability.kind));
    head.append(model.enabled === false ? badge('Отключена', 'muted') : badge('Включена', 'ok'));
    if (model.is_primary) head.append(badge('Основная', 'demo'));
    if (model.is_fallback) head.append(badge('Резервная', 'muted'));
    row.append(head);

    row.append(el('div', { class: 'muted small' },
      'Лимит стоимости модели: '
      + (model.max_cost_usd === null || model.max_cost_usd === undefined
        ? 'не задан'
        : fmtUsd(model.max_cost_usd))));
    row.append(el('div', { class: 'muted small' }, modelContextText(model)));
    const modelPriceText = modelDeclaredPriceText(model);
    if (modelPriceText) row.append(el('div', { class: 'muted small', text: modelPriceText }));

    const roles = Array.isArray(model.roles) ? model.roles : [];
    const rolesBox = el('div', { class: 'chips' });
    if (roles.length) {
      roles.forEach((role) => {
        const label = MODEL_ROLE_LABELS[role] || role;
        rolesBox.append(el('span', { class: 'chip chip-role' },
          el('span', { text: label }),
          el('button', {
            class: 'chip-x',
            type: 'button',
            text: '×',
            title: 'Снять роль',
            'aria-label': 'Снять роль «' + label + '» с модели ' + modelId,
            onclick: () => runModelAction(connection, box, status, async () => {
              await api(modelsUrl(connection, modelId) + '/roles', {
                method: 'POST',
                body: { role: role, assigned: false },
              });
            }),
          })));
      });
    } else {
      rolesBox.append(el('span', { class: 'muted small', text: 'Роли не назначены.' }));
    }
    row.append(rolesBox);

    if (connection.demo) return row; // demo connections are read-only

    const actions = el('div', { class: 'row-gap model-actions' });
    actions.append(el('button', {
      class: 'btn btn-ghost btn-small',
      type: 'button',
      text: model.enabled === false ? 'Включить' : 'Выключить',
      onclick: () => runModelAction(connection, box, status, async () => {
        await api(modelsUrl(connection, modelId), {
          method: 'PATCH',
          body: { enabled: model.enabled === false },
        });
      }),
    }));
    if (!model.is_primary) {
      actions.append(el('button', {
        class: 'btn btn-ghost btn-small',
        type: 'button',
        text: 'Сделать основной',
        onclick: () => runModelAction(connection, box, status, async () => {
          await api(modelsUrl(connection, modelId), {
            method: 'PATCH',
            body: { is_primary: true },
          });
        }),
      }));
    }

    const roleSelect = el('select', {
      class: 'input model-role-select',
      'aria-label': 'Назначить роль модели ' + modelId,
    }, el('option', { value: '', text: 'Назначить роль…' }));
    Object.keys(MODEL_ROLE_LABELS).forEach((role) => {
      roleSelect.append(el('option', { value: role, text: MODEL_ROLE_LABELS[role] }));
    });
    roleSelect.addEventListener('change', () => {
      const role = roleSelect.value;
      roleSelect.value = '';
      if (!role) return;
      runModelAction(connection, box, status, async () => {
        await api(modelsUrl(connection, modelId) + '/roles', {
          method: 'POST',
          body: { role: role, assigned: true },
        });
      });
    });
    actions.append(roleSelect);

    const limitInput = el('input', {
      class: 'input model-limit-input',
      type: 'number',
      min: '0',
      step: '0.01',
      inputmode: 'decimal',
      placeholder: 'Лимит, $ (пусто — снять)',
      'aria-label': 'Лимит стоимости модели, $ (пустое поле — снять лимит)',
    });
    if (model.max_cost_usd !== null && model.max_cost_usd !== undefined) {
      limitInput.value = String(model.max_cost_usd);
    }
    actions.append(limitInput);
    actions.append(el('button', {
      class: 'btn btn-ghost btn-small',
      type: 'button',
      text: 'Сохранить лимит',
      onclick: () => {
        const result = parseNumericField(limitInput.value);
        if (result.error) {
          setFieldInvalid(limitInput, true);
          if (status) status.textContent = result.error;
          limitInput.focus();
          return;
        }
        setFieldInvalid(limitInput, false);
        runModelAction(connection, box, status, async () => {
          await api(modelsUrl(connection, modelId), {
            method: 'PATCH',
            // Empty field removes the limit: explicit null, not absence.
            body: { max_cost_usd: result.value },
          });
        });
      },
    }));
    actions.append(el('button', {
      class: 'btn btn-danger btn-small',
      type: 'button',
      text: 'Удалить',
      onclick: () => {
        const sure = window.confirm('Удалить модель «' + modelId
          + '» из каталога этого подключения?');
        if (!sure) return;
        runModelAction(connection, box, status, async () => {
          await api(modelsUrl(connection, modelId), { method: 'DELETE' });
          showToast('Модель удалена из каталога.', 'success');
        });
      },
    }));
    row.append(actions);
    return row;
  }

  function modelAddForm(connection, box, status) {
    const idInput = el('input', {
      class: 'input model-add-input',
      type: 'text',
      autocomplete: 'off',
      placeholder: 'Model ID, например mistral-large-latest',
      'aria-label': 'Model ID для добавления в каталог',
    });
    const limitInput = el('input', {
      class: 'input model-limit-input',
      type: 'number',
      min: '0',
      step: '0.01',
      inputmode: 'decimal',
      placeholder: 'Лимит, $ (необязательно)',
      'aria-label': 'Лимит стоимости новой модели, $ (необязательно)',
    });
    const form = el('div', { class: 'model-add-form' },
      el('div', { class: 'row-gap model-actions' }, idInput, limitInput),
      el('div', { class: 'row-gap' },
        el('button', {
          class: 'btn btn-primary btn-small',
          type: 'button',
          text: 'Добавить модель',
          onclick: () => {
            const modelId = idInput.value.trim();
            if (!modelId) {
              if (status) status.textContent = 'Укажите Model ID: идентификатор модели не может быть пустым.';
              idInput.focus();
              return;
            }
            const limitResult = parseNumericField(limitInput.value);
            if (limitResult.error) {
              setFieldInvalid(limitInput, true);
              if (status) status.textContent = limitResult.error;
              limitInput.focus();
              return;
            }
            setFieldInvalid(limitInput, false);
            runModelAction(connection, box, status, async () => {
              await api('api/connections/' + encodeURIComponent(connection.id) + '/models', {
                method: 'POST',
                body: {
                  model_id: modelId,
                  max_cost_usd: limitResult.value,
                },
              });
              showToast('Модель добавлена в каталог (статус «Не проверена»).', 'success');
            });
          },
        })),
      el('p', { class: 'muted small', text: 'Ручное добавление не проверяет модель и не делает сетевых вызовов: она появится в каталоге со статусом «Не проверена».' }));
    return form;
  }

  function showKeyForm(card, connection) {
    const existing = card.querySelector('.inline-form');
    if (existing) existing.remove();
    const fieldId = safeDomId('new-key', connection.id);
    const note = el('div', { class: 'inline-form' },
      el('div', { class: 'field' },
        el('label', { for: fieldId }, 'Новый API-ключ для подключения «' + (connection.name || connection.id) + '»'),
        el('input', { id: fieldId, class: 'input', type: 'password', autocomplete: 'new-password' }),
        el('p', { class: 'field-hint', text: 'Текущий ключ не показывается. Новый ключ уйдёт один раз в защищённое хранилище приложения.' })),
      el('div', { class: 'row-gap' },
        el('button', { class: 'btn btn-primary btn-small', type: 'button', text: 'Сохранить ключ' }),
        el('button', { class: 'btn btn-ghost btn-small', type: 'button', text: 'Отмена' })),
      el('div', { class: 'inline-status', role: 'status', 'aria-live': 'polite' }));
    const buttons = note.querySelectorAll('button');
    const saveBtn = buttons[0];
    const cancelBtn = buttons[1];
    const input = note.querySelector('input');
    const statusSlot = note.querySelector('.inline-status');
    saveBtn.addEventListener('click', async () => {
      const value = input.value;
      if (!value) {
        statusSlot.textContent = 'Введите новый ключ.';
        return;
      }
      saveBtn.disabled = true;
      try {
        await api('api/connections/' + encodeURIComponent(connection.id) + '/key', {
          method: 'POST',
          body: { api_key: value },
        });
        input.value = '';
        showToast('Ключ обновлён. Он хранится только в защищённом хранилище приложения.', 'success');
        note.remove();
        loadProvidersSection();
      } catch (err) {
        saveBtn.disabled = false;
        statusSlot.textContent = err.message;
      }
    });
    cancelBtn.addEventListener('click', () => note.remove());
    card.append(note);
    input.focus();
  }

  function showPatchForm(card, connection) {
    const existing = card.querySelector('.inline-form');
    if (existing) existing.remove();
    const rows = [
      ['max_cost_usd', 'Лимит стоимости, $', '0.01'],
      ['max_calls', 'Лимит вызовов', '1'],
      ['price_input_per_1m', 'Цена входных токенов, $ за 1 млн', '0.0001'],
      ['price_output_per_1m', 'Цена выходных токенов, $ за 1 млн', '0.0001'],
    ];
    const inputs = rows.map((row) => {
      const fieldId = safeDomId('patch-' + row[0], connection.id);
      const input = el('input', { id: fieldId, class: 'input', type: 'number', min: '0', step: row[2] });
      if (connection[row[0]] !== null && connection[row[0]] !== undefined) {
        input.value = String(connection[row[0]]);
      }
      return { key: row[0], input, wrap: el('div', { class: 'field' }, el('label', { for: fieldId }, row[1]), input) };
    });
    const note = el('div', { class: 'inline-form' },
      el('p', { class: 'muted small', text: 'Пустое поле — снять значение: лимиты и цены очищаются (null), заполненные — обновляются. Цены заявленные: биллинг автоматически их не подтверждает.' }),
      el('div', { class: 'form-grid' }, inputs.map((row) => row.wrap)),
      el('div', { class: 'row-gap' },
        el('button', { class: 'btn btn-primary btn-small', type: 'button', text: 'Сохранить' }),
        el('button', { class: 'btn btn-ghost btn-small', type: 'button', text: 'Отмена' })),
      el('div', { class: 'inline-status', role: 'status', 'aria-live': 'polite' }));
    const buttons = note.querySelectorAll('button');
    const saveBtn = buttons[0];
    const cancelBtn = buttons[1];
    const statusSlot = note.querySelector('.inline-status');
    saveBtn.addEventListener('click', async () => {
      const body = {};
      for (const row of inputs) {
        // Empty field REMOVES the limit/price (explicit null); a filled
        // field must parse as a FINITE number (review F6) — «1e999»/«abc»
        // are rejected here instead of silently becoming null.
        const result = parseNumericField(row.input.value);
        if (result.error) {
          setFieldInvalid(row.input, true);
          statusSlot.textContent = result.error;
          row.input.focus();
          return;
        }
        setFieldInvalid(row.input, false);
        body[row.key] = result.value;
      }
      if (!Object.keys(body).length) {
        statusSlot.textContent = 'Введите хотя бы одно значение.';
        return;
      }
      saveBtn.disabled = true;
      try {
        await api('api/connections/' + encodeURIComponent(connection.id), { method: 'PATCH', body });
        showToast('Параметры подключения обновлены.', 'success');
        note.remove();
        loadProvidersSection();
      } catch (err) {
        saveBtn.disabled = false;
        statusSlot.textContent = err.message;
      }
    });
    cancelBtn.addEventListener('click', () => note.remove());
    card.append(note);
  }

  async function deleteConnection(connection) {
    const sure = window.confirm('Удалить подключение «' + (connection.name || connection.id) + '»? Ключ будет удалён вместе с ним.');
    if (!sure) return;
    try {
      await api('api/connections/' + encodeURIComponent(connection.id), { method: 'DELETE' });
      showToast('Подключение удалено.', 'success');
      loadProvidersSection();
    } catch (err) {
      showToast(err.message, 'error');
    }
  }

  function parseHeaderLines(text) {
    const result = {};
    String(text || '').split(/\r?\n/).forEach((rawLine) => {
      const line = rawLine.trim();
      if (!line) return;
      const colonIndex = line.indexOf(':');
      if (colonIndex <= 0) {
        throw new Error('Строка «' + line + '» не в формате «Имя: значение».');
      }
      result[line.slice(0, colonIndex).trim()] = line.slice(colonIndex + 1).trim();
    });
    return result;
  }

  // Review F6: numeric form fields are parsed ONLY here. A bare Number()
  // maps «1e999» to Infinity and «abc» to NaN, and JSON.stringify turns both
  // into null — the server would silently REMOVE the limit instead of
  // reporting an error. An empty string stays a deliberate null (removal).
  function parseNumericField(raw) {
    const text = String(raw === null || raw === undefined ? '' : raw).trim();
    if (text === '') return { value: null, error: null };
    const num = Number(text);
    if (!Number.isFinite(num)) {
      return {
        value: null,
        error: 'Введите конечное число (например, 0.5). Пустое поле — снять значение.',
      };
    }
    return { value: num, error: null };
  }

  // Marks (or clears) the field-level invalid state for a numeric field.
  function setFieldInvalid(node, invalid) {
    if (!node) return;
    if (invalid) node.setAttribute('aria-invalid', 'true');
    else node.removeAttribute('aria-invalid');
  }

  function clearFormFieldValues() {
    ['#conn-name', '#conn-provider', '#conn-base-url', '#conn-default-model', '#conn-api-key',
      '#conn-secret-headers', '#conn-safe-headers', '#conn-max-cost', '#conn-max-calls',
      '#conn-price-in', '#conn-price-out', '#conn-auth-header-name',
      '#conn-temperature', '#conn-max-tokens', '#conn-context-window',
      '#conn-manual-model-id', '#conn-model-filter'].forEach((selector) => {
      const node = $(selector);
      if (node) node.value = '';
    });
    const authSelect = $('#conn-auth-type');
    if (authSelect) authSelect.value = 'bearer';
    const providerSelect = $('#conn-provider');
    if (providerSelect) providerSelect.value = '';
    applyProviderToForm('');
    updateAuthHeaderFieldVisibility();
  }

  // Task C: the auth header NAME field is only relevant for custom_header;
  // the name itself is not a secret (the header VALUE stays in the
  // protected store).
  function updateAuthHeaderFieldVisibility() {
    const field = $('#conn-auth-header-field');
    if (!field) return;
    field.hidden = $('#conn-auth-type').value !== 'custom_header';
  }

  function onConnectionFormSubmit(event) {
    // Отправка формы (Enter в поле) запускает тот же тест подключения.
    event.preventDefault();
    runConnectionTest();
  }

  // ============================================================
  // 11. Chains section (create, edit, run, stop, results)
  // ============================================================

  const CHAIN_STATUS_LABELS = {
    pending: 'Ожидает',
    running: 'Выполняется',
    done: 'Готово',
    failed: 'Ошибка',
    stopped: 'Остановлено',
    skipped: 'Пропущено',
  };

  let chainDraft = null; // the chain being edited (plain object)

  async function loadChains() {
    const box = $('#chains-list');
    renderLoading(box, 'Загружаем цепочки…');
    try {
      const data = await api('api/chains');
      const chains = (data && data.chains) || [];
      if (!chains.length) {
        clear(box);
        box.append(el('p', { class: 'muted small', text: 'Цепочек пока нет. Создайте цепочку или откройте шаблон по задаче.' }));
        return;
      }
      renderChainsList(box, chains);
    } catch (err) {
      clear(box);
      box.append(errorBox('Не удалось загрузить цепочки: ' + err.message));
    }
  }

  function renderChainsList(container, chains) {
    clear(container);
    const list = el('ul', { class: 'item-list' });
    chains.forEach((chain) => {
      const item = el('li', { class: 'item-card' });
      item.append(el('div', { class: 'row-gap' },
        el('strong', { text: chain.title || 'Цепочка' }),
        chain.origin === 'template' ? badge('шаблон', 'muted') : null));
      item.append(el('div', { class: 'muted small', text: 'Шагов: ' + (chain.steps ? chain.steps.length : 0) }));
      const actions = el('div', { class: 'row-gap' });
      actions.append(el('button', {
        class: 'btn btn-ghost btn-small', type: 'button', text: 'Открыть',
        onclick: () => openChainEditor(chain),
      }));
      actions.append(el('button', {
        class: 'btn btn-danger btn-small', type: 'button', text: 'Удалить',
        onclick: () => deleteChain(chain),
      }));
      item.append(actions);
      list.append(item);
    });
    container.replaceChildren(list);
  }

  async function createChain(auto) {
    const taskId = appState.currentTaskId;
    if (auto && !taskId) {
      showToast('Сначала выберите задачу: шаблон строится по её категории.', 'error');
      return;
    }
    try {
      const body = auto ? { task_id: taskId, autodecompose: true } : {};
      const chain = await api('api/chains', { method: 'POST', body });
      showToast('Цепочка создана.', 'success');
      openChainEditor(chain);
      loadChains();
    } catch (err) {
      showToast('Не удалось создать цепочку: ' + err.message, 'error');
    }
  }

  function openChainEditor(chain) {
    const card = $('#chain-editor-card');
    card.hidden = false;
    chainDraft = chain;
    $('#chain-title-input').value = chain.title || '';
    renderChainSteps();
    const runCard = $('#chain-run-card');
    if (runCard) runCard.hidden = false;
    renderChainTaskModelSelect();
    if (appState.chainRunChainId !== chain.chain_id) {
      stopChainPollingTimer();
      appState.chainRunId = null;
      appState.chainRunChainId = chain.chain_id;
      appState.chainRunStatus = null;
      appState.chainPendingConfirm = null;
      clear($('#chain-plan-preview'));
      clear($('#chain-run-progress'));
      hideChainConfirm();
      setChainProblems(null);
      const hint = $('#chain-run-hint');
      if (hint) hint.textContent = 'Проверьте цепочку перед запуском.';
      updateChainRunButtons();
    } else if (appState.chainRunId) {
      // При перерисовке редактора не теряем прогресс последнего запуска.
      startChainPolling(appState.chainRunId, true);
    } else {
      updateChainRunButtons();
    }
  }

  function renderChainSteps() {
    const box = $('#chain-steps');
    clear(box);
    const steps = (chainDraft && chainDraft.steps) || [];
    if (!steps.length) {
      box.append(el('p', { class: 'muted small', text: 'Шагов пока нет: добавьте первый шаг кнопкой ниже.' }));
      return;
    }
    steps.forEach((step, index) => {
      box.append(renderChainStepCard(step, index));
    });
  }

  function renderChainStepCard(step, index) {
    const card = el('div', { class: 'card subcard' });
    card.append(el('h4', { text: 'Шаг ' + (index + 1) + ': ' + (step.title || 'без названия') }));
    const titleInput = el('input', {
      class: 'input', type: 'text', value: step.title || '',
      placeholder: 'Название шага', 'aria-label': 'Название шага',
    });
    titleInput.addEventListener('input', () => { step.title = titleInput.value; });
    const goalInput = el('input', {
      class: 'input', type: 'text', value: step.goal || '',
      placeholder: 'Что делает шаг', 'aria-label': 'Цель шага',
    });
    goalInput.addEventListener('input', () => { step.goal = goalInput.value; });
    const promptInput = el('textarea', {
      class: 'input', rows: '3',
      placeholder: 'Промпт шага (или выберите версию ниже)',
    });
    promptInput.value = step.prompt_text || '';
    promptInput.addEventListener('input', () => { step.prompt_text = promptInput.value; });
    card.append(titleInput, goalInput, promptInput);

    const actions = el('div', { class: 'row-gap' });
    actions.append(el('button', {
      class: 'btn btn-ghost btn-small', type: 'button', text: '↑ Выше',
      onclick: () => moveChainStep(index, -1),
    }));
    actions.append(el('button', {
      class: 'btn btn-ghost btn-small', type: 'button', text: '↓ Ниже',
      onclick: () => moveChainStep(index, 1),
    }));
    actions.append(el('button', {
      class: 'btn btn-danger btn-small', type: 'button', text: 'Удалить шаг',
      onclick: () => { chainDraft.steps.splice(index, 1); renderChainSteps(); },
    }));
    card.append(actions);
    return card;
  }

  function moveChainStep(index, delta) {
    const target = index + delta;
    if (target < 0 || target >= chainDraft.steps.length) return;
    const steps = chainDraft.steps;
    const tmp = steps[index];
    steps[index] = steps[target];
    steps[target] = tmp;
    renderChainSteps();
  }

  async function saveChainDraft() {
    if (!chainDraft) return false;
    // Send only the editable step contract fields: the stored chain also
    // carries run-state (state / result_text / error / calls), which the
    // PUT order rejects (extra="forbid") — see StepBody in chains_api.py.
    const stepsPayload = (chainDraft.steps || []).map((step) => ({
      step_id: step.step_id,
      title: step.title || '',
      goal: step.goal || '',
      prompt_text: step.prompt_text || '',
      prompt_version_id: step.prompt_version_id || null,
      input_mode: step.input_mode || 'literal',
      input_value: step.input_value === undefined ? null : step.input_value,
      from_step: step.from_step || null,
      expected_format: step.expected_format || '',
      model_selector: step.model_selector ? {
        connection_id: step.model_selector.connection_id,
        model_id: step.model_selector.model_id,
      } : null,
    }));
    const payload = {
      title: $('#chain-title-input').value.trim() || 'Цепочка',
      steps: stepsPayload,
    };
    try {
      await api('api/chains/' + encodeURIComponent(chainDraft.chain_id), {
        method: 'PUT', body: payload,
      });
      chainDraft.title = payload.title;
      return true;
    } catch (err) {
      const problems = err.data && Array.isArray(err.data.problems) ? err.data.problems : [];
      setChainProblems([err.message].concat(problems));
      showToast('Не удалось сохранить цепочку: ' + err.message, 'error');
      return false;
    }
  }

  function setChainProblems(problems) {
    const slot = $('#chain-run-problems');
    if (!slot) return;
    clear(slot);
    if (!problems || !problems.length) {
      slot.hidden = true;
      return;
    }
    slot.hidden = false;
    slot.append(el('strong', { text: 'Проблемы цепочки:' }),
      el('ul', { class: 'plain-list' }, problems.map((problem) => el('li', { text: String(problem) }))));
  }

  function hideChainConfirm() {
    const row = $('#chain-confirm-row');
    if (row) row.hidden = true;
    const check = $('#chain-confirm-paid');
    if (check) check.checked = false;
  }

  async function validateChainDraft() {
    if (!chainDraft) return null;
    const status = $('#chain-editor-status');
    try {
      const data = await api('api/chains/' + encodeURIComponent(chainDraft.chain_id) + '/validate', {
        method: 'POST', body: {},
      });
      const problems = (data && data.problems) || [];
      if (status) status.textContent = problems.length
        ? 'Проверка нашла проблемы: ' + problems.length + '.'
        : 'Проверка пройдена: проблем нет.';
      setChainProblems(problems.length ? problems : null);
      showToast(problems.length ? 'Проверка нашла проблемы: ' + problems.length : 'Проверка пройдена: проблем нет.', problems.length ? 'error' : 'success');
      return problems;
    } catch (err) {
      setChainProblems([err.message]);
      showToast('Проверка недоступна: ' + err.message, 'error');
      return null;
    }
  }

  function parseIntegerField(raw) {
    const text = String(raw === null || raw === undefined ? '' : raw).trim();
    if (text === '') return { value: null, error: null };
    const num = Number(text);
    if (!Number.isFinite(num) || !Number.isInteger(num) || num < 0) {
      return { value: null, error: 'Введите целое неотрицательное число вызовов (например, 20). Пустое поле — без лимита.' };
    }
    return { value: num, error: null };
  }

  async function runChainDraft(resume) {
    if (!chainDraft) {
      showToast('Сначала откройте цепочку.', 'error');
      return;
    }
    setChainProblems(null);
    // Сохраняем правки редактора, чтобы запуск использовал именно их.
    const saved = await saveChainDraft();
    if (!saved) return;
    const budget = {};
    const callsNode = $('#chain-budget-calls');
    const costNode = $('#chain-budget-cost');
    const callsResult = parseIntegerField(callsNode ? callsNode.value : '');
    if (callsResult.error) {
      setFieldInvalid(callsNode, true);
      setChainProblems([callsResult.error]);
      return;
    }
    setFieldInvalid(callsNode, false);
    if (callsResult.value !== null) budget.max_calls = callsResult.value;
    const costResult = parseNumericField(costNode ? costNode.value : '');
    if (costResult.error) {
      setFieldInvalid(costNode, true);
      setChainProblems([costResult.error]);
      return;
    }
    setFieldInvalid(costNode, false);
    if (costResult.value !== null) budget.max_cost_usd = costResult.value;

    const baseBody = { mode: 'CHAIN', budget: budget, resume: Boolean(resume) };
    const taskSelect = $('#chain-task-model');
    const taskValue = taskSelect ? taskSelect.value : '';
    if (taskValue) {
      const parts = taskValue.split('|');
      if (parts[0] && parts[1]) {
        baseBody.selection = { task: { connection_id: parts[0], model_id: parts[1] } };
      }
    }
    let body = baseBody;
    const pending = appState.chainPendingConfirm;
    const confirmed = Boolean(
      pending && pending.chainId === chainDraft.chain_id && pending.hash && $('#chain-confirm-paid').checked
    );
    if (confirmed) {
      body = Object.assign({}, pending.body || baseBody, {
        confirm_paid: true,
        confirm_hash: pending.hash,
      });
    }
    const startBtn = $('#btn-chain-run-start');
    if (startBtn) startBtn.disabled = true;
    try {
      const data = await api('api/chains/' + encodeURIComponent(chainDraft.chain_id) + '/runs', {
        method: 'POST', body,
      });
      appState.chainPendingConfirm = null;
      hideChainConfirm();
      clear($('#chain-plan-preview'));
      showToast(resume ? 'Цепочка продолжена с выполненных шагов.' : 'Цепочка запущена.', 'info');
      startChainPolling(data.run_id);
    } catch (err) {
      if ((err.status === 403 || err.status === 409) && err.data && err.data.planned) {
        // Подтверждение плана (тот же сценарий, что и для эксперимента).
        const planned = err.data.planned;
        appState.chainPendingConfirm = { hash: planned.hash, body: baseBody, chainId: chainDraft.chain_id };
        renderPlan($('#chain-plan-preview'), planned, { title: 'План запуска цепочки — подтвердите его перед стартом' });
        const row = $('#chain-confirm-row');
        if (row) row.hidden = false;
        const check = $('#chain-confirm-paid');
        if (check) check.checked = false;
        const status = $('#chain-editor-status');
        if (status) status.textContent = err.message;
      } else if (err.status === 400 && err.data && Array.isArray(err.data.problems)) {
        setChainProblems([err.message].concat(err.data.problems));
      } else {
        setChainProblems([err.message]);
        if (err.status === 409) {
          try { applyAppState(await api('api/state')); } catch (stateErr) { /* best-effort */ }
        }
      }
      updateChainRunButtons();
    }
  }

  function stopChainPollingTimer() {
    if (appState.chainPollTimer !== null) {
      window.clearTimeout(appState.chainPollTimer);
      appState.chainPollTimer = null;
    }
  }

  function startChainPolling(runId, silent) {
    stopChainPollingTimer();
    appState.chainRunId = runId;
    if (!silent) appState.chainRunStatus = 'queued';
    updateChainRunButtons();
    chainPollTick(runId);
  }

  async function chainPollTick(runId) {
    if (appState.chainRunId !== runId) return;
    const box = $('#chain-run-progress');
    try {
      const run = await api('api/runs/' + encodeURIComponent(runId));
      if (appState.chainRunId !== runId) return;
      appState.chainRunStatus = run.status;
      renderChainRunProgress(box, run);
      updateChainRunButtons();
      if (run.status === 'queued' || run.status === 'running') {
        appState.chainPollTimer = window.setTimeout(() => chainPollTick(runId), POLL_INTERVAL_MS);
        return;
      }
      appState.chainPollTimer = null;
      try { applyAppState(await api('api/state')); } catch (stateErr) { /* best-effort */ }
    } catch (err) {
      if (appState.chainRunId !== runId) return;
      appState.chainPollTimer = null;
      clear(box);
      box.append(errorBox('Опрос статуса прерван: ' + err.message));
      updateChainRunButtons();
    }
  }

  function renderChainRunProgress(container, run) {
    clear(container);
    const info = RUN_STATUS[run.status] || { text: run.status, kind: 'muted' };
    container.append(el('div', { class: 'row-gap' },
      (run.status === 'queued' || run.status === 'running') ? el('span', { class: 'spinner', 'aria-hidden': 'true' }) : null,
      el('strong', { text: 'Статус: ' + info.text }),
      badge('Режим ' + (run.mode || 'CHAIN'), 'muted'),
      run.demo ? badge('ДЕМО', 'demo') : null));
    if (run.error) container.append(errorBox('Ошибка: ' + run.error));
    const chain = run.chain;
    if (!chain) {
      container.append(el('p', { class: 'muted small', text: 'Шаги появятся по мере выполнения.' }));
      return;
    }
    if (chain.note) container.append(el('p', { class: 'muted small', text: chain.note }));
    if (chain.calls_used !== undefined && chain.calls_used !== null) {
      container.append(el('p', { class: 'muted small', text: 'Использовано вызовов: ' + chain.calls_used }));
    }
    if (chain.error) container.append(errorBox('Ошибка цепочки: ' + chain.error));
    const stepsBox = el('div', {});
    renderChainResultSteps(stepsBox, chain);
    container.append(stepsBox);
  }

  async function stopChainRun() {
    const runId = appState.chainRunId;
    if (!runId) return;
    try {
      const data = await api('api/runs/' + encodeURIComponent(runId) + '/stop', { method: 'POST' });
      showToast(data && data.already_finished
        ? 'Запуск уже завершён.'
        : 'Сигнал остановки отправлен: цепочка остановится между вызовами модели.', 'info');
    } catch (err) {
      showToast(err.message, 'error');
    }
  }

  function chainStatusResumable() {
    return ['error', 'stopped_by_user', 'stopped_by_budget', 'interrupted'].indexOf(appState.chainRunStatus) !== -1;
  }

  function updateChainRunButtons() {
    const startBtn = $('#btn-chain-run-start');
    const stopBtn = $('#btn-chain-stop');
    const resumeBtn = $('#btn-chain-resume');
    const hint = $('#chain-run-hint');
    if (!startBtn || !hint) return;
    const busy = appState.chainRunStatus === 'queued' || appState.chainRunStatus === 'running';
    const resumable = chainStatusResumable();
    const confirmNeeded = Boolean(appState.chainPendingConfirm && !$('#chain-confirm-paid').checked);
    startBtn.disabled = Boolean(busy || !chainDraft || confirmNeeded);
    if (stopBtn) stopBtn.disabled = !busy;
    if (resumeBtn) resumeBtn.hidden = !(resumable && !busy);
    if (busy) {
      hint.textContent = 'Цепочка выполняется — дождитесь завершения или нажмите «Остановить».';
    } else if (confirmNeeded) {
      hint.textContent = 'Подтвердите запуск цепочки: отметьте галочку выше и нажмите «Запустить цепочку» ещё раз.';
    } else if (resumable) {
      hint.textContent = 'Запуск завершён не полностью: «Продолжить с выполненных» сохранит выполненные шаги и повторно их не вызовет.';
    } else {
      hint.textContent = 'Выполненные шаги сохранятся при продолжении, повторно не вызываются.';
    }
  }

  async function deleteChain(chain) {
    if (!window.confirm('Удалить цепочку? Отменить это нельзя.')) return;
    try {
      await api('api/chains/' + encodeURIComponent(chain.chain_id), { method: 'DELETE' });
      loadChains();
    } catch (err) {
      showToast('Не удалось удалить цепочку: ' + err.message, 'error');
    }
  }

  // ============================================================
  // 12. Versions of the prompt (save, list, restore, compare)
  // ============================================================

  async function loadVersions() {
    const taskId = appState.currentTaskId;
    const box = $('#versions-list');
    if (!taskId) {
      appState.versions = [];
      clear(box);
      box.append(el('p', { class: 'muted small', text: 'Выберите задачу, чтобы увидеть её версии промпта.' }));
      renderVersionCompareControls();
      renderVersionExport();
      updateLaunchState();
      return;
    }
    renderLoading(box, 'Загружаем версии…');
    try {
      const data = await api('api/tasks/' + encodeURIComponent(taskId) + '/versions');
      appState.versions = (data && data.versions) || [];
      appState.versionsTaskId = taskId;
      if (appState.promptVersionId
          && !appState.versions.some((version) => version.version_id === appState.promptVersionId)) {
        appState.promptVersionId = null;
      }
      renderVersionsList();
      renderVersionCompareControls();
      renderVersionExport();
    } catch (err) {
      appState.versions = [];
      clear(box);
      box.append(errorBox('Версии недоступны: ' + err.message));
      renderVersionCompareControls();
      renderVersionExport();
    }
    updateLaunchState();
  }

  function versionSourceLabel(source) {
    return VERSION_SOURCE_LABELS[source] || String(source || '—');
  }

  function updateVersionEditorNote(version) {
    const note = $('#version-editor-note');
    if (!note) return;
    const base = 'Правка текста в редакторе не меняет уже сохранённые версии и уже начатые запуски: сохранение создаёт новую версию.';
    if (!version) {
      note.textContent = base + ' Выберите версию выше, чтобы загрузить её текст.';
      return;
    }
    note.textContent = 'Редактор версии №' + (version.version_number || '—')
      + ' (источник: ' + versionSourceLabel(version.source) + '). ' + base;
  }

  function renderVersionsList() {
    const container = $('#versions-list');
    if (!container) return;
    clear(container);
    const versions = appState.versions || [];
    if (!versions.length) {
      container.append(el('p', { class: 'muted small', text: 'Версий пока нет: сгенерируйте промпт или сохраните первую версию вручную.' }));
      return;
    }
    const list = el('ul', { class: 'item-list' });
    versions.forEach((version) => {
      const selected = version.version_id === appState.promptVersionId;
      const item = el('li', { class: 'item-card version-card' + (selected ? ' selected' : '') });
      const radioId = safeDomId('version-pick', version.version_id);
      const radio = el('input', {
        type: 'radio',
        name: 'prompt-version',
        id: radioId,
        checked: selected,
        'aria-label': 'Выбрать версию №' + version.version_number + ' для запуска',
      });
      radio.addEventListener('change', () => selectVersion(version.version_id));
      item.append(el('div', { class: 'row-gap' },
        radio,
        el('label', { class: 'version-pick-label', for: radioId, text: 'Версия ' + (version.version_number || '—') + ' — выбрать для запуска' }),
        version.needs_review
          ? badge('требует проверки: требования задачи изменились', 'warn')
          : badge('актуальна', 'ok'),
        selected ? badge('выбрана для запуска', 'ok') : null));
      item.append(el('div', { class: 'muted small', text: 'Источник: ' + versionSourceLabel(version.source)
        + ' · ' + fmtDate(version.created_at) }));
      item.append(el('div', { class: 'muted small', text: 'Длина: '
        + (version.length === undefined || version.length === null ? '—' : version.length) + ' символов' }));
      if (version.note) {
        item.append(el('div', { class: 'muted small', text: 'Примечание: ' + version.note }));
      }
      if (version.preview) {
        item.append(el('p', { class: 'muted small wrap-text', text: 'Превью: ' + version.preview }));
      }
      const actions = el('div', { class: 'row-gap' });
      actions.append(el('button', {
        class: 'btn btn-ghost btn-small', type: 'button', text: 'Открыть в редакторе',
        onclick: () => selectVersion(version.version_id, true),
      }));
      actions.append(el('button', {
        class: 'btn btn-ghost btn-small', type: 'button', text: 'Восстановить как новую версию',
        onclick: () => restoreVersion(version),
      }));
      item.append(actions);
      const exportRow = el('div', { class: 'row-gap' });
      [['txt', 'Скачать txt'], ['md', 'Скачать md'], ['json', 'Скачать json']].forEach((pair) => {
        exportRow.append(el('a', {
          class: 'btn btn-ghost btn-small',
          href: 'api/versions/' + encodeURIComponent(version.version_id) + '/export?format=' + pair[0],
          download: '',
        }, pair[1]));
      });
      item.append(exportRow);
      list.append(item);
    });
    container.replaceChildren(list);
  }

  async function selectVersion(versionId, focusEditor) {
    appState.promptVersionId = versionId;
    renderVersionsList();
    renderVersionExport();
    renderVersionCompareControls();
    updateLaunchState();
    const editor = $('#version-editor');
    const status = $('#versions-status');
    try {
      const data = await api('api/versions/' + encodeURIComponent(versionId));
      if (editor) {
        editor.value = data.text || '';
        appState.editorDirty = false;
        if (focusEditor) editor.focus();
      }
      updateVersionEditorNote(data);
      if (status) status.textContent = 'Выбрана версия №' + (data.version_number || '—') + ': она будет исходником запуска.';
    } catch (err) {
      if (status) status.textContent = 'Не удалось открыть версию: ' + err.message;
    }
  }

  function renderVersionExport() {
    const row = $('#version-export');
    if (!row) return;
    clear(row);
    const versionId = appState.promptVersionId;
    if (!versionId) {
      row.append(el('span', { class: 'muted small', text: 'Экспорт: сначала выберите версию промпта.' }));
      return;
    }
    row.append(el('span', { class: 'muted small', text: 'Экспорт выбранной версии: ' }));
    [['txt', 'Скачать txt'], ['md', 'Скачать md'], ['json', 'Скачать json']].forEach((pair) => {
      row.append(el('a', {
        class: 'btn btn-ghost btn-small',
        href: 'api/versions/' + encodeURIComponent(versionId) + '/export?format=' + pair[0],
        download: '',
      }, pair[1]));
    });
  }

  function renderVersionCompareControls() {
    const aSelect = $('#compare-a');
    const bSelect = $('#compare-b');
    if (!aSelect || !bSelect) return;
    const versions = appState.versions || [];
    const fill = (select) => {
      const previous = select.value || '';
      select.replaceChildren(el('option', { value: '', text: '— выберите версию —' }));
      versions.forEach((version) => {
        select.append(el('option', {
          value: version.version_id,
          text: 'Версия №' + (version.version_number || '—')
            + ' · ' + versionSourceLabel(version.source)
            + ' · ' + fmtDate(version.created_at),
        }));
      });
      if (previous && versions.some((version) => version.version_id === previous)) {
        select.value = previous;
      } else {
        select.value = '';
      }
    };
    fill(aSelect);
    fill(bSelect);
  }

  async function restoreVersion(version) {
    const status = $('#versions-status');
    try {
      const created = await api('api/versions/' + encodeURIComponent(version.version_id) + '/restore', {
        method: 'POST', body: {},
      });
      showToast('Версия восстановлена как новая.', 'success');
      appState.promptVersionId = created.version_id;
      if (status) status.textContent = 'Создана новая версия №' + (created.version_number || '—') + '.';
      await loadVersions();
      const editor = $('#version-editor');
      if (editor && created.text !== undefined) editor.value = created.text || '';
      updateVersionEditorNote(created);
      updateLaunchState();
    } catch (err) {
      if (status) status.textContent = 'Не удалось восстановить версию: ' + err.message;
      showToast(err.message, 'error');
    }
  }

  // Saving a version takes the text from the editor (not from the generated
  // prompt): the note is optional, saving always appends a NEW version.
  async function saveVersionNote() {
    const status = $('#versions-status');
    const noteInput = $('#versions-note');
    const editor = $('#version-editor');
    const taskId = appState.currentTaskId;
    const note = (noteInput && noteInput.value ? noteInput.value : '').trim();
    const text = editor ? editor.value : '';
    if (!taskId) {
      if (status) status.textContent = 'Сначала выберите задачу.';
      return;
    }
    if (!text.trim()) {
      if (status) status.textContent = 'Текст версии пуст: введите промпт в редакторе версии.';
      return;
    }
    try {
      const created = await api('api/tasks/' + encodeURIComponent(taskId) + '/versions', {
        method: 'POST',
        body: {
          text: text,
          source: 'manual',
          note: note,
        },
      });
      appState.promptVersionId = created.version_id;
      appState.editorDirty = false;
      if (noteInput) noteInput.value = '';
      if (status) status.textContent = 'Сохранено: новая версия №' + (created.version_number || '—') + ' выбрана для запуска.';
      showToast('Сохранена новая версия промпта.', 'success');
      await loadVersions();
      updateVersionEditorNote(created);
      updateLaunchState();
    } catch (err) {
      if (status) status.textContent = 'Не удалось сохранить версию: ' + err.message;
    }
  }

  function splitLines(text) {
    return String(text === null || text === undefined ? '' : text).replace(/\r\n/g, '\n').split('\n');
  }

  function lineDiff(aLines, bLines) {
    const aSet = new Set(aLines.map((line) => line.trim()));
    const bSet = new Set(bLines.map((line) => line.trim()));
    return {
      a: aLines.map((line) => ({ text: line, changed: line.trim() !== '' && !bSet.has(line.trim()) })),
      b: bLines.map((line) => ({ text: line, changed: line.trim() !== '' && !aSet.has(line.trim()) })),
    };
  }

  function diffBlock(title, lines, kind) {
    const block = el('div', { class: 'diff-block' });
    lines.forEach((line) => {
      block.append(el('div', {
        class: 'diff-line' + (line.changed ? (kind === 'a' ? ' diff-removed' : ' diff-added') : ''),
        text: line.text === '' ? ' ' : line.text,
      }));
    });
    return el('div', {}, el('h4', { text: title }), block);
  }

  function renderVersionDiff(container, a, b) {
    clear(container);
    const diff = lineDiff(splitLines(a.text), splitLines(b.text));
    container.append(el('div', { class: 'compare-grid' },
      diffBlock('Версия A — №' + (a.version_number || '—') + (a.note ? ' (' + a.note + ')' : ''), diff.a, 'a'),
      diffBlock('Версия B — №' + (b.version_number || '—') + (b.note ? ' (' + b.note + ')' : ''), diff.b, 'b')));
    container.append(el('p', { class: 'muted small', text: 'Подсвечены строки, которых нет в другой версии (построчное сравнение, пробелы по краям не учитываются).' }));
  }

  async function compareSelectedVersions() {
    const box = $('#compare-result');
    const aId = $('#compare-a').value;
    const bId = $('#compare-b').value;
    if (!box) return;
    clear(box);
    if (!aId || !bId) {
      box.append(el('p', { class: 'muted small', text: 'Выберите две версии для сравнения.' }));
      return;
    }
    if (aId === bId) {
      box.append(el('p', { class: 'muted small', text: 'Выбраны одинаковые версии — выберите разные.' }));
      return;
    }
    renderLoading(box, 'Загружаем тексты версий…');
    try {
      const a = await api('api/versions/' + encodeURIComponent(aId));
      const b = await api('api/versions/' + encodeURIComponent(bId));
      renderVersionDiff(box, a, b);
    } catch (err) {
      clear(box);
      box.append(errorBox('Сравнение недоступно: ' + err.message));
    }
  }

  // ============================================================
  // 12. Model selection for the run (roles -> concrete models)
  // ============================================================

  function choiceValue(choice) {
    return String(choice.connection_id || '') + '|' + String(choice.model_id || '');
  }

  function choiceDisabledReason(choice) {
    if (choice.enabled === false) return 'отключено';
    if (choice.model_enabled === false) return 'модель отключена';
    if (choice.adapter_supported === false) return 'адаптер не реализован';
    return '';
  }

  function choiceLabel(choice) {
    const parts = [(choice.connection_name || choice.connection_id || '—')
      + ' · ' + (choice.model_id || '?')];
    if (choice.demo) parts.push('ДЕМО');
    const reason = choiceDisabledReason(choice);
    if (reason) parts.push(reason);
    return parts.join(' · ');
  }

  function choicePriceText(choice) {
    if (choice.price_state === 'declared') {
      const input = choice.price_input_per_1m === null || choice.price_input_per_1m === undefined
        ? 'неизвестна' : fmtUsd(choice.price_input_per_1m);
      const output = choice.price_output_per_1m === null || choice.price_output_per_1m === undefined
        ? 'неизвестна' : fmtUsd(choice.price_output_per_1m);
      return 'заявленная цена (не подтверждена биллингом): вход ' + input + ', выход ' + output + ' за 1 млн';
    }
    return 'цена неизвестна: вызов блокируется политикой неизвестных цен';
  }

  function choiceByValue(value) {
    if (!value) return null;
    return (appState.launchChoices || []).find((choice) => choiceValue(choice) === value) || null;
  }

  // Роли, для которых не выбрана пара «подключение + модель».
  function missingRoles() {
    const roles = ROLES_BY_MODE[appState.mode || 'QUICK'] || [];
    const selection = collectLaunchSelection();
    return roles.filter((role) => !selection[role]);
  }

  // The role -> selection map the launch sends to the backend: ONLY the roles
  // of the current mode with a chosen pair (QUICK sends nothing).
  function collectLaunchSelection() {
    const selection = {};
    const roles = ROLES_BY_MODE[appState.mode || 'QUICK'] || [];
    roles.forEach((role) => {
      const select = document.getElementById('launch-role-' + role);
      const value = select ? select.value : (appState.launchSelection[role] || '');
      if (!value) return;
      const parts = value.split('|');
      if (!parts[0] || !parts[1]) return;
      selection[role] = { connection_id: parts[0], model_id: parts[1] };
    });
    return selection;
  }

  async function loadLaunchChoices() {
    try {
      const data = await api('api/launch/choices');
      appState.launchChoices = (data && data.choices) || [];
    } catch (err) {
      appState.launchChoices = [];
    }
    renderLaunchRoles();
    renderChainTaskModelSelect();
    updateLaunchState();
  }

  function renderLaunchRoles() {
    const box = $('#launch-roles');
    if (!box) return;
    clear(box);
    const mode = appState.mode || 'QUICK';
    const roles = ROLES_BY_MODE[mode] || [];
    if (!roles.length) {
      box.append(el('p', { class: 'muted small', text: 'Режим QUICK не вызывает модели: выбор моделей не требуется.' }));
      return;
    }
    if (!(appState.launchChoices || []).length) {
      box.append(el('p', { class: 'muted small', text: 'Нет доступных пар «подключение + модель»: добавьте модель в разделе «ИИ-провайдеры и модели» (в деморежиме доступны ДЕМО-модели).' }));
      return;
    }
    roles.forEach((role) => {
      const select = el('select', {
        class: 'input',
        id: 'launch-role-' + role,
        'aria-label': 'Модель для роли ' + role,
        'data-role': role,
      });
      select.append(el('option', { value: '', text: '— модель не выбрана —' }));
      (appState.launchChoices || []).forEach((choice) => {
        const reason = choiceDisabledReason(choice);
        const option = el('option', { value: choiceValue(choice), text: choiceLabel(choice) });
        if (reason) option.disabled = true;
        if (choice.demo) option.setAttribute('data-demo', '1');
        select.append(option);
      });
      let saved = appState.launchSelection[role] || '';
      const savedChoice = choiceByValue(saved);
      if (!savedChoice || choiceDisabledReason(savedChoice)) {
        saved = '';
        delete appState.launchSelection[role];
      }
      select.value = saved;
      const priceHint = el('p', { class: 'field-hint' });
      const syncHint = () => {
        const choice = choiceByValue(select.value);
        priceHint.textContent = choice ? choicePriceText(choice) : '';
        priceHint.hidden = !choice;
      };
      syncHint();
      select.addEventListener('change', () => {
        appState.launchSelection[role] = select.value;
        // Смена выбора модели сбрасывает подтверждение плана.
        appState.pendingConfirm = null;
        appState.confirmKey = null;
        $('#confirm-row').hidden = true;
        $('#confirm-paid').checked = false;
        $('#btn-launch').textContent = 'Запустить эксперимент';
        syncHint();
        updateLaunchState();
      });
      const wrap = el('div', { class: 'field' },
        el('label', { for: 'launch-role-' + role, text: 'Роль: ' + (ROLE_LABELS[role] || role) + ' (' + role + ')' }),
        select,
        priceHint);
      box.append(wrap);
    });
  }

  // Селект модели роли task для цепочки (только роль task).
  function renderChainTaskModelSelect() {
    const select = $('#chain-task-model');
    if (!select) return;
    const previous = select.value || appState.launchSelection.task || '';
    select.replaceChildren(el('option', { value: '', text: '— модель не выбрана —' }));
    (appState.launchChoices || []).forEach((choice) => {
      const reason = choiceDisabledReason(choice);
      const option = el('option', { value: choiceValue(choice), text: choiceLabel(choice) });
      if (reason) option.disabled = true;
      if (choice.demo) option.setAttribute('data-demo', '1');
      select.append(option);
    });
    const previousChoice = choiceByValue(previous);
    select.value = (previousChoice && !choiceDisabledReason(previousChoice)) ? previous : '';
    select.onchange = () => {
      appState.launchSelection.task = select.value;
      // Смена модели сбрасывает подтверждение плана цепочки.
      appState.chainPendingConfirm = null;
      hideChainConfirm();
      updateChainTaskModelHint();
      updateChainRunButtons();
    };
    updateChainTaskModelHint();
  }

  function updateChainTaskModelHint() {
    const hint = $('#chain-task-model-hint');
    const select = $('#chain-task-model');
    if (!hint || !select) return;
    const choice = choiceByValue(select.value);
    hint.textContent = choice ? choicePriceText(choice) : '';
    hint.hidden = !choice;
  }

  // ============================================================
  // 13. Auth gate, global state, demo/live banners, init
  // ============================================================

  async function checkAuthGate() {
    let status = null;
    try {
      status = await api('api/auth/status');
    } catch (err) {
      // Локальная сборка без входа: эндпоинт может отсутствовать.
      status = null;
    }
    if (status && status.auth_required) {
      appState.authRequired = true;
      if (!status.authenticated) {
        window.location.href = '/login';
        return false;
      }
    }
    const logout = $('#btn-logout');
    if (logout) logout.hidden = !appState.authRequired;
    return true;
  }

  async function logout() {
    try {
      await api('api/auth/logout', { method: 'POST', body: {} });
    } catch (err) {
      // Выход всё равно уводит на страницу входа.
    }
    window.location.href = '/login';
  }

  function applyAppState(state) {
    if (!state) return;
    appState.demoMode = Boolean(state.demo_mode);
    $('#demo-banner').hidden = !appState.demoMode;
    appState.liveCallsEnabled = Boolean(state.live_calls_enabled);
    const liveOff = !appState.demoMode && !appState.liveCallsEnabled;
    const liveBanner = $('#live-off-banner');
    if (liveBanner) liveBanner.hidden = !liveOff;
    if (state.auth_required) {
      appState.authRequired = true;
      const logoutBtn = $('#btn-logout');
      if (logoutBtn) logoutBtn.hidden = false;
    }
    $('#app-version').textContent = (state.app ? 'Приложение: ' + state.app : 'GEPA Prompt Studio')
      + (state.version ? ' · версия ' + state.version : '');
    appState.activeRun = state.active_run || null;
    renderActiveRunNote();
    updateLaunchState();
    updateProvidersLiveNote();
  }

  function renderActiveRunNote() {
    const box = $('#active-run-note');
    clear(box);
    const run = appState.activeRun;
    if (!run || !run.run_id) {
      box.hidden = true;
      return;
    }
    const statusText = RUN_STATUS[run.status] ? RUN_STATUS[run.status].text : String(run.status || '');
    box.hidden = false;
    box.append(
      el('strong', { text: 'Сейчас идёт или не завершён эксперимент' }),
      ' — статус: ' + statusText + '. ',
      el('button', {
        class: 'btn btn-ghost btn-small',
        type: 'button',
        text: 'Показать ход выполнения',
        onclick: () => startPolling(run.run_id),
      }));
  }

  function wireStaticHandlers() {
    $('#btn-submit-task').addEventListener('click', () => submitTask());
    $('#request-text').addEventListener('keydown', (event) => {
      if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') submitTask();
    });
    $('#btn-refresh-tasks').addEventListener('click', () => loadTasks());
    $('#task-select').addEventListener('change', () => onPromptTaskChange());
    $('#btn-generate').addEventListener('click', () => generatePrompt());
    $('#btn-preview').addEventListener('click', () => refreshPreview());
    $('#btn-launch').addEventListener('click', () => launchRun());
    $('#btn-stop').addEventListener('click', () => stopRun());
    $('#confirm-paid').addEventListener('change', () => updateLaunchState());
    $('#btn-refresh-launch-choices').addEventListener('click', () => loadLaunchChoices());
    $('#btn-refresh-history').addEventListener('click', () => loadHistory());
    $('#history-task-filter').addEventListener('change', () => renderHistoryRuns());
    $('#connection-form').addEventListener('submit', onConnectionFormSubmit);
    $('#conn-provider').addEventListener('change', () => {
      applyProviderToForm($('#conn-provider').value);
      invalidateConnectionTest('Провайдер изменён — выполните «Тест подключения» заново.');
    });
    $('#conn-auth-type').addEventListener('change', () => {
      updateAuthHeaderFieldVisibility();
      invalidateConnectionTest('Тип авторизации изменён — выполните «Тест подключения» заново.');
    });
    // Смена Base URL или ключа после теста сбрасывает результат теста и список моделей.
    ['#conn-base-url', '#conn-api-key'].forEach((selector) => {
      const node = $(selector);
      if (!node) return;
      node.addEventListener('input', () => invalidateConnectionTest(
        'Base URL или ключ изменены — результат теста сброшен. Нажмите «Тест подключения» заново.'));
    });
    ['#conn-api-key', '#conn-secret-headers', '#conn-safe-headers', '#conn-auth-header-name',
      '#conn-default-model', '#conn-temperature', '#conn-max-tokens', '#conn-context-window'].forEach((selector) => {
      const node = $(selector);
      if (!node) return;
      node.addEventListener('input', () => invalidateConnectionTest(
        'Параметры подключения изменены — результат теста сброшен. Нажмите «Тест подключения» заново.'));
    });
    const testBtn = $('#btn-test-connection');
    if (testBtn) testBtn.addEventListener('click', runConnectionTest);
    const saveAndUseBtn = $('#btn-save-and-use');
    if (saveAndUseBtn) saveAndUseBtn.addEventListener('click', saveConnectionAndModels);
    const addManualBtn = $('#btn-add-manual-model');
    if (addManualBtn) addManualBtn.addEventListener('click', addManualModelFromInput);
    const modelFilter = $('#conn-model-filter');
    if (modelFilter) modelFilter.addEventListener('input', applyConnectionModelFilter);
    const manualModelInput = $('#conn-manual-model-id');
    if (manualModelInput) {
      manualModelInput.addEventListener('keydown', (event) => {
        if (event.key === 'Enter') {
          event.preventDefault();
          addManualModelFromInput();
        }
      });
    }
    const refreshStateBtn = $('#btn-refresh-providers-state');
    if (refreshStateBtn) refreshStateBtn.addEventListener('click', refreshProvidersState);
    const generatorSelect = $('#generator-kind');
    if (generatorSelect) generatorSelect.addEventListener('change', () => updatePromptGeneratorUi());
    const promptModelSelect = $('#prompt-gen-model');
    if (promptModelSelect) {
      promptModelSelect.addEventListener('change', () => {
        const check = $('#prompt-confirm-paid');
        if (check) check.checked = false;
        appState.promptPendingConfirm = null;
        const btn = $('#btn-generate');
        if (btn) btn.textContent = 'Сгенерировать промпт';
        const row = $('#prompt-confirm-row');
        if (row) row.hidden = true;
        const plan = $('#prompt-plan-preview');
        if (plan) clear(plan);
      });
    }
    $('#btn-reset-connection-form').addEventListener('click', resetConnectionForm);
    $('#btn-save-version').addEventListener('click', () => saveVersionNote());
    $('#btn-refresh-versions').addEventListener('click', () => loadVersions());
    $('#btn-compare').addEventListener('click', () => compareSelectedVersions());
    const editor = $('#version-editor');
    if (editor) {
      editor.addEventListener('input', () => { appState.editorDirty = true; });
    }
    $('#btn-create-chain').addEventListener('click', () => createChain(true));
    $('#btn-create-empty-chain').addEventListener('click', () => createChain(false));
    $('#btn-chain-add-step').addEventListener('click', () => {
      if (!chainDraft) return;
      chainDraft.steps.push({ title: '', goal: '', prompt_text: '' });
      renderChainSteps();
    });
    $('#btn-chain-validate').addEventListener('click', () => validateChainDraft());
    const runValidate = $('#btn-chain-run-validate');
    if (runValidate) runValidate.addEventListener('click', () => validateChainDraft());
    $('#btn-chain-save').addEventListener('click', () => saveChainDraft());
    $('#btn-chain-run').addEventListener('click', () => runChainDraft(false));
    $('#btn-chain-run-start').addEventListener('click', () => runChainDraft(false));
    $('#btn-chain-stop').addEventListener('click', () => stopChainRun());
    $('#btn-chain-resume').addEventListener('click', () => runChainDraft(true));
    $('#chain-confirm-paid').addEventListener('change', () => updateChainRunButtons());
    ['#chain-budget-calls', '#chain-budget-cost'].forEach((selector) => {
      const node = $(selector);
      if (!node) return;
      node.addEventListener('input', () => {
        // Смена бюджета сбрасывает подтверждение плана цепочки.
        appState.chainPendingConfirm = null;
        hideChainConfirm();
        updateChainRunButtons();
      });
    });
    const logoutBtn = $('#btn-logout');
    if (logoutBtn) logoutBtn.addEventListener('click', () => logout());
  }

  function init() {
    wireStaticHandlers();
    checkAuthGate().then((allowed) => {
      if (!allowed) return; // редирект на /login уже выполнен
      renderModes($('#modes-list'));
      window.addEventListener('hashchange', () => showSection(currentSectionName()));
      showSection(currentSectionName());
      loadLaunchChoices();
      api('api/state').then((state) => {
        applyAppState(state);
      }).catch((err) => {
        showToast(err.message, 'error');
      });
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
