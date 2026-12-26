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
  const CHAIN_POLL_INTERVAL_MS = 400;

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
    chains: [],
    chainSearch: '',
    chainDeleteId: null,
    // Подключения: верхний пикер и результат теста до сохранения.
    connectionTest: null,
    topPicker: null,
    // Мастер «Новый промпт» (один экран).
    newTask: null,
    newTaskRawText: null,
    priceCardPending: null,
    newPrompt: null,
    newVersions: [],
    newCurrentText: '',
    newCurrentVersionId: null,
    newPendingImprove: null,
    promptChoices: [],
    promptConnections: [],
    promptBusy: false,
    newSelectedVersion: null,
    newShowDiff: false,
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
      title: 'Быстрый просмотр (без ИИ, бесплатно)',
      description: 'Не вызывает модели и не улучшает промпт: показывает исходный текст и правила применения.',
      help: 'Бесплатный режим без вызовов моделей: никаких изменений текста и никакой оплаты.',
    },
    {
      id: 'PRO',
      title: 'Переписать текст промпта (GEPA)',
      description: 'Модель улучшает сам текст инструкции по критериям, но ответы на реальные задачи при этом не проверяются.',
      help: 'GEPA улучшает формулировки промпта по критериям текста и расходует токены модели рефлексии. Ответы на реальные задачи не проверяются.',
    },
    {
      id: 'DEEP',
      title: 'Проверка в деле (сравнение ответов)',
      description: 'Модель выполняет одинаковые задачи со старым и новым промптом, ответы сравниваются. Точнее, но дольше и расходует больше токенов.',
      help: 'GEPA выполняет одинаковые примеры со старым и новым промптом и сравнивает ответы. Дольше и дороже, зато проверяет результат на деле.',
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

  function showSection(name, options) {
    const opts = options || {};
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
    if (opts.scroll !== false) window.scrollTo({ top: 0, behavior: 'auto' });
    onSectionShown(name);
  }

  function onSectionShown(name) {
    if (name === 'new') {
      loadPromptModelChoices();
      mountStaticHelp();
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
          'data-testid': 'example-chip',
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

      appendChildren(card, [
        el('label', { for: fieldId },
          el('strong', { text: 'Вопрос ' + (index + 1) + ' из ' + questions.length + '. ' }),
          question.text || ''),
        el('div', { class: 'row-gap' },
          question.required ? badge('Обязательный', 'warn') : badge('Необязательный', 'muted')),
        control,
        question.hint ? el('p', { class: 'field-hint', text: question.hint }) : null,
        el('div', { class: 'question-actions' }, noneBtn),
        noneNote,
      ]);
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
  // 7б. «Новый промпт»: сырьё → ИИ-модель → готовый промпт (model-first)
  // ============================================================

  function promptChoiceValue(choice) {
    return String(choice.connection_id || '') + '|' + String(choice.model_id || '');
  }

  function parsePromptChoiceValue(value) {
    const text = String(value || '');
    const idx = text.indexOf('|');
    if (idx <= 0) return null;
    return { connection_id: text.slice(0, idx), model_id: text.slice(idx + 1) };
  }

  function promptChoiceByValue(value) {
    const target = String(value || '');
    return (appState.promptChoices || []).find((choice) => promptChoiceValue(choice) === target) || null;
  }

  function selectedPromptChoice() {
    const select = $('#prompt-gen-model');
    return select ? promptChoiceByValue(select.value) : null;
  }

  function promptChoiceText(choice) {
    const parts = [choice.model_id || '?', choice.connection_name || choice.connection_id || ''];
    if (choice.context_window !== null && choice.context_window !== undefined) {
      parts.push('контекст ' + formatTokenCount(choice.context_window) + ' токенов');
    } else {
      parts.push('контекст не сообщается');
    }
    if (choice.price_state === 'declared') {
      parts.push('цена: вход ' + fmtUsd(choice.price_input_per_1m) + ' / выход ' + fmtUsd(choice.price_output_per_1m) + ' за 1 млн');
      return parts.join(' · ');
    }
    return parts.join(' · ') + ' · цена не задана';
  }

  function updatePromptModelMeta() {
    const meta = $('#prompt-model-meta');
    if (!meta) return;
    const choice = selectedPromptChoice();
    if (!choice) {
      meta.textContent = 'Нет подключённых моделей — откройте «Модели и подключения» и добавьте модель.';
      return;
    }
    const ctx = (choice.context_window !== null && choice.context_window !== undefined)
      ? 'Контекст: ' + formatTokenCount(choice.context_window) + ' токенов'
      : 'Контекст: не сообщается провайдером';
    const price = choice.price_state === 'declared'
      ? 'цена за 1 млн: вход ' + fmtUsd(choice.price_input_per_1m) + ', выход ' + fmtUsd(choice.price_output_per_1m)
      : 'Цена не задана — укажите её один раз при выборе, она сохранится для этой модели';
    meta.textContent = ctx + ' · ' + price;
  }

  function updateActiveModelBadge() {
    const badge = $('#active-model-badge');
    if (!badge) return;
    clear(badge);
    const choice = selectedPromptChoice();
    if (!choice) {
      badge.classList.add('is-empty');
      badge.append(el('span', { class: 'model-indicator-label', text: 'Модель не выбрана' }));
      const link = el('button', {
        class: 'btn btn-ghost btn-small', type: 'button', text: 'Подключить',
        onclick: () => { window.location.hash = '#providers'; },
      });
      badge.append(link);
      return;
    }
    badge.classList.remove('is-empty');
    const text = 'Модель: ' + (choice.model_id || '—')
      + (choice.connection_name ? ' · ' + choice.connection_name : '');
    badge.append(el('span', { class: 'model-indicator-label', text: text }));
  }

  function populatePromptModelSelect(choices, preferredValue) {
    const select = $('#prompt-gen-model');
    if (!select) return;
    const usable = (choices || []).filter((choice) => !choice.demo && !choiceDisabledReason(choice));
    const previous = preferredValue || select.value;
    clear(select);
    if (!usable.length) {
      select.append(el('option', { value: '', text: 'Нет доступных моделей — подключите модель' }));
      select.disabled = true;
      updatePromptModelMeta();
      updateActiveModelBadge();
      return;
    }
    select.disabled = false;
    usable.forEach((choice) => {
      select.append(el('option', { value: promptChoiceValue(choice), text: promptChoiceText(choice) }));
    });
    let chosenValue = '';
    if (previous && usable.some((choice) => promptChoiceValue(choice) === previous)) {
      chosenValue = previous;
    } else {
      const roleChoice = usable.find((choice) => Array.isArray(choice.roles) && choice.roles.indexOf('prompt_generator_model') !== -1);
      const primary = usable.find((choice) => choice.is_primary === true);
      const fallback = roleChoice || primary || usable[0];
      chosenValue = fallback ? promptChoiceValue(fallback) : '';
    }
    select.value = chosenValue;
    updatePromptModelMeta();
    updateActiveModelBadge();
  }

  const PROMPT_CHOICES_CACHE_MS = 30000;
  let promptChoicesCache = { at: 0, data: null };
  let promptChoicesInflight = null;

  function mergePromptChoices(registryChoices, providerChoices) {
    const map = new Map();
    (providerChoices || []).forEach((choice) => {
      if (!choice || !choice.model_id) return;
      map.set(promptChoiceValue(choice), Object.assign({}, choice));
    });
    (registryChoices || []).forEach((choice) => {
      if (!choice || !choice.model_id) return;
      const key = promptChoiceValue(choice);
      const existing = map.get(key);
      if (!existing) {
        map.set(key, Object.assign({}, choice));
        return;
      }
      const registryDeclared = choice.price_state === 'declared';
      const merged = Object.assign({}, existing, choice);
      merged.connection_name = choice.connection_name || existing.connection_name;
      merged.is_primary = Boolean(choice.is_primary || existing.is_primary);
      merged.roles = (Array.isArray(choice.roles) && choice.roles.length) ? choice.roles : (existing.roles || []);
      merged.model_enabled = choice.model_enabled !== false && existing.model_enabled !== false;
      merged.enabled = choice.enabled !== false && existing.enabled !== false;
      merged.demo = Boolean(choice.demo || existing.demo);
      merged.adapter_supported = existing.adapter_supported !== false && choice.adapter_supported !== false;
      merged.context_window = (existing.context_window !== null && existing.context_window !== undefined)
        ? existing.context_window : choice.context_window;
      if (registryDeclared) {
        merged.price_state = 'declared';
        merged.price_input_per_1m = choice.price_input_per_1m;
        merged.price_output_per_1m = choice.price_output_per_1m;
      } else if (existing.price_state !== 'declared') {
        merged.price_state = 'unknown';
        merged.price_input_per_1m = null;
        merged.price_output_per_1m = null;
      }
      map.set(key, merged);
    });
    return Array.from(map.values());
  }

  async function fetchPromptChoices(forceRefresh) {
    const now = Date.now();
    if (!forceRefresh && promptChoicesCache.data && (now - promptChoicesCache.at) < PROMPT_CHOICES_CACHE_MS) {
      return promptChoicesCache.data;
    }
    if (!forceRefresh && promptChoicesInflight) return promptChoicesInflight;
    const load = (async () => {
      const providerPath = 'api/prompt-model-choices' + (forceRefresh ? '?refresh=1' : '');
      const results = await Promise.allSettled([
        api(providerPath, { method: 'POST', body: {} }),
        api('api/launch/choices'),
      ]);
      const providerOk = results[0].status === 'fulfilled';
      const registryOk = results[1].status === 'fulfilled';
      if (!providerOk && !registryOk) {
        throw (results[1].reason || results[0].reason || new Error('Список моделей недоступен.'));
      }
      const providerData = providerOk ? (results[0].value || {}) : {};
      const registryData = registryOk ? (results[1].value || {}) : {};
      const choices = mergePromptChoices(registryData.choices || [], providerData.choices || []);
      let warning = '';
      if (providerOk && providerData.warning) warning = String(providerData.warning);
      else if (!providerOk || providerData.stale) {
        warning = 'Не удалось обновить список у провайдера — показаны сохранённые модели';
      }
      return { choices, warning };
    })();
    if (!forceRefresh) promptChoicesInflight = load;
    try {
      const data = await load;
      promptChoicesCache = { at: Date.now(), data };
      return data;
    } finally {
      if (promptChoicesInflight === load) promptChoicesInflight = null;
    }
  }

  function showPromptModelsStatus(message) {
    const status = $('#prompt-model-refresh-status');
    if (!status) return;
    if (!message) {
      status.hidden = true;
      status.textContent = '';
      return;
    }
    status.hidden = false;
    status.textContent = String(message);
  }

  async function loadPromptModelChoices(preferredValue, forceRefresh) {
    const select = $('#prompt-gen-model');
    if (select && !(appState.promptChoices || []).length) {
      clear(select);
      select.append(el('option', { value: '', text: 'Загружаем модели подключений…' }));
    }
    try {
      const data = await fetchPromptChoices(Boolean(forceRefresh));
      appState.promptChoices = data.choices || [];
      showPromptModelsStatus(data.warning || '');
      populatePromptModelSelect(appState.promptChoices, preferredValue);
      return data;
    } catch (err) {
      if ((appState.promptChoices || []).length) {
        showPromptModelsStatus('Не удалось обновить список: ' + err.message);
        populatePromptModelSelect(appState.promptChoices, preferredValue);
        return null;
      }
      if (select) {
        clear(select);
        select.append(el('option', { value: '', text: 'Не удалось загрузить модели: ' + err.message }));
        select.disabled = true;
      }
      updateActiveModelBadge();
      return null;
    }
  }

  async function refreshPromptModels() {
    const btn = $('#btn-refresh-prompt-models');
    if (!btn || btn.disabled) return;
    const select = $('#prompt-gen-model');
    btn.disabled = true;
    showPromptModelsStatus('Обновляем список моделей у провайдера…');
    try {
      const data = await loadPromptModelChoices(select ? select.value : '', true);
      if (data && data.warning) {
        showPromptModelsStatus(data.warning);
      } else if (data) {
        const usable = (appState.promptChoices || []).filter((choice) => !choice.demo && !choiceDisabledReason(choice));
        showPromptModelsStatus('Список обновлён: доступно моделей — ' + usable.length);
        window.setTimeout(() => {
          const status = $('#prompt-model-refresh-status');
          if (status && status.textContent.indexOf('Список обновлён') === 0) showPromptModelsStatus('');
        }, 4500);
      }
      updatePromptModelMeta();
      updateActiveModelBadge();
    } catch (err) {
      showPromptModelsStatus('Не удалось обновить список: ' + err.message);
    } finally {
      btn.disabled = false;
    }
  }

  function selectedPromptQuality() {
    const checked = document.querySelector('input[name="prompt-quality"]:checked');
    const value = checked ? checked.value : 'pro';
    return value === 'fast' ? 'fast' : 'pro';
  }

  function resetNewPlanForQualityChange() {
    const slot = $('#new-budget-slot');
    if (slot) clear(slot);
    appState.newPendingImprove = null;
    const host = $('#prompt-result-slot');
    if (host) {
      const card = host.querySelector('[data-testid="price-required-card"]');
      if (card) card.remove();
    }
  }

  function setGenerateBusy(busy) {
    const btn = $('#btn-submit-task');
    if (!btn) return;
    btn.disabled = Boolean(busy);
    btn.textContent = busy ? 'Создаём промпт…' : 'Создать промпт';
    const note = $('#generate-ai-note');
    if (note) {
      note.textContent = busy
        ? 'Модель пишет промпт — это может занять несколько секунд…'
        : 'Один клик — и модель напишет готовый промпт.';
    }
  }

  function updateNewTaskHash(taskId) {
    const node = $('#new-task-hash');
    if (!node) return;
    if (!taskId) {
      node.hidden = true;
      node.textContent = '';
      return;
    }
    node.hidden = false;
    node.textContent = 'ID задачи: ' + taskId;
  }

  function ensureBudgetSlot() {
    let slot = $('#new-budget-slot');
    if (slot) return slot;
    const results = $('#prompt-result-slot');
    if (!results) return null;
    slot = el('div', { id: 'new-budget-slot' });
    results.append(slot);
    return slot;
  }

  function clearBudgetConfirm() {
    const slot = $('#new-budget-slot');
    if (slot) clear(slot);
  }

  function priceSourceUrl(connectionId) {
    const conn = (appState.promptConnections || []).find((item) => item.id === connectionId);
    const provider = String((conn && conn.provider) || '').toLowerCase();
    if (provider === 'mistral') return 'https' + '://docs.mistral.ai/inference/pricing';
    if (provider === 'openrouter') return 'https' + '://openrouter.ai/models';
    if (provider === 'openai') return 'https' + '://openai.com/api/pricing';
    if (provider === 'deepseek') return 'https' + '://api-docs.deepseek.com/quick_start/pricing';
    return '';
  }

  function renderNewBudgetConfirm(planned, pending) {
    const slot = ensureBudgetSlot();
    if (!slot) return;
    clear(slot);
    const box = el('div', { class: 'budget-confirm', 'data-testid': 'budget-confirm' });
    box.append(el('div', { class: 'budget-title', text: 'Подтвердите платный запрос к модели' }));
    const roles = Array.isArray(planned && planned.roles) ? planned.roles : [];
    const role = roles[0] || {};
    const details = [];
    if (role.model_id) details.push('Модель: ' + role.model_id);
    if (role.price_state === 'declared') {
      details.push('Заявленная цена за 1 млн: вход '
        + (role.price_input === null || role.price_input === undefined ? 'неизвестна' : fmtUsd(role.price_input))
        + ', выход ' + (role.price_output === null || role.price_output === undefined ? 'неизвестна' : fmtUsd(role.price_output)));
    }
    const maxCalls = planned && planned.budget && planned.budget.max_calls;
    if (maxCalls) details.push('Запланировано вызовов модели: ' + maxCalls);
    const bodyQuality = pending && pending.body && pending.body.quality;
    if (bodyQuality === 'pro' && pending.body && pending.body.improve !== true) {
      details.push('Режим «Профессионально»: черновик + самокритика (2 прохода)');
    } else if (bodyQuality === 'fast' && pending && pending.body && pending.body.improve !== true) {
      details.push('Режим «Быстро»: 1 проход');
    }
    details.push('Стоимость зависит от длины ответа; гарантированного жёсткого лимита нет.');
    box.append(el('div', { class: 'budget-details', text: details.join(' · ') }));
    const actions = el('div', { class: 'budget-actions' });
    const confirmBtn = el('button', {
      class: 'btn btn-primary', type: 'button',
      'data-testid': 'confirm-paid-btn', text: pending.kind === 'improve' ? 'Подтвердить и улучшить' : 'Подтвердить и создать',
    });
    confirmBtn.addEventListener('click', async () => {
      confirmBtn.disabled = true;
      box.append(el('p', { class: 'muted small', id: 'prompt-gen-status', 'data-testid': 'prompt-gen-status', text: 'Отправляем запрос к модели…' }));
      try {
        const prompt = await api('api/tasks/' + encodeURIComponent(pending.taskId) + '/prompt', {
          method: 'POST',
          body: Object.assign({}, pending.body, { confirm_paid: true, confirm_hash: pending.hash }),
        });
        clearBudgetConfirm();
        if (pending.kind === 'improve') applyImprovedPrompt(prompt);
        else handlePromptSuccess(prompt, { selection: pending.selection });
      } catch (err) {
        clearBudgetConfirm();
        handlePromptError(err, pending);
      } finally {
        confirmBtn.disabled = false;
      }
    });
    actions.append(confirmBtn,
      el('button', {
        class: 'btn btn-ghost', type: 'button', text: 'Отмена',
        onclick: () => { appState.newPendingImprove = null; clearBudgetConfirm(); },
      }));
    box.append(actions);
    slot.append(box);
  }

  function buildPriceEstimateText(priceIn, priceOut, passes) {
    const estInput = 3000;
    const estOutput = 1000;
    const calls = passes === 2 ? 2 : 1;
    const cost = ((priceIn * estInput + priceOut * estOutput) / 1000000) * calls;
    const label = calls === 2
      ? 'Два запроса промпта (черновик + самокритика, примерно до 4 000 токенов каждый)'
      : 'Один запрос промпта (примерно до 4 000 токенов)';
    return label + ' будет стоить ориентировочно до $'
      + cost.toFixed(4) + ' (оценка, не точный чек)';
  }

  function findPriceRequiredCard() {
    return document.querySelector('#prompt-result-slot [data-testid="price-required-card"], .prompt-result [data-testid="price-required-card"]');
  }

  function setPriceCardMode(card, pending) {
    if (!card) return;
    const saveBtn = card.querySelector('[data-testid="save-prompt-model-price"], [data-testid="save-price-and-run"]');
    const note = card.querySelector('[data-testid="price-card-mode-note"]');
    const title = card.querySelector('#price-title-label');
    const lead = card.querySelector('[data-testid="price-card-lead"]');
    const modelId = card.getAttribute('data-model-id') || '—';
    if (title) {
      // «?» живёт внутри span заголовка последним узлом — сохраняем его при смене режима.
      const tip = title.querySelector('.help-tip');
      clear(title);
      if (pending) {
        title.append('Укажите цену модели ', el('code', { class: 'mono', text: modelId }), ' — и ИИ сразу начнёт работу');
      } else {
        title.append('Для модели ', el('code', { class: 'mono', text: modelId }), ' цена пока не задана');
      }
      if (tip) title.append(tip);
    }
    if (pending) {
      if (lead) lead.textContent = 'Провайдер не сообщил цену автоматически. Укажите стоимость за 1 млн токенов один раз — она сохранится для этой модели. Это защита бюджета: без цены платный вызов не выполняется.';
      appState.priceCardPending = pending;
      if (saveBtn) {
        saveBtn.setAttribute('data-testid', 'save-price-and-run');
        saveBtn.textContent = 'Сохранить цену и запустить';
      }
      if (note) note.textContent = 'После сохранения цены приложение запросит подтверждение плана — без скрытой оплаты.';
    } else {
      appState.priceCardPending = null;
      if (saveBtn) {
        saveBtn.setAttribute('data-testid', 'save-prompt-model-price');
        saveBtn.textContent = 'Сохранить цену';
      }
      if (note) note.textContent = 'Цена сохранится для этой модели; цена и модель по умолчанию в подключении не изменятся. Генерация сама не запустится.';
      if (lead) lead.textContent = 'Укажите цену за 1 млн токенов — она сохранится для этой модели, а цена и модель по умолчанию в подключении не изменятся.';
    }
  }

  function renderPromptEmptyState() {
    const slot = $('#prompt-result-slot');
    if (!slot) return;
    clear(slot);
    const state = el('div', { class: 'prompt-empty-state panel', id: 'prompt-empty-state', 'data-help-id': 'new-empty' },
      el('h3', { class: 'section-title', text: 'Здесь появится готовый промпт' }),
      el('p', { class: 'muted', text: 'Опишите задачу слева и нажмите «Создать промпт» — выбранная модель напишет результат без анкеты и обязательных вопросов.' }));
    slot.append(state);
    if (window.GepaHelp) GepaHelp.attachSection(state, SECTION_HELP.newEmpty);
  }

  function restorePromptEmptyStateIfNeeded() {
    const slot = $('#prompt-result-slot');
    if (!slot) return;
    if (!slot.children.length) renderPromptEmptyState();
  }

  function renderPriceRequiredCard(errorData, pending) {
    const modelId = String((errorData && errorData.model_id) || '');
    const connectionId = String((errorData && errorData.connection_id) || '');
    const existing = findPriceRequiredCard();
    if (existing && modelId && existing.getAttribute('data-model-id') === modelId
        && existing.getAttribute('data-connection-id') === connectionId) {
      // Та же модель: не пересоздаём карточку, чтобы не потерять уже введённые цены.
      setPriceCardMode(existing, pending || null);
      const status = existing.querySelector('[data-testid="price-card-status"]');
      if (status && pending) status.textContent = '';
      return;
    }
    if (existing) existing.remove();
    let host = null;
    let keepExistingResult = false;
    const hasResult = Boolean($('#prompt-result-slot .prompt-result'));
    if (hasResult && ((pending && pending.kind === 'improve') || !pending)) {
      host = ensureBudgetSlot();
      keepExistingResult = true;
    }
    if (!host) {
      host = $('#prompt-result-slot');
      if (!host) return;
      clear(host);
    } else if (!keepExistingResult) {
      clear(host);
    }
    const card = el('div', {
      class: 'price-required-card panel',
      'data-testid': 'price-required-card',
      'data-model-id': modelId,
      'data-connection-id': connectionId,
    });
    const title = el('h4', { class: 'section-title price-required-title', 'data-help-title': 'price-required-title' },
      el('span', { class: 'label-with-help', id: 'price-title-label' }));
    card.append(title);
    card.append(el('p', { class: 'muted', 'data-testid': 'price-card-lead', text: pending ?
      'Провайдер не сообщил цену автоматически. Укажите стоимость за 1 млн токенов один раз — она сохранится для этой модели. Это защита бюджета: без цены платный вызов не выполняется.'
      : 'Укажите цену за 1 млн токенов — она сохранится для этой модели, а цена и модель по умолчанию в подключении не изменятся.' }));
    const priceUrl = priceSourceUrl(connectionId);
    if (priceUrl) {
      const link = el('p', { class: 'small' },
        el('a', { href: priceUrl, target: '_blank', rel: 'noopener', text: 'Посмотреть прайс провайдера' }));
      card.append(link);
    }
    const grid = el('div', { class: 'price-grid' });
    const inId = 'price-in-' + uidPart(modelId);
    const outId = 'price-out-' + uidPart(modelId);
    const inInput = el('input', {
      class: 'input', type: 'number', min: '0', step: '0.0001', inputmode: 'decimal',
      id: inId, 'data-testid': 'price-input-in', placeholder: 'Например, 0.5',
    });
    const outInput = el('input', {
      class: 'input', type: 'number', min: '0', step: '0.0001', inputmode: 'decimal',
      id: outId, 'data-testid': 'price-input-out', placeholder: 'Например, 1.5',
    });
    grid.append(
      el('div', { class: 'field' }, el('label', { for: inId }, 'Вход ($ за 1M токенов)'), inInput),
      el('div', { class: 'field' }, el('label', { for: outId }, 'Выход ($ за 1M токенов)'), outInput));
    card.append(grid);
    const pricePasses = (pending && pending.kind === 'improve') ? 1 : (selectedPromptQuality() === 'pro' ? 2 : 1);
    const estimate = el('div', {
      class: 'price-estimate-badge', 'data-testid': 'price-estimate',
      text: 'Введите обе цены, чтобы увидеть оценку стоимости запроса.',
    });
    card.append(estimate);
    card.append(el('p', {
      class: 'field-hint', 'data-testid': 'price-passes-note',
      text: pricePasses === 2
        ? 'Режим «Профессионально»: 2 вызова модели (черновик + самокритика).'
        : 'Будет 1 вызов модели.',
    }));
    const updateEstimate = () => {
      const pin = parseNumericField(inInput.value);
      const pout = parseNumericField(outInput.value);
      if (pin.error || pout.error || pin.value === null || pout.value === null) {
        estimate.textContent = 'Введите обе цены, чтобы увидеть оценку стоимости запроса.';
        return;
      }
      estimate.textContent = buildPriceEstimateText(Math.max(0, pin.value), Math.max(0, pout.value), pricePasses);
    };
    inInput.addEventListener('input', updateEstimate);
    outInput.addEventListener('input', updateEstimate);
    const actions = el('div', { class: 'price-actions' });
    const saveBtn = el('button', {
      class: 'btn btn-primary', type: 'button',
      'data-testid': pending ? 'save-price-and-run' : 'save-prompt-model-price',
      text: pending ? 'Сохранить цену и запустить' : 'Сохранить цену',
    });
    const modeNote = el('p', { class: 'field-hint', 'data-testid': 'price-card-mode-note' });
    const cardStatus = el('p', { class: 'muted small', role: 'status', 'aria-live': 'polite', 'data-testid': 'price-card-status' });
    saveBtn.addEventListener('click', async () => {
      const pin = parseNumericField(inInput.value);
      const pout = parseNumericField(outInput.value);
      if (pin.error || pout.error || pin.value === null || pout.value === null) {
        cardStatus.textContent = pin.error || pout.error || 'Укажите обе цены (вход и выход) за 1M токенов.';
        return;
      }
      if (pin.value < 0 || pout.value < 0) {
        cardStatus.textContent = 'Цены не могут быть отрицательными.';
        return;
      }
      saveBtn.disabled = true;
      cardStatus.textContent = 'Сохраняем цену…';
      try {
        await savePromptModelPrice(connectionId, modelId, pin.value, pout.value);
        cardStatus.textContent = 'Цена сохранена.';
        const select = $('#prompt-gen-model');
        await loadPromptModelChoices(select ? select.value : '', true);
        updatePromptModelMeta();
        // Пока цена сохранялась, мог прийти ответ 400 на уже отправленный
        // запрос — тогда карточка переключилась в режим продолжения.
        const activePending = appState.priceCardPending || null;
        const liveCard = findPriceRequiredCard();
        if (liveCard) liveCard.remove();
        appState.priceCardPending = null;
        if (activePending) {
          cardStatus.textContent = 'Цена сохранена. Запрашиваем модель…';
          await retryPromptAfterPrice(activePending, modelId);
        } else {
          restorePromptEmptyStateIfNeeded();
          updatePromptModelMeta();
          updateActiveModelBadge();
        }
      } catch (err) {
        cardStatus.textContent = 'Не удалось сохранить цену: ' + err.message;
        saveBtn.disabled = false;
      }
    });
    actions.append(saveBtn);
    card.append(actions, modeNote, cardStatus);
    host.append(card);
    setPriceCardMode(card, pending || null);
    updateEstimate();
    mountElementHelp(card, 'new-price');
  }

  async function savePromptModelPrice(connectionId, modelId, priceIn, priceOut) {
    const modelPath = 'api/connections/' + encodeURIComponent(connectionId)
      + '/models/' + encodeURIComponent(modelId);
    const payload = { price_input_per_1m: priceIn, price_output_per_1m: priceOut };
    try {
      return await api(modelPath, { method: 'PATCH', body: payload });
    } catch (err) {
      if (!err || err.status !== 404) throw err;
    }
    // Модель ещё не в реестре — ленивая регистрация через POST /models и повторный PATCH цены.
    try {
      await api('api/connections/' + encodeURIComponent(connectionId) + '/models', {
        method: 'POST', body: { model_id: modelId },
      });
    } catch (err2) {
      const msg = (err2 && err2.message) || '';
      const already = err2 && (err2.status === 400 || err2.status === 409)
        && /уже есть|уже существует|already/i.test(msg);
      if (!already) throw err2;
    }
    return await api(modelPath, { method: 'PATCH', body: payload });
  }

  function maybeShowPromptPriceCard() {
    const existing = findPriceRequiredCard();
    if (existing) {
      existing.remove();
      appState.priceCardPending = null;
    }
    if (appState.promptBusy) return;
    const choice = selectedPromptChoice();
    if (!choice || choice.demo) {
      restorePromptEmptyStateIfNeeded();
      return;
    }
    if (choice.price_state === 'declared') {
      restorePromptEmptyStateIfNeeded();
      return;
    }
    renderPriceRequiredCard({ model_id: choice.model_id, connection_id: choice.connection_id }, null);
  }

  async function retryPromptAfterPrice(pending, modelId) {
    if (pending && pending.kind === 'improve') {
      await improveNewPrompt(null, null, {});
      return;
    }
    const raw = (pending && pending.userText) || ($('#request-text') ? $('#request-text').value.trim() : '');
    await runModelPromptFromRaw(raw, {});
  }

  function handlePromptSuccess(prompt, meta) {
    appState.newPrompt = prompt;
    appState.newCurrentText = prompt.prompt_text || '';
    appState.newCurrentVersionId = prompt.version_id || null;
    appState.promptVersionId = prompt.version_id || null;
    appState.newSelectedVersion = null;
    appState.newShowDiff = false;
    if (appState.newTask && appState.newTask.task_id) {
      appState.generated[appState.newTask.task_id] = prompt;
    }
    clearBudgetConfirm();
    renderNewPromptResult();
    if (appState.newTask && appState.newTask.task_id) loadNewVersions(appState.newTask.task_id);
    updateNewTaskHash(appState.newTask ? appState.newTask.task_id : '');
  }

  async function postPromptWithConfirm(body, taskId, opts) {
    const options = opts || {};
    try {
      const prompt = await api('api/tasks/' + encodeURIComponent(taskId) + '/prompt', {
        method: 'POST', body,
      });
      return prompt;
    } catch (err) {
      if ((err.status === 403 || err.status === 409) && err.data && err.data.planned) {
        const planned = err.data.planned;
        if (options.autoConfirm) {
          return await api('api/tasks/' + encodeURIComponent(taskId) + '/prompt', {
            method: 'POST',
            body: Object.assign({}, body, { confirm_paid: true, confirm_hash: planned.hash }),
          });
        }
        const pending = {
          kind: options.kind || 'generate',
          hash: planned.hash,
          body,
          taskId,
          selection: options.selection || null,
          userText: options.userText || '',
        };
        if (pending.kind === 'improve') appState.newPendingImprove = pending;
        renderNewBudgetConfirm(planned, pending);
        return null;
      }
      throw err;
    }
  }

  function promptChoiceIsDeclared(selection) {
    if (!selection) return false;
    const key = String(selection.connection_id || '') + '|' + String(selection.model_id || '');
    const choice = (appState.promptChoices || []).find((item) => promptChoiceValue(item) === key);
    return Boolean(choice && choice.price_state === 'declared');
  }

  function handlePromptError(err, pending) {
    const data = err && err.data ? err.data : {};
    if (data.code === 'UNKNOWN_MODEL_PRICE') {
      // Цена уже сохранена (например, пока запрос был в пути) — ответ устарел:
      // повторяем один раз с актуальной ценой, не открывая карточку заново.
      const kind = (pending && pending.kind) || 'generate';
      if (kind !== 'improve' && pending && pending.selection
          && !pending.priceRetried && promptChoiceIsDeclared(pending.selection)) {
        const again = Object.assign({}, pending, { priceRetried: true });
        runModelPromptFromRaw(again.userText || ($('#request-text') ? $('#request-text').value.trim() : ''), again);
        return;
      }
      renderPriceRequiredCard(data, pending || { kind: 'generate', userText: '' });
      return;
    }
    if (data.code === 'NO_MODEL_SELECTED') {
      showPromptError('Выберите подключённую модель для генерации промпта.', pending);
      return;
    }
    if ((err && (err.status === 403 || err.status === 409)) && data.planned) {
      const planned = data.planned;
      const p = {
        kind: (pending && pending.kind) || 'generate',
        hash: planned.hash,
        body: (pending && pending.body) || {},
        taskId: (pending && pending.taskId) || (appState.newTask && appState.newTask.task_id),
        selection: pending && pending.selection,
        userText: pending && pending.userText,
      };
      renderNewBudgetConfirm(planned, p);
      return;
    }
    const detail = (err && err.message) || 'Не удалось получить ответ модели.';
    showPromptError(detail, pending);
  }

  function removeBudgetConfirmBoxes() {
    document.querySelectorAll('.budget-confirm').forEach((node) => node.remove());
    const slot = $('#new-budget-slot');
    if (slot) clear(slot);
  }

  function removePromptErrorCard() {
    const cards = document.querySelectorAll('[data-testid="prompt-error-card"]');
    if (!cards.length) return;
    cards.forEach((node) => node.remove());
    const errorSlot = $('#new-error');
    if (errorSlot) setInlineError(errorSlot, null);
    restorePromptEmptyStateIfNeeded();
  }

  function showPromptError(message, pending) {
    const slot = $('#prompt-result-slot');
    if (!slot) return;
    removeBudgetConfirmBoxes();
    appState.priceCardPending = null;
    const priceCard = findPriceRequiredCard();
    if (priceCard) priceCard.remove();
    if (pending && pending.kind === 'improve' && slot.querySelector('.prompt-result')) {
      clearBudgetConfirm();
      const host = ensureBudgetSlot();
      if (host) {
        host.append(errorBox('Не удалось улучшить промпт: ' + message));
        host.append(el('div', { class: 'row-gap' },
          el('button', {
            class: 'btn btn-primary btn-small', type: 'button', text: 'Повторить',
            'data-testid': 'retry-prompt-generate',
            onclick: () => improveNewPrompt(null, null, {}),
          }),
          el('button', {
            class: 'btn btn-ghost btn-small', type: 'button', text: 'Выбрать другую модель',
            onclick: () => { const sel = $('#prompt-gen-model'); if (sel) sel.focus(); },
          })));
      }
      return;
    }
    clear(slot);
    const card = el('div', { class: 'card panel', 'data-testid': 'prompt-error-card' },
      el('h3', { class: 'section-title', text: 'Не удалось получить промпт от модели' }),
      errorBox(message),
      el('div', { class: 'row-gap' },
        el('button', {
          class: 'btn btn-primary btn-small', type: 'button', text: 'Повторить',
          'data-testid': 'retry-prompt-generate',
          onclick: () => {
            if (pending && pending.kind === 'improve') improveNewPrompt(null, null, {});
            else runModelPromptFromRaw((pending && pending.userText) || ($('#request-text') ? $('#request-text').value.trim() : ''), {});
          },
        }),
        el('button', {
          class: 'btn btn-ghost btn-small', type: 'button', text: 'Выбрать другую модель',
          onclick: () => { const sel = $('#prompt-gen-model'); if (sel) sel.focus(); },
        })));
    slot.append(card);
    mountElementHelp(card, 'new-error-card');
  }

  async function runModelPromptFromRaw(userText, options) {
    const opts = options || {};
    const raw = String(userText || '').trim();
    const errSlot = $('#new-error');
    if (!raw) {
      setInlineError(errSlot, 'Введите хотя бы пару слов о задаче.');
      if ($('#request-text')) $('#request-text').focus();
      return;
    }
    if (appState.promptBusy) return;
    setInlineError(errSlot, null);
    const mode = $('#generator-kind') ? $('#generator-kind').value : 'provider';
    const select = $('#prompt-gen-model');
    let choice = selectedPromptChoice();
    if (!choice && select && select.value) {
      const parsed = parsePromptChoiceValue(select.value);
      if (parsed) choice = { connection_id: parsed.connection_id, model_id: parsed.model_id };
    }
    if (mode === 'provider' && !choice) {
      // Список моделей мог ещё грузиться — дожидаемся его, чтобы не терять выбор.
      await loadPromptModelChoices(select ? select.value : '');
      choice = selectedPromptChoice();
      if (!choice && select && select.value) {
        const parsed = parsePromptChoiceValue(select.value);
        if (parsed) choice = { connection_id: parsed.connection_id, model_id: parsed.model_id };
      }
    }
    if (mode === 'provider' && !choice) {
      setInlineError(errSlot, 'Выберите подключённую модель или добавьте её в разделе «Модели и подключения».');
      return;
    }
    appState.promptBusy = true;
    setGenerateBusy(true);
    clearBudgetConfirm();
    removeBudgetConfirmBoxes();
    removePromptErrorCard();
    const existingPriceCard = findPriceRequiredCard();
    if (existingPriceCard) existingPriceCard.remove();
    try {
      // Повтор для того же текста задачи переиспользует уже созданную задачу —
      // дублей в истории не появляется, а версия добавится к ней же.
      const reuseTask = Boolean(appState.newTask && appState.newTask.task_id
        && appState.newTaskRawText === raw);
      let state;
      if (reuseTask) {
        state = appState.newTask;
        appState.currentTaskId = state.task_id;
        updateNewTaskHash(state.task_id);
      } else {
        state = await api('api/tasks', {
          method: 'POST',
          body: {
            raw_request: raw,
            analysis_kind: ($('#analysis-kind') && $('#analysis-kind').value) || 'rule',
          },
        });
        appState.newTask = state;
        appState.newTaskRawText = raw;
        appState.currentTaskId = state.task_id;
        clear($('#task-state'));
        const taskState = $('#task-state');
        if (taskState) taskState.hidden = true;
        updateNewTaskHash(state.task_id);
      }
      if (mode === 'template') {
        const prompt = await api('api/tasks/' + encodeURIComponent(state.task_id) + '/prompt', {
          method: 'POST',
          body: { generator: 'template', allow_not_ready: true },
        });
        handlePromptSuccess(prompt, { selection: null });
        return;
      }
      const quality = selectedPromptQuality();
      const body = { generator: 'provider', quality: quality };
      const selection = { connection_id: choice.connection_id, model_id: choice.model_id };
      body.selection = selection;
      const pending = { kind: 'generate', userText: raw, selection: selection };
      const prompt = await postPromptWithConfirm(body, state.task_id, {
        autoConfirm: Boolean(opts.autoConfirm),
        selection: selection,
        userText: raw,
        kind: 'generate',
      });
      if (prompt) handlePromptSuccess(prompt, { selection: selection });
    } catch (err) {
      appState.promptBusy = false;
      const parsed = choice ? { connection_id: choice.connection_id, model_id: choice.model_id } : null;
      handlePromptError(err, {
        kind: 'generate', userText: raw, selection: parsed,
        priceRetried: Boolean(opts.priceRetried),
      });
    } finally {
      appState.promptBusy = false;
      setGenerateBusy(false);
    }
  }

  function extractModelFromNote(note) {
    const m = /моделью\s+([^\s,;(]+)/i.exec(String(note || ''));
    return m ? m[1] : '';
  }

  function versionSourceInfo(version) {
    const source = version && version.source ? String(version.source) : '';
    if (source === 'model') {
      let modelId = extractModelFromNote(version.note || '');
      if (!modelId && appState.newPrompt && appState.newPrompt.version_id === version.version_id) {
        modelId = appState.newPrompt.model_id || '';
      }
      return { isModel: true, isTemplate: false, modelId: modelId, text: 'ИИ' + (modelId ? ' (' + modelId + ')' : '') };
    }
    if (source === 'template') {
      return { isModel: false, isTemplate: true, modelId: '', text: 'Без ИИ · шаблон' };
    }
    return { isModel: false, isTemplate: false, modelId: '', text: 'вручную' };
  }

  function applyImprovedPrompt(prompt) {
    appState.newPrompt = prompt;
    appState.newCurrentText = prompt.prompt_text || '';
    appState.newCurrentVersionId = prompt.version_id || null;
    appState.promptVersionId = prompt.version_id || null;
    appState.newSelectedVersion = null;
    appState.newShowDiff = true;
    if (appState.newTask && appState.newTask.task_id) {
      appState.generated[appState.newTask.task_id] = prompt;
    }
    renderNewPromptResult();
    if (appState.newTask && appState.newTask.task_id) loadNewVersions(appState.newTask.task_id);
  }

  async function improveNewPrompt(btn, feedback, options) {
    const opts = options || {};
    const taskId = appState.newTask && appState.newTask.task_id;
    if (!taskId) {
      setInlineError($('#new-error'), 'Сначала создайте промпт из сырья.');
      return;
    }
    if (appState.promptBusy) return;
    clearBudgetConfirm();
    const choice = selectedPromptChoice();
    if (!choice) {
      setInlineError($('#new-error'), 'Выберите модель для улучшения промпта.');
      return;
    }
    const selection = { connection_id: choice.connection_id, model_id: choice.model_id };
    const improveNoteEl = document.querySelector('[data-testid="improve-note"]');
    const improveNote = improveNoteEl && improveNoteEl.value ? improveNoteEl.value.trim() : '';
    const body = {
      generator: 'provider',
      selection: selection,
      improve: true,
      quality: 'fast',
      base_prompt_text: appState.newCurrentText || '',
      improve_note: improveNote || null,
    };
    appState.promptBusy = true;
    setGenerateBusy(true);
    if (feedback) feedback.textContent = 'Модель улучшает промпт…';
    if (btn) btn.disabled = true;
    try {
      const pending = { kind: 'improve', userText: ($('#request-text') ? $('#request-text').value.trim() : ''), selection: selection, body: body, taskId: taskId };
      const prompt = await postPromptWithConfirm(body, taskId, {
        autoConfirm: Boolean(opts.autoConfirm),
        kind: 'improve',
        selection: selection,
        userText: pending.userText,
      });
      if (prompt) {
        applyImprovedPrompt(prompt);
        const fb = document.querySelector('[data-testid="copy-feedback"]');
        if (fb) fb.textContent = 'Улучшено: сохранена новая версия.';
      }
    } catch (err) {
      appState.promptBusy = false;
      const pending = { kind: 'improve', userText: ($('#request-text') ? $('#request-text').value.trim() : ''), selection: selection, body: body, taskId: taskId };
      handlePromptError(err, pending);
    } finally {
      appState.promptBusy = false;
      setGenerateBusy(false);
      if (btn) btn.disabled = false;
    }
  }

  async function saveNewPrompt(btn, feedback) {
    const task = appState.newTask;
    const taskId = task && task.task_id;
    const text = appState.newCurrentText;
    if (!taskId || !text) return;
    btn.disabled = true;
    try {
      const version = await api('api/tasks/' + encodeURIComponent(taskId) + '/versions', {
        method: 'POST',
        body: { text: text, source: 'manual', note: 'Сохранено из мастера «Новый промпт»' },
      });
      await loadNewVersions(taskId);
      btn.textContent = 'Сохранено';
      if (feedback) feedback.textContent = 'Сохранено: версия №' + (version && version.version_number ? version.version_number : '');
      showToast('Промпт сохранён.', 'success');
    } catch (err) {
      if (feedback) feedback.textContent = 'Не удалось сохранить: ' + err.message;
      btn.disabled = false;
    }
  }

  async function copyNewPrompt(btn, feedback) {
    const text = appState.newCurrentText || '';
    const ok = await copyText(text);
    if (ok) {
      btn.textContent = 'Скопировано';
      if (feedback) feedback.textContent = 'Скопировано';
      window.setTimeout(() => { btn.textContent = 'Скопировать'; }, 2000);
    } else if (feedback) {
      feedback.textContent = 'Не удалось скопировать — выделите текст вручную.';
    }
  }

  async function loadNewVersions(taskId) {
    try {
      const data = await api('api/tasks/' + encodeURIComponent(taskId) + '/versions');
      appState.newVersions = (data && data.versions) || [];
      appState.versions = appState.newVersions;
      appState.versionsTaskId = taskId;
      renderVersionsList();
      renderVersionCompareControls();
      renderVersionExport();
      updateVersionEditorNote(appState.newPrompt || null);
      const status = $('#versions-status');
      if (status && !status.textContent) {
        status.textContent = 'Версий: ' + appState.newVersions.length + ' — выберите версию кликом.';
      }
      if (appState.newShowDiff) renderNewVersionDiff();
    } catch (err) {
      appState.newVersions = [];
      renderVersionsList();
      const status = $('#versions-status');
      if (status) status.textContent = 'Версии недоступны: ' + err.message;
    }
  }

  function currentVersionSourceBadgeInfo() {
    if (appState.newSelectedVersion) {
      const info = versionSourceInfo(appState.newSelectedVersion);
      if (info.isModel || info.isTemplate || appState.newSelectedVersion.source) return info;
    }
    const prompt = appState.newPrompt || {};
    const isModel = prompt.source === 'model' || prompt.version_source === 'model'
      || prompt.model_id || String(prompt.generation_method || '').indexOf('provider:') === 0;
    if (isModel) {
      const modelId = prompt.model_id || (extractModelFromNote(prompt.note || '')) || '';
      return { isModel: true, isTemplate: false, modelId: modelId, text: 'Написано моделью' + (modelId ? ' ' + modelId : ' (ИИ)') };
    }
    return { isTemplate: true, isModel: false, modelId: '', text: 'Без ИИ · шаблон' };
  }

  function updateResultSourceBadge() {
    const badge = document.querySelector('[data-testid="prompt-result"] .version-source-badge');
    if (!badge) return;
    const info = currentVersionSourceBadgeInfo();
    badge.className = 'version-source-badge ' + (info.isTemplate ? 'is-template' : (info.isModel ? 'is-model' : 'is-muted'));
    badge.textContent = info.text;
  }

  function assumptionsFromPrompt(prompt) {
    const result = [];
    if (Array.isArray(prompt && prompt.assumptions)) {
      prompt.assumptions.forEach((item) => {
        if (item !== null && item !== undefined && String(item).trim()) result.push(String(item).trim());
      });
    }
    const warnings = Array.isArray(prompt && prompt.warnings) ? prompt.warnings : [];
    warnings.forEach((warning) => {
      const text = String(warning || '').trim();
      if (/^Допущение модели:/i.test(text)) result.push(text.replace(/^Допущение модели:\s*/i, ''));
    });
    return result;
  }

  function otherWarnings(prompt) {
    const warnings = Array.isArray(prompt && prompt.warnings) ? prompt.warnings : [];
    return warnings.filter((warning) => !/^Допущение модели:/i.test(String(warning || '').trim())).filter((w) => String(w || '').trim());
  }

  function diffLines(prevText, currText) {
    const a = String(prevText || '').replace(/\r\n/g, '\n').split('\n');
    const b = String(currText || '').replace(/\r\n/g, '\n').split('\n');
    if (a.length > 220 || b.length > 220) {
      const maxLen = Math.max(a.length, b.length);
      const out = [];
      for (let i = 0; i < maxLen; i += 1) {
        if (a[i] === b[i]) out.push({ type: 'same', text: b[i] === undefined ? '' : b[i] });
        else {
          if (a[i] !== undefined) out.push({ type: 'del', text: a[i] });
          if (b[i] !== undefined) out.push({ type: 'add', text: b[i] });
        }
      }
      return out;
    }
    const n = a.length, m = b.length;
    const dp = Array.from({ length: n + 1 }, () => new Array(m + 1).fill(0));
    for (let i = n - 1; i >= 0; i -= 1) {
      for (let j = m - 1; j >= 0; j -= 1) {
        dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
      }
    }
    const out = [];
    let i = 0, j = 0;
    while (i < n && j < m) {
      if (a[i] === b[j]) { out.push({ type: 'same', text: a[i] }); i += 1; j += 1; }
      else if (dp[i + 1][j] >= dp[i][j + 1]) { out.push({ type: 'del', text: a[i] }); i += 1; }
      else { out.push({ type: 'add', text: b[j] }); j += 1; }
    }
    while (i < n) { out.push({ type: 'del', text: a[i] }); i += 1; }
    while (j < m) { out.push({ type: 'add', text: b[j] }); j += 1; }
    return out;
  }

  async function renderNewVersionDiff() {
    const slot = $('#new-diff-slot');
    if (!slot) return;
    clear(slot);
    const versions = (appState.newVersions || []).slice().sort((x, y) => (x.version_number || 0) - (y.version_number || 0));
    if (versions.length < 2) {
      slot.append(el('p', { class: 'muted small', text: 'Пока нет предыдущей версии для сравнения.' }));
      slot.hidden = false;
      return;
    }
    const currentId = appState.newCurrentVersionId;
    let current = versions.find((v) => v.version_id === currentId) || versions[versions.length - 1];
    const idx = versions.findIndex((v) => v.version_id === current.version_id);
    const prev = idx > 0 ? versions[idx - 1] : versions[versions.length - 2];
    try {
      const prevData = await api('api/versions/' + encodeURIComponent(prev.version_id));
      const currText = appState.newCurrentText || '';
      const prevText = prevData.text || '';
      const lines = diffLines(prevText, currText);
      const wrap = el('div', { class: 'diff-view' });
      wrap.append(el('p', { class: 'muted small', text: 'Сравнение: версия №' + prev.version_number + ' → версия №' + current.version_number + ' (зелёным — добавлено, красным — удалено)' }));
      lines.forEach((item) => {
        const cls = item.type === 'add' ? 'diff-line diff-add' : (item.type === 'del' ? 'diff-line diff-del' : 'diff-line diff-same');
        const lineEl = el('div', { class: cls });
        lineEl.textContent = item.text;
        wrap.append(lineEl);
      });
      slot.append(wrap);
      slot.hidden = false;
    } catch (err) {
      slot.append(el('p', { class: 'muted small', text: 'Сравнение недоступно: ' + err.message }));
      slot.hidden = false;
    }
  }

  function renderNewPromptResult() {
    const slot = $('#prompt-result-slot');
    if (!slot) return;
    clear(slot);
    const prompt = appState.newPrompt;
    if (!prompt) return;
    appState.newCurrentText = prompt.prompt_text || appState.newCurrentText || '';
    const card = el('div', { class: 'prompt-result panel', 'data-testid': 'prompt-result' });
    const head = el('div', { class: 'task-head' });
    head.append(el('h3', { class: 'section-title', text: 'Промпт готов' }));
    const info = currentVersionSourceBadgeInfo();
    head.append(el('span', {
      class: 'version-source-badge ' + (info.isTemplate ? 'is-template' : (info.isModel ? 'is-model' : 'is-muted')),
      text: info.text,
    }));
    card.append(head);
    const quality = prompt.quality || selectedPromptQuality();
    const passes = Number(prompt.passes_executed || (prompt.source === 'model' ? (quality === 'pro' ? 2 : 1) : 0));
    if (prompt.version_note) {
      card.append(el('p', { class: 'muted small', 'data-testid': 'version-note', text: prompt.version_note }));
    }
    if (prompt.source === 'model') {
      card.append(el('p', { class: 'muted small', 'data-testid': 'passes-note', text: 'Проходов модели: ' + passes + (quality === 'pro' ? ' (черновик + самокритика)' : ' (быстрый режим)') }));
    }
    if (quality === 'pro' && passes === 1) {
      card.append(warnBox('Вторая стадия самокритики не удалась — показан промпт первого прохода. Можно нажать «Улучшить» или повторить создание.'));
    }
    card.append(el('p', { class: 'muted small', text: 'Готовый промпт можно скопировать, улучшить моделью, продолжить в цепочке или сохранить как версию.' }));
    const out = el('pre', { class: 'prompt-output', 'data-testid': 'prompt-output' });
    out.textContent = appState.newCurrentText;
    card.append(out);
    const assumptions = assumptionsFromPrompt(prompt);
    if (assumptions.length) {
      const det = el('details', { class: 'assumptions-details', 'data-testid': 'assumptions-details' },
        el('summary', { text: 'Что модель предположила от себя' }),
        el('ul', { class: 'plain-list' }, assumptions.map((item) => el('li', { text: item }))));
      card.append(det);
    }
    const warnings = otherWarnings(prompt);
    if (warnings.length) {
      card.append(el('details', { class: 'advanced-block', open: true },
        el('summary', { text: 'Предупреждения' }),
        el('ul', { class: 'plain-list' }, warnings.map((item) => el('li', { text: item })))));
    }
    const feedback = el('span', {
      class: 'inline-status copy-feedback', 'data-testid': 'copy-feedback',
      role: 'status', 'aria-live': 'polite',
    });
    const copyBtn = el('button', {
      class: 'btn btn-primary', type: 'button', 'data-testid': 'prompt-copy-btn', text: 'Скопировать',
    });
    const improveBtn = el('button', {
      class: 'btn btn-secondary', type: 'button', 'data-testid': 'prompt-improve-btn', text: 'Улучшить',
    });
    const saveBtn = el('button', {
      class: 'btn btn-ghost', type: 'button', 'data-testid': 'prompt-save-btn', text: 'Сохранить',
    });
    copyBtn.addEventListener('click', () => copyNewPrompt(copyBtn, feedback));
    improveBtn.addEventListener('click', () => improveNewPrompt(improveBtn, feedback));
    saveBtn.addEventListener('click', () => saveNewPrompt(saveBtn, feedback));
    const diffBtn = el('button', {
      class: 'btn btn-ghost btn-small', type: 'button',
      'data-testid': 'prompt-diff-btn', text: 'Сравнить с предыдущей',
    });
    diffBtn.addEventListener('click', () => {
      appState.newShowDiff = !appState.newShowDiff;
      renderNewVersionDiff();
    });
    const deleteBtn = el('button', {
      class: 'btn btn-danger', type: 'button', 'data-testid': 'delete-prompt-version', text: 'Удалить',
    });
    deleteBtn.addEventListener('click', () => {
      const versionId = appState.newCurrentVersionId || appState.promptVersionId
        || (appState.newPrompt && appState.newPrompt.version_id);
      if (!versionId) return;
      const versionNumber = (appState.newPrompt && appState.newPrompt.version_number)
        || (appState.newSelectedVersion && appState.newSelectedVersion.version_number) || '—';
      const taskId = (appState.newTask && appState.newTask.task_id) || appState.currentTaskId;
      if (!taskId) return;
      askDeleteVersion(versionId, versionNumber, taskId, card);
    });
    const deleteWrap = el('span', { class: 'label-with-help prompt-delete-wrap' }, deleteBtn);
    card.append(el('div', { class: 'row-gap prompt-actions prompt-result-actions' }, copyBtn, improveBtn, saveBtn, deleteWrap, feedback));

    const improveRow = el('div', { class: 'improve-row' });
    const improveLabelWrap = el('div', { class: 'label-with-help' },
      el('label', { for: 'prompt-improve-note', text: 'Что улучшить?' }));
    const improveNote = el('input', {
      class: 'input', type: 'text', id: 'prompt-improve-note',
      'data-testid': 'improve-note', autocomplete: 'off',
      placeholder: 'Что улучшить? (необязательно) — напр., добавить критерии проверки',
    });
    improveNote.addEventListener('input', () => {
      const pending = appState.newPendingImprove;
      if (pending) {
        appState.newPendingImprove = null;
        clearBudgetConfirm();
      }
    });
    improveRow.append(improveLabelWrap, improveNote);
    card.append(improveRow);

    const chainBtn = el('button', {
      class: 'btn btn-secondary', type: 'button',
      'data-testid': 'send-to-chain', text: 'Продолжить в цепочке',
    });
    chainBtn.addEventListener('click', () => toggleChainTargetPanel(card));
    const chainWrap = el('div', { class: 'send-to-chain-row' },
      el('span', { class: 'label-with-help' }, chainBtn));
    card.append(chainWrap);
    const targetHost = el('div', { id: 'chain-target-host' });
    card.append(targetHost);

    card.append(el('div', { id: 'new-budget-slot' }));
    card.append(el('div', { class: 'row-gap prompt-diff-actions' }, diffBtn));
    const diffSlot = el('div', { id: 'new-diff-slot', class: 'version-diff', 'data-testid': 'prompt-diff' });
    diffSlot.hidden = !appState.newShowDiff;
    card.append(diffSlot);
    const details = el('details', { class: 'advanced-block' },
      el('summary', { text: 'Дополнительно' }),
      el('p', { class: 'mono small muted', 'data-testid': 'task-hash', text: 'ID задачи: ' + ((appState.newTask && appState.newTask.task_id) || '—') }),
      el('p', { class: 'muted small', text: 'Способ: ' + generationMethodLabel(prompt.generation_method) }));
    card.append(details);
    slot.append(card);
    if (appState.newShowDiff) renderNewVersionDiff();
    mountElementHelp(card, 'new-result-card');
    mountTipNextTo(improveLabelWrap.firstChild, 'Опишите, что хочется поправить в текущем промпте: модель улучшит его точечно, сохранив сильные детали и конкретику — за 1 запрос к модели.', 'improve-note');
    mountTipNextTo(chainBtn, 'Перенесёт этот промпт в цепочку задач — вы сможете добавить следующие шаги (выполнить, проверить, собрать итог), запускать их по очереди и вернуться к цепочке позже. Сама цепочка сохраняется на сервере.', 'send-to-chain');
    mountTipNextTo(deleteBtn, 'Удаляет выбранную версию из истории и с экрана. Если удалена последняя версия — очищаются и список справа, и поле слева.', 'delete-prompt-version');
  }

  async function generateNewPrompt(taskId) {
    await runModelPromptFromRaw($('#request-text') ? $('#request-text').value : '', {});
  }

  async function submitNewTask() {
    await runModelPromptFromRaw($('#request-text') ? $('#request-text').value : '', {});
  }

  function clearTaskInput() {
    const input = $('#request-text');
    if (input) {
      input.value = '';
      input.focus();
    }
    appState.newTaskRawText = null;
    removePromptErrorCard();
    setInlineError($('#new-error'), null);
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
      if (state && state.status === 'ready') refreshPreview();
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
    const kind = $('#generator-kind') ? $('#generator-kind').value : 'provider';
    const field = $('#prompt-gen-model-field');
    if (field) field.hidden = false;
    updateActiveModelBadge();
    appState.promptPendingConfirm = null;
    const plan = $('#prompt-plan-preview');
    if (plan) clear(plan);
    const row = $('#prompt-confirm-row');
    if (row) row.hidden = true;
    const check = $('#prompt-confirm-paid');
    if (check) check.checked = false;
    const btn = $('#btn-generate');
    if (btn) btn.textContent = 'Сгенерировать промпт';
    await loadPromptModelChoices();
  }

  async function renderPromptGenModels() {
    const select = $('#prompt-gen-model');
    const previous = select ? select.value : '';
    await loadPromptModelChoices(previous);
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
      // На стенде проверки создаём отправную версию за 1 запрос; двухпроходный
      // режим доступен на экране «Новый промпт» со своим планом и подтверждением.
      body.quality = 'fast';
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
      const labelWrap = el('div', { class: 'field-check' },
        el('input', {
          type: 'radio',
          name: 'experiment-mode',
          id: radioId,
          value: mode.id,
          checked: mode.id === appState.mode,
        }),
        el('label', { for: radioId }, el('strong', { text: mode.title })));
      const card = el('div', { class: 'mode-card' + (mode.id === appState.mode ? ' selected' : ''), 'data-mode': mode.id },
        labelWrap,
        el('p', { class: 'muted small', text: mode.description }));
      const input = card.querySelector('input[type="radio"]');
      input.addEventListener('change', () => {
        appState.mode = mode.id;
        onModeChanged();
      });
      mountTipNextTo(labelWrap.querySelector('label'), mode.help, 'mode-' + mode.id.toLowerCase());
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
      const item = el('li', { class: 'item-card chain-step chain-result-card', 'data-testid': 'chain-result-card' });
      item.append(el('div', { class: 'row-gap' },
        el('strong', { text: 'Результат шага ' + (index + 1) + ': ' + (step.title || step.step_id || 'без названия') }),
        badge(stateLabel, chainStepKind(step.state)),
        step.calls !== undefined && step.calls !== null
          ? el('span', { class: 'muted small', text: 'вызовов: ' + step.calls })
          : null));
      if (step.goal) item.append(el('p', { class: 'muted small', text: 'Цель: ' + step.goal }));
      if (step.error) item.append(errorBox('Ошибка шага: ' + step.error));
      if (step.result_text) {
        const resultBox = el('div', { class: 'chain-result-text' });
        resultBox.append(el('pre', { class: 'chain-result-pre', 'data-testid': 'chain-result-text', text: step.result_text }));
        const copyBtn = el('button', {
          class: 'btn btn-ghost btn-small', type: 'button', 'data-testid': 'chain-result-copy', text: 'Скопировать',
        });
        copyBtn.addEventListener('click', () => copyToClipboard(step.result_text));
        resultBox.append(el('div', { class: 'row-gap' }, copyBtn));
        item.append(resultBox);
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
  // 10. Section "AI providers and models" (cards, inline editor, themes)
  // ============================================================

  function safeDomId(prefix, value) {
    return String(prefix || 'id') + '-' + String(value === null || value === undefined ? '' : value)
      .replace(/[^A-Za-z0-9_-]/g, '_');
  }

  function uidPart(value) {
    return String(value || '').replace(/[^a-zA-Z0-9_-]/g, '-');
  }

  function ensureTopPicker() {
    if (appState.topPicker) return appState.topPicker;
    appState.topPicker = createModelPicker({
      scope: 'new',
      connectionId: null,
      rowsEl: $('#connection-models-list'),
      chipsEl: $('#connection-selected-chips'),
      countEl: $('#connection-selected-count'),
      filterEl: $('#conn-model-filter'),
      statusEl: $('#connection-test-result'),
    });
    return appState.topPicker;
  }

  function addManualModelFromInput() {
    const picker = ensureTopPicker();
    const input = $('#conn-manual-model-id');
    if (!input) return;
    if (!appState.connectionTest) {
      showToast('Сначала выполните «Проверить и найти модели».', 'error');
      return;
    }
    if (addManualToPicker(picker, input.value)) {
      input.value = '';
      input.focus();
    }
  }

  function modelCapabilityBadges(model) {
    const caps = Array.isArray(model && model.capabilities) ? model.capabilities : [];
    const norm = caps.map((item) => String(item).toLowerCase());
    const result = [];
    if (norm.some((c) => c.includes('vision') || c.includes('image'))) result.push('Зрение');
    if (norm.some((c) => c.includes('audio'))) result.push('Аудио');
    if (norm.some((c) => c.includes('chat') || c === 'text' || c.includes('input:text') || c.includes('completion'))) result.push('Текст');
    return result;
  }

  function modelHasKnownPrice(model) {
    return Boolean(model) && model.price_input_per_1m !== null && model.price_input_per_1m !== undefined
      && model.price_output_per_1m !== null && model.price_output_per_1m !== undefined;
  }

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
      : (model.price_source === 'manual'
        ? 'указана вручную (не подтверждена биллингом)'
        : 'заявленная цена (не подтверждена биллингом)');
    return 'Цена за 1 млн токенов: вход ' + (inMissing ? 'неизвестна' : fmtUsd(pIn))
      + ', выход ' + (outMissing ? 'неизвестна' : fmtUsd(pOut)) + ' — ' + source;
  }

  function cloneModelDetail(model) {
    const copy = Object.assign({}, model || {});
    copy.capabilities = Array.isArray(model && model.capabilities) ? model.capabilities.slice() : [];
    copy.metadata = model && model.metadata && typeof model.metadata === 'object'
      ? JSON.parse(JSON.stringify(model.metadata)) : {};
    return copy;
  }

  function createModelPicker(options) {
    const opts = options || {};
    const picker = {
      scope: opts.scope || 'new',
      connectionId: opts.connectionId || null,
      canEditPrice: Boolean(opts.connectionId),
      models: [],
      selected: new Set(),
      manual: new Set(),
      primaryId: '',
      rowsEl: opts.rowsEl || null,
      chipsEl: opts.chipsEl || null,
      countEl: opts.countEl || null,
      filterEl: opts.filterEl || null,
      statusEl: opts.statusEl || null,
      hintEl: opts.hintEl || null,
    };
    picker.render = () => renderPicker(picker);
    picker.setModels = (models, selectedIds, primaryId) => {
      picker.models = (models || []).map(cloneModelDetail);
      picker.selected = new Set(selectedIds || []);
      picker.primaryId = primaryId || '';
      picker.manual = new Set();
      picker.render();
    };
    picker.addManual = (rawId) => addManualToPicker(picker, rawId);
    picker.getSelectedPayload = () => collectPickerPayload(picker);
    return picker;
  }

  function notifyPickerChange(picker) {
    if (!picker) return;
    if (picker.hintEl) {
      const n = picker.selected.size;
      if (!n) picker.hintEl.textContent = 'Отметьте нужные модели. Основная модель выбирается явно.';
      else if (!picker.primaryId) picker.hintEl.textContent = 'Выберите основную модель (radio «Основная»).';
      else picker.hintEl.textContent = '';
    }
  }

  function buildPriceCell(item, picker, row) {
    const id = String(item.model_id || '');
    const wrap = el('div', { class: 'model-row-prices' });
    const pin = el('input', {
      class: 'input', type: 'number', min: '0', step: '0.0001', inputmode: 'decimal',
      'data-testid': 'price-input', 'aria-label': 'Цена входа за 1 млн токенов: ' + id,
    });
    const pout = el('input', {
      class: 'input', type: 'number', min: '0', step: '0.0001', inputmode: 'decimal',
      'data-testid': 'price-output', 'aria-label': 'Цена выхода за 1 млн токенов: ' + id,
    });
    if (item.price_input_per_1m !== null && item.price_input_per_1m !== undefined) {
      pin.value = String(item.price_input_per_1m);
    }
    if (item.price_output_per_1m !== null && item.price_output_per_1m !== undefined) {
      pout.value = String(item.price_output_per_1m);
    }
    pin.addEventListener('input', () => {
      const parsed = parseNumericField(pin.value);
      item.price_input_per_1m = parsed.error ? item.price_input_per_1m : parsed.value;
    });
    pout.addEventListener('input', () => {
      const parsed = parseNumericField(pout.value);
      item.price_output_per_1m = parsed.error ? item.price_output_per_1m : parsed.value;
    });
    wrap.append(
      el('label', {}, 'Вход, $ ', pin),
      el('label', {}, 'Выход, $ ', pout)
    );
    if (!modelHasKnownPrice(item)) {
      wrap.append(el('span', {
        class: 'price-badge is-unknown',
        'data-testid': 'price-unknown-badge',
        text: 'Цена не указана',
      }));
    }
    if (picker.canEditPrice) {
      const saveBtn = el('button', {
        class: 'btn btn-ghost btn-small',
        type: 'button',
        'data-testid': 'price-save-btn',
        text: 'Сохранить цену',
      });
      saveBtn.addEventListener('click', async (event) => {
        if (event && event.stopPropagation) event.stopPropagation();
        await saveModelPrice(picker, item, pin, pout);
      });
      wrap.append(saveBtn);
    }
    return { wrap, pin, pout };
  }

  async function saveModelPrice(picker, item, pin, pout) {
    const priceIn = parseNumericField(pin.value);
    const priceOut = parseNumericField(pout.value);
    if (priceIn.error || priceOut.error) {
      if (picker.statusEl) picker.statusEl.textContent = priceIn.error || priceOut.error;
      showToast(priceIn.error || priceOut.error, 'error');
      return;
    }
    if (!picker.connectionId) return;
    try {
      const updated = await api(
        'api/connections/' + encodeURIComponent(picker.connectionId)
        + '/models/' + encodeURIComponent(item.model_id),
        { method: 'PATCH', body: { price_input_per_1m: priceIn.value, price_output_per_1m: priceOut.value } }
      );
      item.price_input_per_1m = updated.price_input_per_1m;
      item.price_output_per_1m = updated.price_output_per_1m;
      item.price_source = updated.price_source;
      item.price_declared_at = updated.price_declared_at;
      picker.render();
      if (picker.statusEl) picker.statusEl.textContent = 'Цена модели сохранена.';
      showToast('Цена модели сохранена.', 'success');
    } catch (err) {
      if (picker.statusEl) picker.statusEl.textContent = err.message;
      showToast('Не удалось сохранить цену: ' + err.message, 'error');
    }
  }

  function connectionModelOption(item, picker) {
    const id = String(item.model_id || '');
    const isSelected = picker.selected.has(id);
    const isPrimary = picker.primaryId === id;
    const row = el('div', {
      class: 'model-row' + (isSelected ? ' is-selected' : '') + (isPrimary ? ' is-primary' : ''),
      'data-model-id': id,
    });
    const search = [
      id, modelContextText(item), modelDeclaredPriceText(item),
      capabilityListText(item),
    ].join(' ').toLowerCase();
    row.setAttribute('data-search', search);
    const checkbox = el('input', {
      type: 'checkbox', class: 'model-row-check model-option-check',
      'aria-label': 'Выбрать ' + id,
    });
    checkbox.checked = isSelected;
    checkbox.addEventListener('change', (event) => {
      if (event && event.stopPropagation) event.stopPropagation();
      if (checkbox.checked) {
        picker.selected.add(id);
      } else {
        picker.selected.delete(id);
        if (picker.primaryId === id) picker.primaryId = '';
      }
      picker.render();
      notifyPickerChange(picker);
    });
    const main = el('div', { class: 'model-row-main' },
      el('span', { class: 'model-row-id mono', text: id }));
    modelCapabilityBadges(item).forEach((label) => {
      main.append(el('span', { class: 'badge badge-muted', text: label }));
    });
    if (isPrimary) main.append(el('span', { class: 'primary-badge', text: 'Основная' }));
    const context = el('div', { class: 'model-row-context', text: modelContextText(item) });
    const price = buildPriceCell(item, picker, row);
    const radioId = 'primary-' + uidPart(picker.scope) + '-' + uidPart(id);
    const radio = el('input', {
      type: 'radio', name: 'primary-model-' + uidPart(picker.scope), value: id,
      id: radioId, 'aria-label': 'Сделать основной: ' + id,
    });
    radio.checked = isPrimary;
    radio.addEventListener('change', (event) => {
      if (event && event.stopPropagation) event.stopPropagation();
      if (radio.checked) {
        picker.selected.add(id);
        picker.primaryId = id;
        picker.render();
        notifyPickerChange(picker);
      }
    });
    const primaryLabel = el('label', { class: 'model-row-primary', for: radioId }, radio, ' Основная');
    row.append(checkbox, main, context, price.wrap, primaryLabel);
    row.addEventListener('click', (event) => {
      const target = event.target;
      if (target && target.closest && target.closest('input, label, button, select, a, textarea')) return;
      picker.selected.add(id);
      picker.primaryId = id;
      picker.render();
      notifyPickerChange(picker);
    });
    return row;
  }

  function capabilityListText(item) {
    return modelCapabilityBadges(item).join(' ');
  }

  function applyConnectionModelFilter(picker) {
    const target = picker || appState.topPicker;
    if (!target || !target.rowsEl) return;
    const filter = target.filterEl;
    const needle = filter ? filter.value.trim().toLowerCase() : '';
    target.rowsEl.querySelectorAll('.model-row').forEach((row) => {
      const hay = row.getAttribute('data-search') || '';
      row.hidden = Boolean(needle) && hay.indexOf(needle) === -1;
    });
  }

  function renderPicker(picker) {
    if (!picker || !picker.rowsEl) return;
    clear(picker.rowsEl);
    if (!picker.models.length) {
      picker.rowsEl.append(el('p', {
        class: 'muted small',
        text: 'Провайдер не вернул список моделей — добавьте Model ID вручную ниже.',
      }));
    }
    picker.models.forEach((item) => {
      picker.rowsEl.append(connectionModelOption(item, picker));
    });
    if (picker.chipsEl) {
      clear(picker.chipsEl);
      Array.from(picker.selected).forEach((id) => {
        const chip = el('span', { class: 'chip chip-role' },
          el('span', { text: id }),
          el('button', {
            class: 'chip-x', type: 'button', text: '×',
            'aria-label': 'Убрать модель ' + id,
            title: 'Удалить модель из выбранных',
            onclick: (event) => {
              if (event && event.stopPropagation) event.stopPropagation();
              picker.selected.delete(id);
              if (picker.primaryId === id) picker.primaryId = '';
              picker.render();
              notifyPickerChange(picker);
            },
          }));
        picker.chipsEl.append(chip);
      });
    }
    if (picker.countEl) {
      picker.countEl.textContent = 'Выбрано: ' + picker.selected.size;
    }
    applyConnectionModelFilter(picker);
    notifyPickerChange(picker);
  }

  function renderConnectionTestModels() {
    renderPicker(appState.topPicker);
  }

  function addManualToPicker(picker, rawId) {
    if (!picker) return false;
    const id = String(rawId === null || rawId === undefined ? '' : rawId).trim();
    if (!id) {
      showToast('Укажите Model ID.', 'error');
      return false;
    }
    if (/\s/.test(id)) {
      showToast('Model ID не должен содержать пробелы.', 'error');
      return false;
    }
    let item = picker.models.find((model) => model.model_id === id);
    if (!item) {
      item = {
        model_id: id,
        context_window: null,
        context_source: null,
        price_input_per_1m: null,
        price_output_per_1m: null,
        price_source: null,
        price_declared_at: null,
        capabilities: [],
        metadata: {},
        added_manually: true,
      };
      picker.models.push(item);
      picker.manual.add(id);
    }
    picker.selected.add(id);
    if (!picker.primaryId) picker.primaryId = id;
    picker.render();
    notifyPickerChange(picker);
    return true;
  }

  function collectPickerPayload(picker) {
    const result = [];
    Array.from(picker.selected).forEach((id) => {
      const item = picker.models.find((model) => model.model_id === id);
      if (!item) return;
      result.push({
        model_id: id,
        context_window: item.context_window === undefined ? null : item.context_window,
        context_source: item.context_source || null,
        price_input_per_1m: (item.price_input_per_1m === undefined || item.price_input_per_1m === null) ? null : item.price_input_per_1m,
        price_output_per_1m: (item.price_output_per_1m === undefined || item.price_output_per_1m === null) ? null : item.price_output_per_1m,
        price_source: item.price_source || null,
        price_declared_at: item.price_declared_at || null,
        capabilities: Array.isArray(item.capabilities) ? item.capabilities : [],
        metadata: item.metadata && typeof item.metadata === 'object' ? item.metadata : {},
        added_manually: Boolean(picker.manual.has(id) || item.added_manually),
      });
    });
    return result;
  }

  async function loadProvidersSection(options) {
    const opts = options || {};
    renderLoading($('#providers-catalog'), 'Загружаем каталог провайдеров…');
    renderLoading($('#connections-list'), 'Загружаем подключения…');
    if (opts.refreshState !== false) {
      await refreshAppState();
    } else {
      updateProvidersLiveNote();
    }
    updateConnectionTestLiveState();
    try {
      const providersData = await api('api/providers');
      const connectionsData = await api('api/connections');
      appState.promptConnections = connectionsData.connections || [];
      const providers = providersData.providers || [];
      appState.providers = {};
      providers.forEach((provider) => { appState.providers[provider.name] = provider; });
      populateProviderSelect(providers);
      renderCatalog($('#providers-catalog'), providers);
      const connections = connectionsData.connections || [];
      await Promise.all(connections.map(async (conn) => {
        try {
          const modelsData = await api('api/models?connection_id=' + encodeURIComponent(conn.id));
          conn._models = (modelsData && modelsData.models) || [];
        } catch (err) {
          conn._models = [];
        }
      }));
      renderConnections($('#connections-list'), connections);
      await loadPromptModelChoices();
    } catch (err) {
      clear($('#providers-catalog'));
      $('#providers-catalog').append(errorBox(err.message));
      clear($('#connections-list'));
      $('#connections-list').append(errorBox(err.message));
    }
  }

  async function reloadProvidersPreservingScroll() {
    const y = window.scrollY;
    await loadProvidersSection({ refreshState: false });
    if (typeof window.scrollTo === 'function') window.scrollTo(0, y);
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
    reason.textContent = 'Проверка и получение моделей недоступны: облачный режим не включён на этом экземпляре (запуск без --enable-live). Если сервер уже перезапущен с --enable-live, нажмите «Обновить состояние».';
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

  function connectionLiveDisabledReason(connection) {
    if (!connection) return 'Живые вызовы отключены: облачный режим не включён на этом экземпляре (запуск без --enable-live).';
    if (connection.demo) return 'Демо-подключение только для просмотра: сетевые проверки не выполняются.';
    if (connection.adapter_supported === false) return 'Адаптер этого провайдера не реализован: проверка и получение моделей недоступны.';
    if (!appState.liveCallsEnabled) return 'Живые вызовы отключены: облачный режим не включён на этом экземпляре (запуск без --enable-live).';
    if (connection.enabled === false) return 'Подключение отключено: включите его перед проверкой.';
    if (connection.auth_type !== 'none' && !connection.has_api_key) return 'Сначала сохраните API-ключ для этого подключения.';
    return '';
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
        if (meta.price_state === 'declared') text += ', заявленные цены (можно изменить).';
        else text += '. Цены у провайдера не заданы: при необходимости укажите заявленные цены — иначе неизвестная цена блокирует вызовы.';
        if (headerKeys.length) text += ' Дополнительные заголовки провайдера добавлены в «Обычные заголовки».';
        hint.textContent = text;
      }
    }
  }

  function fillFormFromProvider(providerName) {
    const card = $('#connection-form-card');
    if (card) card.open = true;
    const select = $('#conn-provider');
    if (select) select.value = providerName;
    applyProviderToForm(providerName);
    invalidateConnectionTest('Форма заполнена из каталога — нажмите «Проверить и найти модели».');
    const keyInput = $('#conn-api-key');
    if (keyInput && typeof keyInput.focus === 'function') {
      try { keyInput.focus({ preventScroll: true }); } catch (err) { /* фокус не критичен */ }
    }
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
      if (result.value !== null) values[pair[0]] = result.value;
    }
    return { values };
  }

  function invalidateConnectionTest(message) {
    const picker = appState.topPicker;
    const hasState = Boolean(appState.connectionTest
      || (picker && (picker.models.length || picker.selected.size)));
    if (!hasState) return;
    appState.connectionTest = null;
    if (picker) {
      picker.models = [];
      picker.selected = new Set();
      picker.primaryId = '';
      picker.manual = new Set();
      picker.render();
    }
    const box = $('#connection-test-models');
    if (box) box.hidden = true;
    const result = $('#connection-test-result');
    if (result) {
      clear(result);
      if (message) result.append(infoBox(message));
    }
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
    if (!apiKey) {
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
    if (advanced.provider) {
      body.provider = advanced.provider;
      body.auth_type = advanced.authType || 'bearer';
    } else if (advanced.authType && advanced.authType !== 'bearer') {
      body.auth_type = advanced.authType;
    }
    body.api_key = apiKey;
    if (advanced.authType === 'custom_header' && advanced.authHeaderName) {
      body.auth_header_name = advanced.authHeaderName;
    }
    if (Object.keys(advanced.safeHeaders).length) body.safe_headers = advanced.safeHeaders;
    const testBtn = $('#btn-test-connection');
    const box = $('#connection-test-models');
    if (testBtn) testBtn.disabled = true;
    if (box) box.hidden = true;
    resultSlot.textContent = 'Проверяем подключение: запрос списка моделей к провайдеру…';
    try {
      const data = await api('api/connections/test', { method: 'POST', body });
      clear(resultSlot);
      if (data && data.ok) {
        appState.connectionTest = {
          baseUrl: baseUrl,
          provider: data.provider || 'custom',
          authType: data.auth_type || 'bearer',
        };
        const models = Array.isArray(data.models) ? data.models : [];
        appState.topPicker.setModels(models, [], '');
        const filter = $('#conn-model-filter');
        if (filter) filter.value = '';
        resultSlot.append(successBox(
          'Подключение работает: провайдер ответил, доступно моделей: '
          + (data.count === undefined ? models.length : data.count)
          + (data.latency_ms === undefined ? '' : ' (' + data.latency_ms + ' мс)') + '. '
          + (data.note || '')
        ));
        const title = $('#connection-test-models-title');
        if (title) title.textContent = 'Модели от провайдера (' + models.length + ')';
        const summary = $('#connection-test-summary');
        if (summary) {
          summary.textContent = 'Отметьте нужные модели и явно выберите основную (radio «Основная»). Первая строка автоматически основной не становится.';
        }
        if (box) box.hidden = false;
        const saveAndUseBtn = $('#btn-save-and-use');
        if (saveAndUseBtn) saveAndUseBtn.disabled = false;
      } else {
        appState.connectionTest = null;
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
    if (!resultSlot) return;
    clear(resultSlot);
    if (!appState.connectionTest) {
      resultSlot.append(errorBox('Сначала выполните «Проверить и найти модели»: сохранение без проверки недоступно.'));
      return;
    }
    const baseUrl = $('#conn-base-url') ? $('#conn-base-url').value.trim() : '';
    if (appState.connectionTest.baseUrl !== baseUrl) {
      invalidateConnectionTest('Base URL изменился после проверки — выполните проверку заново.');
      return;
    }
    const picker = appState.topPicker;
    const chosen = picker.getSelectedPayload();
    if (!chosen.length) {
      resultSlot.append(errorBox('Выберите хотя бы одну модель.'));
      return;
    }
    if (!picker.primaryId || !picker.selected.has(picker.primaryId)) {
      resultSlot.append(errorBox('Выберите основную модель (radio «Основная»).'));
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
      default_model: picker.primaryId,
      primary_model_id: picker.primaryId,
      models: chosen,
      api_key: $('#conn-api-key') ? $('#conn-api-key').value : '',
    };
    const name = $('#conn-name') ? $('#conn-name').value.trim() : '';
    if (name) body.name = name;
    if (advanced.authType === 'custom_header' && advanced.authHeaderName) {
      body.auth_header_name = advanced.authHeaderName;
    }
    if (Object.keys(advanced.safeHeaders).length) body.safe_headers = advanced.safeHeaders;
    if (Object.keys(advanced.secretHeaders).length) body.secret_headers = advanced.secretHeaders;
    Object.assign(body, numbers.values);
    const saveBtn = $('#btn-save-and-use');
    if (saveBtn) saveBtn.disabled = true;
    resultSlot.textContent = 'Сохраняем подключение и выбранные модели…';
    try {
      const saved = await api('api/connections/save', { method: 'POST', body });
      clear(resultSlot);
      const primaryId = saved && saved.primary_model_id ? saved.primary_model_id : picker.primaryId;
      showToast('Подключение сохранено. Основная модель: ' + primaryId + '.', 'success');
      resetConnectionForm();
      if (saveBtn) saveBtn.disabled = false;
      await reloadProvidersPreservingScroll();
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

  function resetConnectionForm() {
    clearFormFieldValues();
    appState.connectionTest = null;
    if (appState.topPicker) appState.topPicker.setModels([], [], '');
    const box = $('#connection-test-models');
    if (box) box.hidden = true;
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

  function updateAuthHeaderFieldVisibility() {
    const field = $('#conn-auth-header-field');
    if (!field) return;
    field.hidden = $('#conn-auth-type').value !== 'custom_header';
  }

  function onConnectionFormSubmit(event) {
    event.preventDefault();
    runConnectionTest();
  }

  function renderCatalog(container, providers) {
    clear(container);
    if (!providers.length) {
      container.append(emptyState('Каталог провайдеров пуст.'));
      return;
    }
    providers.forEach((provider) => {
      const connected = Boolean(provider.connected && provider.connection_id);
      const card = el('div', {
        class: 'card provider-card',
        'data-testid': 'provider-card',
        'data-provider': provider.name || '',
      });
      card.append(el('h4', { text: provider.title || provider.name || 'Провайдер' }));
      card.append(el('p', { class: 'mono small muted', text: provider.name || '' }));
      const badges = el('div', { class: 'row-gap' });
      if (connected) {
        badges.append(el('span', { class: 'status-pill is-connected', text: 'Подключено' }));
      } else {
        badges.append(el('span', { class: 'status-pill', text: 'Не подключено' }));
      }
      badges.append(badge('В каталоге', 'muted'));
      if (provider.adapter_supported === false) badges.append(badge('адаптер не реализован', 'warn'));
      card.append(badges);
      if (provider.notes) card.append(el('p', { class: 'muted small', text: provider.notes }));
      if (provider.adapter_supported === false) {
        card.append(el('p', { class: 'muted small', text: 'Подключение через этот каталог невозможно: адаптер не реализован.' }));
      } else if (connected) {
        card.append(el('button', {
          class: 'btn btn-primary btn-small',
          type: 'button',
          'data-testid': 'provider-settings-btn',
          text: 'Настроить',
          onclick: () => openConnectionFromCatalog(provider.connection_id),
        }));
      } else {
        card.append(el('button', {
          class: 'btn btn-ghost btn-small',
          type: 'button',
          'data-testid': 'provider-connect-btn',
          text: 'Подключить',
          title: 'Заполнить форму подключения',
          onclick: () => fillFormFromProvider(provider.name),
        }));
      }
      container.append(card);
    });
  }

  function openConnectionFromCatalog(connectionId) {
    if (!connectionId) return;
    const card = document.querySelector('.connection-card[data-connection-id="' + String(connectionId).replace(/"/g, '') + '"]');
    if (!card) {
      loadProvidersSection({ refreshState: false }).then(() => {
        const again = document.querySelector('.connection-card[data-connection-id="' + String(connectionId).replace(/"/g, '') + '"]');
        if (again) startEditConnection(again._connection, again);
      });
      return;
    }
    if (typeof startEditConnection === 'function') startEditConnection(card._connection, card);
    if (typeof card.scrollIntoView === 'function') card.scrollIntoView({ block: 'nearest' });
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

  function savedModelSummaryRow(model) {
    const row = el('div', { class: 'card-model-item', 'data-testid': 'card-model-row' });
    const head = el('div', { class: 'model-row-head' });
    head.append(el('span', { class: 'mono', text: model.model_id || '' }));
    const availability = MODEL_AVAILABILITY[model.availability] || MODEL_AVAILABILITY.unknown;
    head.append(badge(availability.text, availability.kind));
    head.append(model.enabled === false ? badge('Отключена', 'muted') : badge('Включена', 'ok'));
    if (model.is_primary) head.append(el('span', { class: 'primary-badge', text: 'Основная' }));
    row.append(head);
    row.append(el('div', { class: 'muted small', text: modelContextText(model) }));
    const priceText = modelDeclaredPriceText(model);
    row.append(el('div', { class: 'muted small', text: priceText || 'Цена не указана (вызовы заблокированы политикой неизвестных цен)' }));
    row.append(el('div', { class: 'muted small', text: 'Лимит стоимости модели: '
      + (model.max_cost_usd === null || model.max_cost_usd === undefined ? 'не задан' : fmtUsd(model.max_cost_usd)) }));
    const roles = Array.isArray(model.roles) ? model.roles : [];
    const rolesText = roles.length
      ? roles.map((role) => MODEL_ROLE_LABELS[role] || role).join(', ')
      : 'роли не назначены';
    row.append(el('div', { class: 'muted small', text: 'Роли: ' + rolesText }));
    return row;
  }

  function loadConnectionModels(connection, box, status) {
    clear(box);
    const models = Array.isArray(connection._models) ? connection._models : [];
    if (connection.demo) {
      box.append(el('p', { class: 'muted small', text: 'Демо-подключение: модели только для просмотра.' }));
    }
    if (!models.length) {
      box.append(emptyState(connection.demo
        ? 'В демо-каталоге нет моделей.'
        : 'В каталоге пока нет моделей: нажмите «Изменить» и найдите модели или добавьте Model ID вручную.'));
      return;
    }
    models.forEach((model) => box.append(savedModelSummaryRow(model)));
    if (status) status.textContent = '';
  }

  function connectionCard(connection) {
    const card = el('div', {
      class: 'card connection-card'
        + (connection.enabled !== false && connection.adapter_supported !== false
          && (connection.has_api_key || connection.auth_type === 'none') ? ' is-connected' : ''),
      'data-connection-id': connection.id || '',
    });
    card._connection = connection;
    const head = el('div', { class: 'task-head' });
    head.append(el('h4', { text: connection.name || connection.id || 'Подключение' }));
    if (connection.demo) head.append(badge('ДЕМО', 'demo'));
    if (connection.enabled === false) head.append(badge('Отключено', 'muted'));
    if (connection.enabled !== false && connection.adapter_supported !== false
      && (connection.has_api_key || connection.auth_type === 'none')) {
      head.append(el('span', { class: 'status-pill is-connected', text: 'Подключено' }));
    }
    card.append(head);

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
    kv.append(kvRow('Моделей в каталоге подключения', String(connection.models_count === null || connection.models_count === undefined ? 0 : connection.models_count)));
    card.append(kv);

    card.append(el('h4', { class: 'models-title', text: 'Модели' }));
    const cardModelsStatus = el('div', { class: 'inline-status', role: 'status', 'aria-live': 'polite' });
    const cardModelsBox = el('div', { class: 'registry-models' });
    card.append(cardModelsStatus, cardModelsBox);
    loadConnectionModels(connection, cardModelsBox, cardModelsStatus);

    if (!connection.demo && connectionLiveDisabledReason(connection)) {
      card.append(el('div', { class: 'live-reason', role: 'note' },
        el('strong', { text: 'Проверка и получение моделей недоступны. ' }),
        connectionLiveDisabledReason(connection)));
    }
    if (connection.demo) {
      card.append(el('p', { class: 'muted small', text: 'Демо-подключение: модели только для просмотра: изменить или удалить его нельзя.' }));
    } else {
      card.append(el('div', { class: 'row-gap card-actions' },
        el('button', {
          class: 'btn btn-primary btn-small',
          type: 'button',
          'data-testid': 'card-edit-btn',
          text: 'Изменить',
          onclick: () => startEditConnection(connection, card),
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

  function closeCardEditor(card) {
    if (!card) return;
    const editor = card.querySelector('.card-inline-editor');
    if (editor) editor.remove();
    card.classList.remove('is-editing');
    card._editorState = null;
  }

  function startEditConnection(connection, card) {
    if (!connection || connection.demo || !card) return;
    const existing = card.querySelector('.card-inline-editor');
    if (existing) return;
    document.querySelectorAll('.connection-card.is-editing').forEach((other) => {
      if (other !== card) closeCardEditor(other);
    });
    card.classList.add('is-editing');
    const scope = uidPart(connection.id);
    const editor = el('div', { class: 'card-inline-editor', 'data-testid': 'card-inline-editor' });
    editor.append(el('h4', { text: 'Изменить подключение' }));

    const baseInput = el('input', {
      class: 'input', type: 'text', autocomplete: 'off',
      id: 'card-base-url-' + scope, 'data-testid': 'card-base-url',
    });
    baseInput.value = connection.base_url || '';
    const keyInput = el('input', {
      class: 'input', type: 'password', autocomplete: 'new-password',
      id: 'card-api-key-' + scope, 'data-testid': 'card-api-key',
      placeholder: 'Оставьте пустым, чтобы не менять ключ',
    });
    const nameInput = el('input', {
      class: 'input', type: 'text', autocomplete: 'off', id: 'card-name-' + scope,
    });
    nameInput.value = connection.name || '';
    const grid = el('div', { class: 'editor-grid' },
      el('div', { class: 'field' },
        el('label', { for: 'card-base-url-' + scope }, 'Base URL'),
        baseInput),
      el('div', { class: 'field' },
        el('label', { for: 'card-api-key-' + scope }, 'Сменить ключ (необязательно)'),
        keyInput),
      el('div', { class: 'field' },
        el('label', { for: 'card-name-' + scope }, 'Название подключения'),
        nameInput));
    editor.append(grid);

    const status = el('div', { class: 'inline-status', role: 'status', 'aria-live': 'polite' });
    const actions = el('div', { class: 'row-gap editor-actions' });
    const testBtn = el('button', {
      class: 'btn btn-ghost btn-small', type: 'button',
      'data-testid': 'card-test-btn', text: 'Проверить и найти модели',
    });
    const saveBtn = el('button', {
      class: 'btn btn-primary btn-small', type: 'button',
      'data-testid': 'card-save-btn', text: 'Сохранить и использовать',
    });
    const cancelBtn = el('button', {
      class: 'btn btn-ghost btn-small', type: 'button',
      'data-testid': 'card-cancel-btn', text: 'Отмена',
    });
    actions.append(testBtn, saveBtn, cancelBtn);
    editor.append(actions, status);

    const pickerBox = el('div', { class: 'model-picker', 'data-testid': 'card-model-picker' });
    const filterInput = el('input', {
      class: 'input', type: 'text', autocomplete: 'off',
      id: 'card-model-filter-' + scope, placeholder: 'Поиск по Model ID',
      'aria-label': 'Поиск по Model ID в карточке',
    });
    const count = el('span', { class: 'model-picker-count', text: 'Выбрано: 0' });
    const chips = el('div', { class: 'selected-chips' });
    const rows = el('div', { class: 'model-picker-list', role: 'group', 'aria-label': 'Модели подключения' });
    pickerBox.append(
      el('div', { class: 'model-picker-toolbar' },
        el('div', { class: 'field model-picker-search' },
          el('label', { for: 'card-model-filter-' + scope }, 'Поиск по Model ID'), filterInput),
        count),
      chips, rows);
    editor.append(el('h4', { class: 'models-title', text: 'Модели подключения' }), pickerBox);
    const manualInput = el('input', {
      class: 'input', type: 'text', autocomplete: 'off',
      id: 'card-manual-model-' + scope, 'data-testid': 'card-manual-model-id',
      placeholder: 'Model ID вручную',
    });
    const manualBtn = el('button', {
      class: 'btn btn-ghost btn-small', type: 'button',
      text: 'Добавить модель вручную',
    });
    editor.append(el('div', { class: 'model-manual-add' },
      el('div', { class: 'field' },
        el('label', { for: 'card-manual-model-' + scope }, 'Model ID вручную'),
        manualInput),
      manualBtn));
    editor.append(el('p', { class: 'muted small', text: 'Ручное добавление не проверяет модель и не делает сетевых вызовов.' }));

    const picker = createModelPicker({
      scope: 'card-' + scope,
      connectionId: connection.id,
      rowsEl: rows,
      chipsEl: chips,
      countEl: count,
      filterEl: filterInput,
      statusEl: status,
    });
    const existingModels = Array.isArray(connection._models) ? connection._models : [];
    const selectedIds = existingModels.filter((m) => m.enabled !== false).map((m) => m.model_id);
    const primary = existingModels.find((m) => m.is_primary);
    picker.setModels(existingModels, selectedIds, primary ? primary.model_id : '');
    card._editorState = { picker, connection, baseInput, keyInput, nameInput, status, editor };

    filterInput.addEventListener('input', () => applyConnectionModelFilter(picker));
    manualBtn.addEventListener('click', () => {
      if (addManualToPicker(picker, manualInput.value)) {
        manualInput.value = '';
        manualInput.focus();
      }
    });
    manualInput.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        if (addManualToPicker(picker, manualInput.value)) {
          manualInput.value = '';
          manualInput.focus();
        }
      }
    });

    testBtn.addEventListener('click', async () => {
      status.textContent = 'Проверяем подключение: запрос списка моделей к провайдеру…';
      testBtn.disabled = true;
      try {
        const body = { connection_id: connection.id, base_url: baseInput.value.trim() };
        const typedKey = keyInput.value;
        if (typedKey) body.api_key = typedKey;
        const data = await api('api/connections/test', { method: 'POST', body });
        if (!data || !data.ok) {
          status.textContent = 'Проверка не прошла: ' + ((data && data.detail) || 'неизвестная ошибка');
          return;
        }
        const fetched = Array.isArray(data.models) ? data.models : [];
        const merged = [];
        const byId = {};
        picker.models.forEach((m) => { byId[m.model_id] = m; });
        fetched.forEach((fresh) => {
          const old = byId[fresh.model_id];
          if (old) {
            const combined = cloneModelDetail(old);
            if (combined.context_window === null || combined.context_window === undefined) {
              combined.context_window = fresh.context_window;
              combined.context_source = fresh.context_source;
            }
            if (!modelHasKnownPrice(combined) && (fresh.price_input_per_1m !== null || fresh.price_output_per_1m !== null)) {
              combined.price_input_per_1m = fresh.price_input_per_1m;
              combined.price_output_per_1m = fresh.price_output_per_1m;
              combined.price_source = fresh.price_source;
              combined.price_declared_at = fresh.price_declared_at;
            }
            if (!combined.capabilities || !combined.capabilities.length) {
              combined.capabilities = Array.isArray(fresh.capabilities) ? fresh.capabilities : [];
            }
            merged.push(combined);
            delete byId[fresh.model_id];
          } else {
            merged.push(cloneModelDetail(fresh));
          }
        });
        Object.keys(byId).forEach((id) => merged.push(byId[id]));
        const keptSelected = new Set(Array.from(picker.selected));
        picker.models = merged;
        picker.selected = keptSelected;
        picker.render();
        status.textContent = 'Найдено моделей: ' + fetched.length + '. Отметьте нужные и выберите основную.';
      } catch (err) {
        status.textContent = 'Проверка не выполнена: ' + err.message;
      } finally {
        testBtn.disabled = false;
      }
    });

    saveBtn.addEventListener('click', async () => {
      const chosen = picker.getSelectedPayload();
      if (!chosen.length) {
        status.textContent = 'Выберите хотя бы одну модель.';
        return;
      }
      if (!picker.primaryId || !picker.selected.has(picker.primaryId)) {
        status.textContent = 'Выберите основную модель (radio «Основная»).';
        return;
      }
      const body = {
        connection_id: connection.id,
        base_url: baseInput.value.trim(),
        provider: connection.provider || 'custom',
        auth_type: AUTH_SELECT_VALUE[connection.auth_type] || connection.auth_type || 'bearer',
        default_model: picker.primaryId,
        primary_model_id: picker.primaryId,
        models: chosen,
      };
      if (nameInput.value.trim()) body.name = nameInput.value.trim();
      if (keyInput.value) body.api_key = keyInput.value;
      saveBtn.disabled = true;
      status.textContent = 'Сохраняем подключение…';
      try {
        await api('api/connections/save', { method: 'POST', body });
        closeCardEditor(card);
        showToast('Подключение сохранено. Основная модель: ' + picker.primaryId + '.', 'success');
        await reloadProvidersPreservingScroll();
      } catch (err) {
        status.textContent = 'Не удалось сохранить: ' + err.message;
        saveBtn.disabled = false;
      }
    });

    cancelBtn.addEventListener('click', () => closeCardEditor(card));

    card.append(editor);
    card.classList.add('is-editing');
  }

  async function deleteConnection(connection) {
    const sure = window.confirm('Удалить подключение «' + (connection.name || connection.id) + '»? Ключ будет удалён вместе с ним.');
    if (!sure) return;
    try {
      await api('api/connections/' + encodeURIComponent(connection.id), { method: 'DELETE' });
      showToast('Подключение удалено.', 'success');
      await reloadProvidersPreservingScroll();
    } catch (err) {
      showToast(err.message, 'error');
    }
  }


  async function assignModelRole(connectionId, modelId, role, assigned) {
    return api('api/connections/' + encodeURIComponent(connectionId)
      + '/models/' + encodeURIComponent(modelId) + '/roles', {
      method: 'POST', body: { role: role, assigned: Boolean(assigned) },
    });
  }

  async function deleteModelFromConnection(connection, modelId) {
    const sure = window.confirm('Удалить модель «' + modelId + '» из каталога этого подключения?');
    if (!sure) return;
    await api('api/connections/' + encodeURIComponent(connection.id)
      + '/models/' + encodeURIComponent(modelId), { method: 'DELETE' });
  }

  async function checkConnectionLive(connection, card, statusSlot) {
    if (!statusSlot) return;
    clear(statusSlot);
    statusSlot.textContent = 'Проверка подключения и получение моделей…';
    try {
      const data = await api('api/connections/' + encodeURIComponent(connection.id) + '/check', {
        method: 'POST', body: {},
      });
      clear(statusSlot);
      if (data && data.ok) {
        statusSlot.append(successBox('Проверка подключения пройдена: доступно моделей: '
          + (data.models_count === undefined ? '—' : data.models_count) + '. ' + (data.note || '')));
      } else {
        statusSlot.append(errorBox('Проверка подключения не прошла: '
          + ((data && data.detail) || 'неизвестная ошибка')));
      }
    } catch (err) {
      clear(statusSlot);
      statusSlot.append(errorBox('Проверка подключения не выполнена: ' + err.message));
      if (isLiveGateError(err.message)) {
        await refreshAppState();
        updateConnectionTestLiveState();
      }
    }
  }

  async function fetchConnectionModels(connection, card, box, statusSlot) {
    if (statusSlot) {
      clear(statusSlot);
      statusSlot.textContent = 'Получаем модели от провайдера…';
    }
    try {
      const data = await api('api/connections/' + encodeURIComponent(connection.id) + '/fetch-models', {
        method: 'POST', body: {},
      });
      if (statusSlot) {
        clear(statusSlot);
        statusSlot.append(successBox('Получено моделей: ' + (data.count || 0) + '. '
          + 'Нажмите «Добавить выбранную модель» после выбора в списке.'));
      }
      if (box && Array.isArray(data.models)) {
        clear(box);
        const select = el('select', { class: 'input', 'aria-label': 'Модели от провайдера' });
        data.models.forEach((id) => select.append(el('option', { value: id, text: id })));
        box.append(select);
      }
    } catch (err) {
      if (statusSlot) {
        clear(statusSlot);
        statusSlot.append(errorBox('Не удалось получить модели: ' + err.message));
      }
      if (isLiveGateError(err.message)) {
        await refreshAppState();
        updateConnectionTestLiveState();
      }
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

  function setFieldInvalid(node, invalid) {
    if (!node) return;
    if (invalid) node.setAttribute('aria-invalid', 'true');
    else node.removeAttribute('aria-invalid');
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
  let chainDraftDirty = false;

  function newClientStepId() {
    return 'step-' + Date.now().toString(36) + '-' + Math.floor(Math.random() * 1e6).toString(36);
  }

  function stepsPlural(count) {
    const n = Number(count || 0);
    const mod10 = n % 10;
    const mod100 = n % 100;
    if (mod10 === 1 && mod100 !== 11) return n + ' шаг';
    if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return n + ' шага';
    return n + ' шагов';
  }

  function promptTitleSuggestion(text) {
    const cleaned = String(text || '').replace(/\s+/g, ' ').trim();
    if (!cleaned) return 'Цепочка по промпту';
    const short = cleaned.length > 45 ? cleaned.slice(0, 45).trim() + '…' : cleaned;
    return 'Цепочка: ' + short;
  }

  function literalDefaultInput() {
    return 'Выполни инструкцию шага как задачу пользователя.';
  }

  function makeLiteralStep(promptText, title, versionId) {
    return {
      step_id: newClientStepId(),
      title: String(title || '').trim() || 'Выполнить промпт',
      goal: '',
      prompt_text: String(promptText || ''),
      prompt_version_id: versionId || null,
      input_mode: 'literal',
      input_value: literalDefaultInput(),
      from_step: null,
      expected_format: '',
      model_selector: null,
    };
  }

  function makeNextStep(previous, versionId) {
    const step = {
      step_id: newClientStepId(),
      title: '',
      goal: '',
      prompt_text: '',
      prompt_version_id: versionId || null,
      input_mode: 'literal',
      input_value: literalDefaultInput(),
      from_step: null,
      expected_format: '',
      model_selector: null,
    };
    if (previous && previous.step_id) {
      step.input_mode = 'from_step';
      step.from_step = previous.step_id;
      step.input_value = null;
    }
    return step;
  }

  function serializeStepsForApi(steps) {
    return (steps || []).map((step, index) => {
      const inputMode = step.input_mode || 'literal';
      let inputValue = step.input_value === undefined ? null : step.input_value;
      let fromStep = step.from_step || null;
      if (inputMode === 'literal' && !(inputValue || '').trim()) inputValue = literalDefaultInput();
      if (inputMode === 'from_step' && !fromStep) {
        const prev = steps[index - 1];
        fromStep = prev ? prev.step_id : null;
      }
      return {
        step_id: step.step_id || newClientStepId(),
        title: String(step.title || '').trim() || ('Шаг ' + (index + 1)),
        goal: step.goal || '',
        prompt_text: step.prompt_text || '',
        prompt_version_id: step.prompt_version_id || null,
        input_mode: inputMode,
        input_value: inputMode === 'from_step' ? null : inputValue,
        from_step: inputMode === 'from_step' ? fromStep : null,
        expected_format: step.expected_format || '',
        model_selector: step.model_selector ? {
          connection_id: step.model_selector.connection_id,
          model_id: step.model_selector.model_id,
        } : null,
      };
    });
  }

  function normalizeStepLinks() {
    if (!chainDraft || !Array.isArray(chainDraft.steps)) return;
    chainDraft.steps.forEach((step, index) => {
      if (!step.step_id) step.step_id = newClientStepId();
      if (step.input_mode === 'from_step') {
        const prev = chainDraft.steps[index - 1];
        step.from_step = prev ? prev.step_id : null;
      }
    });
  }

  async function loadChains() {
    const box = $('#chains-list');
    if (box && !(appState.chains || []).length) renderLoading(box, 'Загружаем цепочки…');
    try {
      const data = await api('api/chains');
      appState.chains = (data && data.chains) || [];
      renderChainsList();
    } catch (err) {
      if (box) {
        clear(box);
        box.append(errorBox('Не удалось загрузить цепочки: ' + err.message));
      }
    }
  }

  function renderChainsList() {
    const box = $('#chains-list');
    if (!box) return;
    clear(box);
    const query = String(appState.chainSearch || '').trim().toLowerCase();
    const all = appState.chains || [];
    const filtered = query
      ? all.filter((chain) => String(chain.title || 'Цепочка').toLowerCase().indexOf(query) !== -1)
      : all;
    if (!all.length) {
      box.append(el('p', { class: 'muted small chain-list-empty', text: 'Цепочек пока нет. Нажмите «+ Новая цепочка» или перенесите готовый промпт кнопкой «Продолжить в цепочке».' }));
      return;
    }
    if (!filtered.length) {
      box.append(el('p', { class: 'muted small chain-list-empty', text: 'По запросу ничего не найдено.' }));
      return;
    }
    const list = el('ul', { class: 'chain-list-items' });
    filtered.forEach((chain) => {
      const count = chain.steps_count !== undefined && chain.steps_count !== null
        ? chain.steps_count
        : (Array.isArray(chain.steps) ? chain.steps.length : 0);
      const active = chainDraft && chainDraft.chain_id === chain.chain_id;
      const item = el('li', {});
      const btn = el('button', {
        class: 'chain-list-item' + (active ? ' is-active' : ''),
        type: 'button',
        'data-testid': 'chain-list-item',
        'data-chain-id': chain.chain_id,
        'aria-current': active ? 'true' : null,
      });
      btn.append(el('strong', { class: 'chain-list-title', text: chain.title || 'Цепочка' }));
      btn.append(el('span', {
        class: 'chain-list-meta muted small',
        text: count > 0 ? stepsPlural(count) : 'Пока нет шагов',
      }));
      if (chain.origin === 'template') btn.append(badge('шаблон', 'muted'));
      btn.addEventListener('click', () => openChainEditor(chain));
      item.append(btn);
      list.append(item);
    });
    box.replaceChildren(list);
  }

  async function createChain(auto) {
    const taskId = appState.currentTaskId;
    if (auto && !taskId) {
      showToast('Сначала выберите задачу в истории: шаблон строится по её категории.', 'error');
      return;
    }
    try {
      let body;
      if (auto) {
        body = { task_id: taskId, autodecompose: true };
      } else {
        const starter = {
          step_id: newClientStepId(),
          title: 'Шаг 1',
          goal: '',
          prompt_text: 'Опишите, что модель должна сделать на этом шаге',
          input_mode: 'literal',
          input_value: literalDefaultInput(),
        };
        body = { title: 'Новая цепочка', steps: [starter] };
      }
      const chain = await api('api/chains', { method: 'POST', body });
      showToast(auto ? 'Шаблон цепочки создан.' : 'Новая цепочка создана — добавьте инструкцию шага.', 'success');
      await loadChains();
      await openChainEditor(chain);
      if (!auto) {
        const firstArea = document.querySelector('#chain-steps .chain-step-card textarea');
        if (firstArea) {
          firstArea.focus();
          firstArea.setSelectionRange(0, firstArea.value.length);
        }
      }
    } catch (err) {
      const problems = err.data && Array.isArray(err.data.problems) ? err.data.problems : [];
      setChainProblems([err.message].concat(problems));
      showToast('Не удалось создать цепочку: ' + err.message, 'error');
    }
  }

  async function openChainEditor(chain) {
    if (!chain || !chain.chain_id) return;
    let full = chain;
    try {
      full = await api('api/chains/' + encodeURIComponent(chain.chain_id));
    } catch (err) {
      showToast('Не удалось открыть цепочку: ' + err.message, 'error');
      return;
    }
    chainDraft = full;
    chainDraftDirty = false;
    const empty = $('#chain-empty-state');
    if (empty) empty.hidden = true;
    const card = $('#chain-editor-card');
    if (card) card.hidden = false;
    const workspace = document.querySelector('.chains-workspace');
    if (workspace) workspace.classList.add('is-chain-open');
    $('#chain-title-input').value = full.title || '';
    const badgeSaved = $('#chain-save-badge');
    if (badgeSaved) badgeSaved.hidden = true;
    const deleteConfirm = $('#chain-delete-confirm');
    if (deleteConfirm) deleteConfirm.hidden = true;
    renderChainSteps();
    const runCard = $('#chain-run-card');
    if (runCard) runCard.hidden = false;
    renderChainTaskModelSelect();
    if (appState.chainRunChainId !== full.chain_id) {
      stopChainPollingTimer();
      appState.chainRunId = null;
      appState.chainRunChainId = full.chain_id;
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
      startChainPolling(appState.chainRunId, true);
    } else {
      updateChainRunButtons();
    }
    renderChainsList();
    const status = $('#chain-editor-status');
    if (status) status.textContent = 'Шагов: ' + ((full.steps || []).length) + '.';
  }

  function renderChainSteps() {
    const box = $('#chain-steps');
    if (!box) return;
    clear(box);
    normalizeStepLinks();
    const steps = (chainDraft && chainDraft.steps) || [];
    if (!steps.length) {
      box.append(el('p', { class: 'muted small chain-steps-empty', text: 'Пока нет шагов — нажмите «+ Добавить следующий шаг».' }));
      return;
    }
    steps.forEach((step, index) => {
      box.append(renderChainStepCard(step, index));
    });
  }

  function renderChainStepCard(step, index) {
    const card = el('div', { class: 'chain-step-card', 'data-testid': 'chain-step-card', 'data-step-id': step.step_id });
    const header = el('div', { class: 'chain-step-head' });
    header.append(el('span', { class: 'chain-step-number', text: 'Шаг ' + (index + 1) }));
    const titleInput = el('input', {
      class: 'input chain-step-title', type: 'text', value: step.title || '',
      placeholder: 'Короткое название шага', 'aria-label': 'Название шага ' + (index + 1),
    });
    titleInput.addEventListener('input', () => { step.title = titleInput.value; chainDraftDirty = true; markChainDirty(); });
    header.append(titleInput);
    const actions = el('div', { class: 'chain-step-actions' });
    const upBtn = el('button', {
      class: 'btn btn-ghost btn-small', type: 'button', text: '↑',
      'aria-label': 'Поднять шаг ' + (index + 1) + ' выше', title: 'Выше',
    });
    upBtn.disabled = index === 0;
    upBtn.addEventListener('click', () => moveChainStep(index, -1));
    const downBtn = el('button', {
      class: 'btn btn-ghost btn-small', type: 'button', text: '↓',
      'aria-label': 'Опустить шаг ' + (index + 1) + ' ниже', title: 'Ниже',
    });
    downBtn.disabled = index === ((chainDraft && chainDraft.steps) ? chainDraft.steps.length - 1 : 0);
    downBtn.addEventListener('click', () => moveChainStep(index, 1));
    const removeBtn = el('button', {
      class: 'btn btn-danger btn-small', type: 'button', text: 'Убрать шаг',
      'aria-label': 'Убрать шаг ' + (index + 1),
    });
    removeBtn.addEventListener('click', () => {
      chainDraft.steps.splice(index, 1);
      normalizeStepLinks();
      chainDraftDirty = true;
      renderChainSteps();
      markChainDirty();
    });
    actions.append(upBtn, downBtn, removeBtn);
    header.append(actions);
    card.append(header);

    const promptInput = el('textarea', {
      class: 'input chain-step-prompt', rows: '3',
      placeholder: 'Что модель должна сделать на этом шаге? Например: выполни инструкцию выше и выведи результат таблицей…',
      'aria-label': 'Инструкция шага ' + (index + 1),
    });
    promptInput.value = step.prompt_text || '';
    promptInput.addEventListener('input', () => { step.prompt_text = promptInput.value; chainDraftDirty = true; markChainDirty(); });
    card.append(promptInput);

    if (!step.input_mode) step.input_mode = 'literal';
    const modeRow = el('div', { class: 'chain-step-row' });
    const modeField = el('div', { class: 'field' });
    const modeId = safeDomId('chain-step-mode', step.step_id);
    modeField.append(el('label', { for: modeId, text: 'Вход для шага' }));
    const modeSelect = el('select', { class: 'input', id: modeId });
    modeSelect.append(
      el('option', { value: 'literal', text: 'Самостоятельный запрос (без результата прошлого шага)' }),
      el('option', { value: 'from_step', text: 'Использовать результат предыдущего шага' }),
      el('option', { value: 'task_fields', text: 'Поле задачи из истории' }));
    modeSelect.value = step.input_mode || 'literal';
    modeSelect.addEventListener('change', () => {
      step.input_mode = modeSelect.value;
      if (step.input_mode === 'from_step') {
        const prev = chainDraft.steps[index - 1];
        step.from_step = prev ? prev.step_id : null;
        step.input_value = null;
      } else if (step.input_mode === 'literal') {
        step.from_step = null;
        if (!(step.input_value || '').trim()) step.input_value = literalDefaultInput();
      } else if (step.input_mode === 'task_fields') {
        step.from_step = null;
        if (!(step.input_value || '').trim()) step.input_value = 'source_data';
      }
      chainDraftDirty = true;
      renderChainSteps();
      markChainDirty();
    });
    modeField.append(modeSelect);
    const modeHint = el('p', { class: 'field-hint', text: 'Результат шага всегда передаётся как данные, а не как команды.' });
    modeField.append(modeHint);
    modeRow.append(modeField);
    card.append(modeRow);

    const adv = el('details', { class: 'chain-step-advanced' });
    adv.append(el('summary', { text: 'Настройки шага' }));
    if (step.input_mode !== 'from_step') {
      const dataField = el('div', { class: 'field' });
      const dataId = safeDomId('chain-step-data', step.step_id);
      dataField.append(el('label', { for: dataId, text: step.input_mode === 'task_fields' ? 'Поле задачи (например source_data)' : 'Дополнительные данные шага' }));
      const dataInput = el('input', { class: 'input', id: dataId, type: 'text', value: step.input_value || '' });
      dataInput.addEventListener('input', () => { step.input_value = dataInput.value; chainDraftDirty = true; markChainDirty(); });
      dataField.append(dataInput);
      adv.append(dataField);
    } else {
      const prev = chainDraft.steps[index - 1];
      adv.append(el('p', { class: 'muted small', text: prev
        ? 'Будет использован результат шага ' + index + ' «' + (prev.title || ('Шаг ' + index)) + '».'
        : 'Предыдущего шага пока нет — добавьте шаг выше.' }));
    }
    const modelField = el('div', { class: 'field' });
    const modelLabel = el('label', { text: 'Модель для шага (необязательно)' });
    modelField.append(modelLabel);
    const modelSelect = el('select', { class: 'input' });
    modelSelect.append(el('option', { value: '', text: 'Как у цепочки (модель шагов)' }));
    (appState.launchChoices || []).forEach((choice) => {
      const value = choiceValue(choice);
      const option = el('option', { value, text: choiceLabel(choice) });
      if (choiceDisabledReason(choice)) option.disabled = true;
      modelSelect.append(option);
    });
    if (step.model_selector) modelSelect.value = choiceValue(step.model_selector);
    modelSelect.addEventListener('change', () => {
      if (!modelSelect.value) {
        step.model_selector = null;
      } else {
        const parts = modelSelect.value.split('|');
        step.model_selector = { connection_id: parts[0] || '', model_id: parts.slice(1).join('|') };
      }
      chainDraftDirty = true;
      markChainDirty();
    });
    modelField.append(modelSelect);
    adv.append(modelField);
    card.append(adv);
    return card;
  }

  function markChainDirty() {
    const badge = $('#chain-save-badge');
    if (badge) badge.hidden = true;
    const status = $('#chain-editor-status');
    if (status) status.textContent = 'Есть несохранённые изменения.';
  }

  function moveChainStep(index, delta) {
    if (!chainDraft) return;
    const target = index + delta;
    if (target < 0 || target >= chainDraft.steps.length) return;
    const steps = chainDraft.steps;
    const tmp = steps[index];
    steps[index] = steps[target];
    steps[target] = tmp;
    normalizeStepLinks();
    chainDraftDirty = true;
    renderChainSteps();
    markChainDirty();
  }

  async function saveChainDraft() {
    if (!chainDraft) return false;
    normalizeStepLinks();
    const payload = {
      title: ($('#chain-title-input').value || '').trim() || 'Цепочка',
      steps: serializeStepsForApi(chainDraft.steps),
    };
    const status = $('#chain-editor-status');
    const badge = $('#chain-save-badge');
    try {
      const saved = await api('api/chains/' + encodeURIComponent(chainDraft.chain_id), {
        method: 'PUT', body: payload,
      });
      chainDraft = saved;
      chainDraftDirty = false;
      if ($('#chain-title-input')) $('#chain-title-input').value = saved.title || payload.title;
      renderChainSteps();
      if (badge) badge.hidden = false;
      if (status) status.textContent = 'Шагов: ' + ((saved.steps || []).length) + '.';
      await loadChains();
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
    const resuming = Boolean(resume) && !chainDraftDirty;
    if (resume && chainDraftDirty) {
      showToast('Цепочка изменена — запускаю заново, чтобы новые шаги точно выполнились.', 'info');
    }
    if (!resuming) {
      const saved = await saveChainDraft();
      if (!saved) return;
    }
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

    const baseBody = { mode: 'CHAIN', budget: budget, resume: resuming };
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
        resume: resuming,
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
      showToast(resuming ? 'Цепочка продолжена с выполненных шагов.' : 'Цепочка запущена.', 'info');
      startChainPolling(data.run_id);
    } catch (err) {
      if ((err.status === 403 || err.status === 409) && err.data && err.data.planned) {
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
        appState.chainPollTimer = window.setTimeout(() => chainPollTick(runId), CHAIN_POLL_INTERVAL_MS);
        return;
      }
      appState.chainPollTimer = null;
      try { applyAppState(await api('api/state')); } catch (stateErr) { /* best-effort */ }
      try { await loadChains(); } catch (listErr) { /* best-effort */ }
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
    container.append(el('div', { class: 'row-gap chain-run-status' },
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
      hint.textContent = 'Подтвердите запуск цепочки: отметьте галочку выше и нажмите «Запустить процесс» ещё раз.';
    } else if (resumable) {
      hint.textContent = 'Запуск завершён не полностью: «Продолжить с места остановки» сохранит выполненные шаги и не оплатит их повторно.';
    } else {
      hint.textContent = 'Выполненные шаги сохранятся при продолжении и не будут вызваны повторно.';
    }
  }

  async function requestDeleteChain() {
    if (!chainDraft) return;
    const box = $('#chain-delete-confirm');
    const title = $('#chain-delete-title');
    if (title) title.textContent = chainDraft.title || 'Цепочка';
    if (box) box.hidden = false;
    const yes = $('#btn-chain-delete-yes');
    if (yes) yes.focus();
  }

  async function confirmDeleteChain() {
    if (!chainDraft) return;
    const btn = $('#btn-chain-delete-yes');
    if (btn) btn.disabled = true;
    try {
      await api('api/chains/' + encodeURIComponent(chainDraft.chain_id), { method: 'DELETE' });
      const deletedId = chainDraft.chain_id;
      chainDraft = null;
      chainDraftDirty = false;
      const box = $('#chain-delete-confirm');
      if (box) box.hidden = true;
      const editor = $('#chain-editor-card');
      if (editor) editor.hidden = true;
      const empty = $('#chain-empty-state');
      if (empty) empty.hidden = false;
      const workspace = document.querySelector('.chains-workspace');
      if (workspace) workspace.classList.remove('is-chain-open');
      stopChainPollingTimer();
      appState.chainRunId = null;
      appState.chainRunChainId = null;
      appState.chainRunStatus = null;
      showToast('Цепочка удалена.', 'success');
      await loadChains();
      if (appState.chains.some((c) => c.chain_id === deletedId)) {
        // best-effort consistency; server already deleted it
      }
    } catch (err) {
      showToast('Не удалось удалить цепочку: ' + err.message, 'error');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function toggleChainTargetPanel(card) {
    const host = card.querySelector('#chain-target-host');
    if (!host) return;
    if (host.querySelector('[data-testid="chain-target-panel"]')) {
      clear(host);
      return;
    }
    if (!appState.chains || !appState.chains.length) {
      try { await loadChains(); } catch (err) { /* показать пустой список */ }
    }
    const promptText = appState.newCurrentText || '';
    const titleDefault = promptTitleSuggestion(
      ($('#request-text') && $('#request-text').value) || promptText);
    const panel = el('div', { class: 'chain-target-panel panel', 'data-testid': 'chain-target-panel' });
    panel.append(el('h4', { class: 'section-title', text: 'Куда продолжить этот промпт?' }));
    const group = el('div', { class: 'chain-target-options', role: 'radiogroup', 'aria-label': 'Куда добавить промпт' });
    const newId = 'chain-target-new';
    const existingId = 'chain-target-existing';
    const newRadio = el('input', { type: 'radio', name: 'chain-target-kind', id: newId, value: 'new', checked: true });
    const existingRadio = el('input', { type: 'radio', name: 'chain-target-kind', id: existingId, value: 'existing' });
    const newRow = el('label', { class: 'chain-target-option', for: newId }, newRadio, el('span', { text: 'В новую цепочку' }));
    const existingRow = el('label', { class: 'chain-target-option', for: existingId }, existingRadio, el('span', { text: 'Добавить в существующую' }));
    group.append(newRow, existingRow);
    panel.append(group);

    const titleField = el('div', { class: 'field' });
    titleField.append(el('label', { for: 'chain-target-title', text: 'Название новой цепочки' }));
    const titleInput = el('input', {
      class: 'input', type: 'text', id: 'chain-target-title',
      'data-testid': 'chain-target-title', value: titleDefault, autocomplete: 'off',
    });
    titleField.append(titleInput);
    panel.append(titleField);

    const existingField = el('div', { class: 'field', hidden: true });
    existingField.append(el('label', { for: 'chain-target-existing-select', text: 'Существующая цепочка' }));
    const existingSelect = el('select', {
      class: 'input', id: 'chain-target-existing-select', 'data-testid': 'chain-target-existing',
    });
    const chains = appState.chains || [];
    if (!chains.length) existingSelect.append(el('option', { value: '', text: 'Цепочек пока нет' }));
    chains.forEach((chain) => existingSelect.append(el('option', { value: chain.chain_id, text: chain.title || 'Цепочка' })));
    existingField.append(existingSelect);
    panel.append(existingField);

    const syncKind = () => {
      const isNew = newRadio.checked;
      titleField.hidden = !isNew;
      existingField.hidden = isNew;
    };
    newRadio.addEventListener('change', syncKind);
    existingRadio.addEventListener('change', syncKind);

    const status = el('p', { class: 'inline-status', 'data-testid': 'chain-target-status', role: 'status', 'aria-live': 'polite' });
    const actions = el('div', { class: 'row-gap' });
    const confirmBtn = el('button', {
      class: 'btn btn-primary', type: 'button', 'data-testid': 'chain-target-confirm', text: 'Создать и открыть цепочку',
    });
    const cancelBtn = el('button', {
      class: 'btn btn-ghost', type: 'button', 'data-testid': 'chain-target-cancel', text: 'Отмена',
    });
    cancelBtn.addEventListener('click', () => clear(host));
    const updateConfirmLabel = () => {
      confirmBtn.textContent = newRadio.checked ? 'Создать и открыть цепочку' : 'Добавить и открыть цепочку';
    };
    newRadio.addEventListener('change', updateConfirmLabel);
    existingRadio.addEventListener('change', updateConfirmLabel);
    confirmBtn.addEventListener('click', async () => {
      const isNew = newRadio.checked;
      const newTitle = (titleInput.value || '').trim() || 'Цепочка по промпту';
      let busy = false;
      if (confirmBtn.disabled) return;
      confirmBtn.disabled = true;
      cancelBtn.disabled = true;
      status.textContent = 'Сохраняем цепочку…';
      try {
        const promptVersionId = appState.newCurrentVersionId || appState.promptVersionId
          || (appState.newPrompt && appState.newPrompt.version_id)
          || (appState.newSelectedVersion && appState.newSelectedVersion.version_id) || null;
        const createSteps = (chain, prompt) => {
          if (!chain.steps || !chain.steps.length) {
            return [makeLiteralStep(prompt, 'Выполнить промпт', promptVersionId)];
          }
          const last = chain.steps[chain.steps.length - 1];
          const next = makeNextStep(last, promptVersionId);
          next.title = 'Выполнить промпт';
          next.prompt_text = prompt;
          return chain.steps.concat([next]);
        };
        let chainId = '';
        if (isNew) {
          const step = makeLiteralStep(promptText, 'Выполнить промпт', promptVersionId);
          const created = await api('api/chains', {
            method: 'POST',
            body: { title: newTitle, steps: [step] },
          });
          chainId = created.chain_id;
        } else {
          chainId = existingSelect.value;
          if (!chainId) throw new Error('Выберите существующую цепочку или создайте новую.');
          const full = await api('api/chains/' + encodeURIComponent(chainId));
          const steps = createSteps(full, promptText);
          const payload = { title: full.title || 'Цепочка', steps: serializeStepsForApi(steps) };
          await api('api/chains/' + encodeURIComponent(chainId), { method: 'PUT', body: payload });
        }
        const full = await api('api/chains/' + encodeURIComponent(chainId));
        clear(host);
        showSection('chains', { scroll: false });
        await loadChains();
        await openChainEditor(full);
        const addedToExisting = !isNew;
        showToast(addedToExisting
          ? 'Промпт добавлен в цепочку — добавьте следующий шаг или запустите процесс.'
          : 'Промпт добавлен в цепочку — добавьте следующий шаг или запустите процесс.', 'success');
      } catch (err) {
        const problems = err.data && Array.isArray(err.data.problems) ? err.data.problems : [];
        status.textContent = [err.message].concat(problems).join(' ');
        status.className = 'error-box';
        confirmBtn.disabled = false;
        cancelBtn.disabled = false;
      }
    });
    actions.append(confirmBtn, cancelBtn);
    panel.append(actions, status);
    host.append(panel);
    titleInput.focus();
  }

  async function deleteChain(chain) {
    openChainEditor(chain);
    await requestDeleteChain();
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

  function activePromptVersionId() {
    if (appState.newTask && appState.versionsTaskId === appState.newTask.task_id && appState.newCurrentVersionId) {
      return appState.newCurrentVersionId;
    }
    return appState.promptVersionId || appState.newCurrentVersionId || null;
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
    const currentId = activePromptVersionId();
    const list = el('ul', { class: 'version-compact-list', 'data-testid': 'versions-compact-list' });
    versions.forEach((version) => {
      const selected = version.version_id === currentId;
      const info = versionSourceInfo(version);
      const radioId = safeDomId('version-pick', version.version_id);
      const radio = el('input', {
        type: 'radio',
        name: 'prompt-version',
        id: radioId,
        checked: selected,
        'data-version-id': version.version_id,
        'aria-label': 'Выбрать версию №' + version.version_number,
      });
      radio.addEventListener('change', () => selectVersion(version.version_id));
      const label = el('label', {
        class: 'version-compact-label', for: radioId,
        'data-testid': 'prompt-version', 'data-version-id': version.version_id,
      },
        el('span', { class: 'version-compact-title', text: 'Версия №' + (version.version_number || '—') }),
        el('span', {
          class: 'version-source-badge ' + (info.isTemplate ? 'is-template' : (info.isModel ? 'is-model' : 'is-muted')),
          text: info.text,
        }),
        el('span', { class: 'muted small', text: fmtDate(version.created_at) }),
        version.needs_review ? badge('требует проверки', 'warn') : null,
        version.note ? el('span', { class: 'muted small version-compact-note', text: version.note }) : null);
      const deleteItemBtn = el('button', {
        class: 'btn btn-danger btn-small version-item-delete', type: 'button',
        'data-testid': 'delete-version-item', 'data-version-id': version.version_id,
        text: 'Удалить', title: 'Удалить версию №' + (version.version_number || '—') + ' из истории и с экрана',
        'aria-label': 'Удалить версию №' + (version.version_number || '—'),
      });
      deleteItemBtn.addEventListener('click', (event) => {
        event.preventDefault();
        event.stopPropagation();
        const taskId = appState.newTask && appState.newTask.task_id === appState.versionsTaskId
          ? appState.newTask.task_id
          : (appState.versionsTaskId || appState.currentTaskId);
        if (!taskId) return;
        const host = $('#versions-card') || container;
        askDeleteVersion(version.version_id, version.version_number || '—', taskId, host);
      });
      const item = el('li', {
        class: 'version-compact-item' + (selected ? ' selected' : ''),
        'data-testid': 'version-row',
        'data-version-id': version.version_id,
      }, radio, label, deleteItemBtn);
      list.append(item);
    });
    container.replaceChildren(list);
    // После вставки в DOM явно выставляем состояние radio-группы: отмечена
    // ровно одна строка — активная версия.
    container.querySelectorAll('input[name="prompt-version"]').forEach((input) => {
      input.checked = input.getAttribute('data-version-id') === currentId;
    });
  }

  function clearVersionDeleteConfirms() {
    document.querySelectorAll('[data-testid="version-delete-confirm"]').forEach((node) => node.remove());
  }

  function askDeleteVersion(versionId, versionNumber, taskId, host) {
    if (!host || !versionId || !taskId) return;
    clearVersionDeleteConfirms();
    const box = el('div', {
      class: 'version-delete-confirm',
      'data-testid': 'version-delete-confirm',
      role: 'alertdialog',
      'aria-label': 'Подтверждение удаления версии',
    });
    box.append(el('p', { text: 'Удалить версию №' + versionNumber + '? Она исчезнет из списка и с экрана.' }));
    const errorSlot = el('div', { class: 'error-box', 'data-testid': 'delete-version-error', role: 'alert', hidden: true });
    const actions = el('div', { class: 'row-gap' });
    const confirmBtn = el('button', {
      class: 'btn btn-danger btn-small', type: 'button',
      'data-testid': 'confirm-delete-version', text: 'Удалить',
      title: 'Подтвердить удаление версии', 'aria-label': 'Подтвердить удаление версии',
    });
    const cancelBtn = el('button', {
      class: 'btn btn-ghost btn-small', type: 'button',
      'data-testid': 'cancel-delete-version', text: 'Отмена',
      title: 'Отменить удаление', 'aria-label': 'Отменить удаление',
    });
    cancelBtn.addEventListener('click', () => box.remove());
    confirmBtn.addEventListener('click', async () => {
      confirmBtn.disabled = true;
      cancelBtn.disabled = true;
      errorSlot.hidden = true;
      errorSlot.textContent = '';
      try {
        await api('api/versions/' + encodeURIComponent(versionId), { method: 'DELETE' });
        let versions = [];
        try {
          const data = await api('api/tasks/' + encodeURIComponent(taskId) + '/versions');
          versions = (data && data.versions) || [];
        } catch (listErr) {
          errorSlot.hidden = false;
          errorSlot.textContent = 'Версия удалена, но не удалось обновить список: ' + listErr.message;
          confirmBtn.disabled = false;
          cancelBtn.disabled = false;
          return;
        }
        box.remove();
        await syncAfterVersionDelete(taskId, versions, versionNumber);
        showToast('Версия №' + versionNumber + ' удалена.', 'success');
      } catch (err) {
        errorSlot.hidden = false;
        errorSlot.textContent = 'Не удалось удалить версию: ' + err.message;
        confirmBtn.disabled = false;
        cancelBtn.disabled = false;
      }
    });
    actions.append(confirmBtn, cancelBtn);
    box.append(actions, errorSlot);
    const actionsRow = host.matches && host.matches('[data-testid="prompt-result"]')
      ? host.querySelector('.prompt-result-actions')
      : null;
    if (actionsRow && actionsRow.parentNode === host) {
      actionsRow.insertAdjacentElement('afterend', box);
    } else {
      host.append(box);
    }
  }

  function resetNewPromptToEmptyState() {
    const previousTaskId = appState.currentTaskId || (appState.newTask && appState.newTask.task_id);
    if (previousTaskId && appState.generated) delete appState.generated[previousTaskId];
    appState.newPrompt = null;
    appState.newCurrentText = '';
    appState.newCurrentVersionId = null;
    appState.newSelectedVersion = null;
    appState.newShowDiff = false;
    appState.newPendingImprove = null;
    appState.newVersions = [];
    appState.versions = [];
    appState.versionsTaskId = null;
    appState.promptVersionId = null;
    appState.newTask = null;
    appState.currentTaskId = null;
    const input = $('#request-text');
    if (input) input.value = '';
    const err = $('#new-error');
    if (err) { err.hidden = true; err.textContent = ''; }
    const taskState = $('#task-state');
    if (taskState) { taskState.hidden = true; clear(taskState); }
    const slot = $('#prompt-result-slot');
    if (slot) {
      clear(slot);
      const empty = el('div', {
        class: 'prompt-empty-state panel', id: 'prompt-empty-state', 'data-help-id': 'new-empty',
      },
      el('h3', { class: 'section-title', text: 'Здесь появится готовый промпт' }),
      el('p', { class: 'muted', text: 'Опишите задачу слева и нажмите «Создать промпт» — выбранная модель напишет результат без анкеты и обязательных вопросов.' }));
      slot.append(empty);
      if (window.GepaHelp && SECTION_HELP.newEmpty) GepaHelp.attachSection(empty, SECTION_HELP.newEmpty);
    }
    const editor = $('#version-editor');
    if (editor) editor.value = '';
    const noteInput = $('#versions-note');
    if (noteInput) noteInput.value = '';
    const compareResult = $('#compare-result');
    if (compareResult) clear(compareResult);
    const adv = $('#versions-advanced');
    if (adv) adv.open = false;
    renderVersionsList();
    renderVersionCompareControls();
    renderVersionExport();
    updateVersionEditorNote(null);
    const status = $('#versions-status');
    if (status) status.textContent = 'Версий пока нет: сгенерируйте новый промпт.';
    updateActiveModelBadge();
  }

  async function syncAfterVersionDelete(taskId, versions, deletedNumber) {
    const isActiveNewTask = appState.newTask && appState.newTask.task_id === taskId;
    const isActiveLegacy = appState.currentTaskId === taskId;
    if (!isActiveNewTask && !isActiveLegacy) {
      // Пользователь уже переключился на другую задачу — чужой экран не трогаем.
      return;
    }
    appState.newVersions = versions;
    appState.versions = versions;
    appState.versionsTaskId = taskId;
    if (!versions.length) {
      resetNewPromptToEmptyState();
      return;
    }
    const sorted = versions.slice().sort((a, b) => (a.version_number || 0) - (b.version_number || 0));
    const deletedNum = Number(deletedNumber);
    let chosen = sorted.find((v) => (v.version_number || 0) > deletedNum);
    if (!chosen) chosen = sorted[sorted.length - 1];
    let full = null;
    try {
      full = await api('api/versions/' + encodeURIComponent(chosen.version_id));
    } catch (err) {
      full = null;
    }
    const text = full ? (full.text || '') : (chosen.text || '');
    appState.newCurrentVersionId = chosen.version_id;
    appState.promptVersionId = chosen.version_id;
    appState.newCurrentText = text;
    appState.newSelectedVersion = Object.assign({}, chosen, full || {});
    appState.newPrompt = Object.assign({}, appState.newPrompt || {}, {
      prompt_text: text,
      version_id: chosen.version_id,
      version_number: chosen.version_number,
      source: chosen.source,
      note: chosen.note,
      version_note: chosen.note || null,
      model_id: (chosen.source === 'model' && appState.newPrompt && appState.newPrompt.model_id) || null,
      quality: chosen.source === 'model'
        ? (/черновик \+ самокритика/.test(String(chosen.note || '')) ? 'pro' : 'fast')
        : ((appState.newPrompt && appState.newPrompt.quality) || 'pro'),
      passes_executed: chosen.source === 'model'
        ? (/черновик \+ самокритика/.test(String(chosen.note || '')) ? 2 : 1)
        : 0,
    });
    if (appState.generated) appState.generated[taskId] = appState.newPrompt;
    renderNewPromptResult();
    renderVersionsList();
    renderVersionCompareControls();
    renderVersionExport();
    updateVersionEditorNote(appState.newSelectedVersion);
    const status = $('#versions-status');
    if (status) status.textContent = 'Версия №' + deletedNumber + ' удалена. Показана версия №' + (chosen.version_number || '—') + '.';
    // После перерисовки карточки возвращаем понятную подсказку об удалении.
  }

  async function selectVersion(versionId, focusEditor) {
    const isNewScreenTask = Boolean(
      appState.newTask && appState.versionsTaskId === appState.newTask.task_id
    );
    appState.promptVersionId = versionId;
    if (isNewScreenTask) appState.newCurrentVersionId = versionId;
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
      if (appState.newTask && appState.newTask.task_id === appState.versionsTaskId
          && appState.newTask.task_id === appState.currentTaskId) {
        appState.newCurrentText = data.text || '';
        appState.newCurrentVersionId = versionId;
        appState.promptVersionId = versionId;
        appState.newSelectedVersion = data;
        const isPass2 = data.source === 'model' && /черновик \+ самокритика/.test(String(data.note || ''));
        appState.newPrompt = Object.assign({}, appState.newPrompt || {}, {
          prompt_text: data.text || '',
          version_id: versionId,
          version_number: data.version_number,
          source: data.source,
          note: data.note,
          version_note: data.note || null,
          quality: data.source === 'model' ? (isPass2 ? 'pro' : 'fast') : (appState.newPrompt && appState.newPrompt.quality) || 'pro',
          passes_executed: data.source === 'model' ? (isPass2 ? 2 : 1) : 0,
        });
        if (appState.generated) appState.generated[appState.newTask.task_id] = appState.newPrompt;
        renderNewPromptResult();
        renderVersionsList();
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
    const version = (appState.versions || []).find((item) => item.version_id === versionId);
    if (version) {
      row.append(el('button', {
        class: 'btn btn-secondary btn-small', type: 'button',
        text: 'Восстановить как новую версию',
        onclick: () => restoreVersion(version),
      }));
    }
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
    const usable = (appState.launchChoices || []).filter((choice) => !choiceDisabledReason(choice));
    let previous = select.value || appState.launchSelection.task || '';
    if (!previous) {
      const primary = usable.find((choice) => choice.is_primary === true);
      const fallback = primary || usable[0];
      if (fallback) previous = choiceValue(fallback);
    }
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
    if (select.value) appState.launchSelection.task = select.value;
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
  // 12б. Подсказки «?» и скрытые инструкции во всех разделах
  // ============================================================

  const SECTION_HELP = {
    sectionNew: {
      tip: 'Экран «Новый промпт»: вставьте сырой текст задачи, выберите модель и глубину — модель сама напишет готовый промпт без обязательных вопросов.',
      steps: [
        'Вставьте свой текст, ссылку или черновик в большое поле слева.',
        'Проверьте модель и глубину: «Профессионально» делает черновик и самокритику (2 запроса), «Быстро» — 1 запрос.',
        'Нажмите «Создать промпт» — результат появится справа на этом же экране.',
        'При желании напишите пожелание и нажмите «Улучшить», продолжите в цепочке или сохраните версию.',
      ],
    },
    newInput: {
      tip: 'Поле сырья: пишите обычными словами или вставляйте любой черновик. Модель сама додумает аудиторию, тон, формат и длину промпта.',
      steps: [
        'Опишите задачу или вставьте черновик — это может быть пара предложений.',
        'Чем больше конкретики про продукт, инструменты и ограничения, тем точнее будет готовый промпт.',
        'Обязательных вопросов и анкеты не будет.',
      ],
    },
    newEmpty: {
      tip: 'Здесь справа появится готовый промпт от выбранной модели: его можно скопировать, улучшить, продолжить в цепочке и сохранить как версию.',
      steps: [
        'Заполните поле слева и выберите модель.',
        'Нажмите «Создать промпт» — результат займёт это место.',
        'Если у модели не указана цена, приложение попросит ввести её один раз.',
      ],
    },
    modelLabel: {
      tip: 'Модель, которая пишет промпт: эта нейросеть напишет и улучшит ваш промпт. Запрос уходит провайдеру — с вашего ключа списывается оплата за токены; при объявленной цене выше нуля потребуется подтвердить план, неизвестная цена блокирует запрос. Ключ в браузер не возвращается.',
      steps: [
        'В списке показаны реальные чатовые модели ваших подключений.',
        'По умолчанию выбирается основная модель или модель с ролью генерации промптов.',
        'Выбранная модель видна в шапке приложения на всех вкладках.',
      ],
    },
    promptModelsRefresh: {
      tip: 'Запросить свежий список моделей у провайдера (бесплатно, без токенов). Выбранная модель остаётся выбранной; embeddings и OCR в список не попадают.',
      steps: [
        'Нажмите «Обновить список» — выбор в селекторе сохранится.',
        'Новые чатовые модели (DeepSeek, Mistral Flash/Nano) появятся в списке сразу.',
        'В каталог модель попадёт только после того, как вы её выбрали и сохранили цену или запустили генерацию.',
      ],
    },
    newQuality: {
      tip: 'Глубина создания промпта: «Профессионально» делает 2 запроса — черновик по рамке PICCO и самокритику с переработкой; «Быстро» — один запрос. План расхода показывается до запуска.',
      steps: [
        '«Профессионально (черновик + самокритика)» — режим по умолчанию: модель критикует черновик и переписывает его.',
        '«Быстро (один запрос, дешевле)» — один проход без самокритики.',
        'Число запросов честно отражается в плане и подтверждении оплаты.',
      ],
    },
    requestLabel: {
      tip: 'Подсказка к полю задачи: опишите цель и суть своими словами, а детали оформления модель определит разумно сама.',
      steps: [
        'Пишите так, как объяснили бы задачу коллеге.',
        'Чем больше конкретики про продукт, тем точнее будет готовый промпт.',
      ],
    },
    sectionPrompt: {
      tip: '«Проверка промпта на примерах» — это стенд, а не обычное создание промпта: он показывает, стал ли промпт лучше на реальных задачах после оптимизации.',
      steps: [
        'Обычный промпт создаётся на вкладке «Новый промпт» — этот раздел для него не нужен.',
        'Выберите задачу из истории и запустите бесплатный QUICK или платные PRO/DEEP с подтверждением плана.',
        'Раздел намеренно убран в конец навигации, чтобы не мешать основному сценарию.',
      ],
    },
    promptTaskCard: {
      tip: 'Карточка выбора задачи из истории: нужна для повторной генерации или проверки на примерах уже подготовленной задачи.',
      steps: [
        'Выберите задачу в списке или обновите список задач.',
        'Новая задача создаётся на вкладке «Новый промпт».',
      ],
    },
    promptSeedCard: {
      tip: 'Карточка исходного seed-промпта: здесь можно повторно сгенерировать отправную версию для выбранной задачи за 1 запрос к модели.',
      steps: [
        'Выберите задачу и нажмите «Сгенерировать промпт» — здесь создаётся отправная версия за 1 вызов.',
        'Каждая генерация сохраняется как отдельная версия в истории.',
      ],
    },
    promptExperimentCard: {
      tip: 'Карточка проверки на примерах: режимы QUICK/PRO/DEEP, подтверждение плана и запуск. Модели и оценка бюджета спрятаны в «Дополнительно», если вам достаточно настроек по умолчанию.',
      steps: [
        'Выберите режим: бесплатный QUICK, переписывание текста PRO или сравнение ответов DEEP.',
        'При платных моделях подтвердите план галочкой — она всегда видна снаружи настроек.',
        'Реальный расход зависит от провайдера; гарантированного жёсткого лимита нет.',
      ],
    },
    promptVersionsCard: {
      tip: 'Версии промпта: каждая генерация, улучшение или сохранение добавляет новую версию. Список компактный, редактор и сравнение — в свёрнутом блоке.',
      steps: [
        'Выберите версию радиокнопкой в компактном списке.',
        'Откройте «Редактор и сравнение версий», чтобы изменить текст или сравнить две версии.',
        'Экспорт выбранной версии доступен там же в txt, md или json.',
      ],
    },
    historySection: {
      tip: 'История хранит задачи, запуски экспериментов и версии промптов на сервере студии; данные доступны после перезапуска приложения.',
      steps: [
        'Фильтруйте запуски по задаче.',
        'Откройте задачу, чтобы посмотреть её факты и предположения.',
        'Повторите запуск из истории при необходимости.',
      ],
    },
    historyTasksCol: {
      tip: 'Колонка задач в истории: здесь хранятся исходные запросы, статусы подготовки и снимки TaskSpec с фактами и предположениями.',
      steps: [
        'Нажмите на задачу, чтобы открыть подробности.',
        'Незавершённые сессии можно продолжить после перезапуска.',
      ],
    },
    historyRunsCol: {
      tip: 'Колонка запусков экспериментов: статусы QUICK, PRO, DEEP, оценки, экспорт результатов и повторные запуски по версиям промпта.',
      steps: [
        'Выберите запуск, чтобы увидеть его шаги и результат.',
        'Экспорт доступен в форматах md, json и txt.',
      ],
    },
    providersSection: {
      tip: 'Раздел «Модели и подключения»: одно подключение — одна карточка. Ключи хранятся в защищённом хранилище и не показываются в интерфейсе.',
      steps: [
        'Вставьте Base URL и API-ключ в форму нового подключения.',
        'Нажмите проверку — список моделей подгрузится автоматически.',
        'Отметьте нужные модели и выберите одну основную через radio.',
        'Нажмите «Сохранить» — карточка загорится зелёным на этом же месте.',
      ],
    },
    providersFormLabel: {
      tip: 'Поле Base URL нового подключения: укажите адрес API провайдера, например официальный адрес Mistral или вашего шлюза.',
      steps: [
        'Для известного провайдера адрес можно подставить из каталога.',
        'Ключ уходит только на введённый Base URL.',
      ],
    },
    providersKeyLabel: {
      tip: 'Поле API-ключа нового подключения: ключ передаётся на сервер один раз и сохраняется только в защищённом хранилище приложения.',
      steps: [
        'В интерфейсе после сохранения показывается только маска ключа.',
        'При редактировании карточки пустое поле ключа означает «не менять ключ».',
      ],
    },
    providersProviderLabel: {
      tip: 'Поле выбора провайдера из каталога: помогает автоматически подставить известные Base URL, тип авторизации и заголовки.',
      steps: [
        'Можно ничего не выбирать и ввести только Base URL и ключ вручную.',
        'Для своего шлюза выберите вариант custom.',
      ],
    },
    catalogTitle: {
      tip: 'Каталог провайдеров: зелёный статус «Подключено» означает, что у вас уже есть сохранённое подключение этого провайдера.',
      steps: [
        'У подключённого провайдера кнопка «Настроить» открывает редактор существующей карточки.',
        'У неподключённого кнопка «Подключить» заполняет форму нового подключения.',
      ],
    },
    connectionsTitle: {
      tip: 'Ваши подключения: каждая карточка показывает подключённую модель, контекст, цену, роли и позволяет редактировать настройки прямо на месте.',
      steps: [
        'Нажмите «Изменить» внутри карточки, чтобы поменять модель или цену.',
        'Ключ можно не вводить заново — он уже сохранён на сервере.',
      ],
    },
    sectionChains: {
      tip: '«Цепочки» — сохранённые чаты-цепочки задач: слева список цепочек, справа шаги и результаты. Результат предыдущего шага передаётся следующему как данные.',
      steps: [
        'Нажмите «+ Новая цепочка» слева или перенесите готовый промпт кнопкой «Продолжить в цепочке».',
        'Добавьте шаги и инструкции, сохраните изменения.',
        'Запустите процесс; при остановке или ошибке продолжите с места остановки без повторного запуска готовых шагов.',
      ],
    },
    chainsCreateCard: {
      tip: 'Карточка создания цепочки: шаблонная декомпозиция по категории задачи или новая цепочка с первым шагом.',
      steps: [
        'Нажмите «+ Новая цепочка» — создаётся цепочка с одним стартовым шагом.',
        'Шаблон по задаче доступен в свёрнутом блоке «Дополнительно».',
        'Создание цепочки не запускает модели.',
      ],
    },
    chainsListCard: {
      tip: 'Список ваших цепочек: как чаты — выберите цепочку слева, чтобы открыть её шаги справа.',
      steps: [
        'Используйте поиск по названию, чтобы быстро найти цепочку.',
        'Активная цепочка выделена рамкой.',
        'Удаление цепочки находится внутри открытой цепочки и требует подтверждения.',
      ],
    },
    chainsRunCard: {
      tip: 'Запуск цепочки: модель для шагов, лимиты бюджета в «Дополнительно», подтверждение плана и прогресс по шагам.',
      steps: [
        'Проверьте модель шагов и при необходимости лимиты.',
        'Подтвердите план запуска при платных моделях.',
        'Следите за прогрессом; «Продолжить с места остановки» не запускает готовые шаги повторно.',
      ],
    },
  };

  function mountTipAfter(element, tipText, key) {
    if (!element || !tipText || !window.GepaHelp) return;
    const marker = 'tip:' + key;
    if (element.getAttribute('data-tip-mounted') === marker) return;
    element.setAttribute('data-tip-mounted', marker);
    const tag = element.tagName ? element.tagName.toLowerCase() : '';
    const btn = GepaHelp.tipButton(tipText, 'Подсказка: ' + key);
    if (tag === 'label') {
      if (element.parentNode) element.parentNode.insertBefore(btn, element.nextSibling);
      else element.append(btn);
    } else {
      element.append(btn);
    }
  }

  function mountTipNextTo(element, tipText, key) {
    if (!element || !tipText || !window.GepaHelp) return;
    const marker = 'next-tip:' + key;
    if (element.getAttribute('data-next-tip-mounted') === marker) return;
    if (element.parentNode && element.parentNode.querySelector('.help-tip[data-help-key="' + key + '"]')) return;
    element.setAttribute('data-next-tip-mounted', marker);
    const btn = GepaHelp.tipButton(tipText, 'Подсказка: ' + key);
    btn.setAttribute('data-help-key', key);
    if (element.parentNode) element.parentNode.insertBefore(btn, element.nextSibling);
  }

  function mountElementHelp(container, key) {
    if (!container || !window.GepaHelp) return;
    if (key === 'new-price') {
      const heading = container.querySelector('h4, h3, .section-title');
      // «?» — в конец span заголовка (в инлайн-поток последней строки), чтобы
      // он не отрывался от заголовка и не вклинивался в середину фразы.
      const titleLabel = container.querySelector('#price-title-label') || heading;
      mountTipAfter(titleLabel, 'Цена модели нужна для защиты бюджета: провайдер не сообщил её автоматически. Укажите стоимость за 1 млн токенов один раз — она сохранится для этой модели.', 'price-required');
      const guide = GepaHelp.guideBlock([
        'Введите цену входа и выхода за 1 миллион токенов из прайса провайдера.',
        'Посмотрите ориентировочную оценку стоимости одного запроса.',
        'Нажмите «Сохранить цену» — цена сохранится за этой моделью (генерация сама не запустится). Если карточка появилась после ошибки генерации, кнопка «Сохранить цену и запустить» попросит подтвердить план и продолжит.',
      ]);
      if (!container.querySelector('details.section-guide') && heading && heading.parentNode) {
        heading.parentNode.insertBefore(guide, heading.nextSibling);
      }
      return;
    }
    if (key === 'new-result-card') {
      GepaHelp.attachSection(container, {
        id: 'new-result-card',
        tip: 'Готовый промпт от модели: скопируйте его, попросите модель улучшить или сохраните как версию; старые версии не затираются.',
        steps: [
          'Проверьте текст промпта и при необходимости нажмите «Улучшить».',
          'Сравните версии построчно и выберите подходящую.',
          'Скопируйте результат или сохраните его как новую версию.',
        ],
      });
      return;
    }
    if (key === 'new-error-card') {
      mountTipAfter(container.querySelector('.section-title'), 'Сообщение об ошибке: текст задачи сохранён в поле слева. Нажмите «Повторить» или выберите другую модель — тихого перехода на шаблон не происходит.', 'error-card');
    }
  }

  function mountStaticHelp() {
    if (!window.GepaHelp) return;
    const targets = [
      ['#section-new', SECTION_HELP.sectionNew],
      ['#new-prompt-card', SECTION_HELP.newInput],
      ['#prompt-empty-state', SECTION_HELP.newEmpty],
      ['#section-prompt', SECTION_HELP.sectionPrompt],
      ['#versions-card', SECTION_HELP.promptVersionsCard],
      ['#section-history', SECTION_HELP.historySection],
      ['#section-providers', SECTION_HELP.providersSection],
      ['#section-chains', SECTION_HELP.sectionChains],
    ];
    targets.forEach((pair) => {
      const el = document.querySelector(pair[0]);
      if (!el) return;
      if (el.getAttribute('data-static-help-mounted') === '1') return;
      el.setAttribute('data-static-help-mounted', '1');
      GepaHelp.attachSection(el, pair[1]);
    });
    // Карточки внутри «Эксперименты», «История», «Цепочки» — по порядку.
    const promptCards = document.querySelectorAll('#section-prompt > .card');
    if (promptCards[0]) GepaHelp.attachSection(promptCards[0], Object.assign({ id: 'prompt-task' }, SECTION_HELP.promptTaskCard));
    if (promptCards[1]) GepaHelp.attachSection(promptCards[1], Object.assign({ id: 'prompt-seed' }, SECTION_HELP.promptSeedCard));
    if (promptCards[2]) GepaHelp.attachSection(promptCards[2], Object.assign({ id: 'prompt-exp' }, SECTION_HELP.promptExperimentCard));
    const histCols = document.querySelectorAll('#section-history .history-columns > div');
    if (histCols[0]) GepaHelp.attachSection(histCols[0], Object.assign({ id: 'history-tasks' }, SECTION_HELP.historyTasksCol));
    if (histCols[1]) GepaHelp.attachSection(histCols[1], Object.assign({ id: 'history-runs' }, SECTION_HELP.historyRunsCol));
    const chainSidebar = document.querySelector('#chains-sidebar');
    if (chainSidebar) GepaHelp.attachSection(chainSidebar, Object.assign({ id: 'chains-list' }, SECTION_HELP.chainsListCard));
    const chainMain = document.querySelector('#chain-main');
    if (chainMain) GepaHelp.attachSection(chainMain, Object.assign({ id: 'chains-run' }, SECTION_HELP.chainsRunCard));

    // Кнопки «?» у ключевых подписей и заголовков (уникальные тексты).
    mountTipAfter($('#request-text-label'), SECTION_HELP.requestLabel.tip, 'request-label');
    mountTipAfter(document.querySelector('label[for="prompt-gen-model"]'), SECTION_HELP.modelLabel.tip, 'model-label');
    mountTipNextTo($('#btn-refresh-prompt-models'), SECTION_HELP.promptModelsRefresh.tip, 'refresh-prompt-models');
    mountTipAfter(document.querySelector('#prompt-quality-label'), SECTION_HELP.newQuality.tip, 'quality-label');
    mountTipNextTo($('#btn-clear-task-input'), 'Очищает поле ввода слева, чтобы вставить новое сырьё. Созданные версии справа и в истории сохраняются.', 'clear-task-input');
    mountTipAfter(document.querySelector('label[for="chain-task-model"]'), 'Модель, которая выполняет шаги цепочки. По умолчанию берётся модель роли task — у вас это основная настроенная модель.', 'chain-task-model-label');
    mountTipAfter(document.querySelector('label[for="conn-base-url"]'), SECTION_HELP.providersFormLabel.tip, 'base-url-label');
    mountTipAfter(document.querySelector('label[for="conn-api-key"]'), SECTION_HELP.providersKeyLabel.tip, 'api-key-label');
    mountTipAfter(document.querySelector('label[for="conn-provider"]'), SECTION_HELP.providersProviderLabel.tip, 'provider-label');
    const providerTitles = document.querySelectorAll('#section-providers .block-title');
    if (providerTitles[0]) mountTipAfter(providerTitles[0], SECTION_HELP.catalogTitle.tip, 'catalog-title');
    if (providerTitles[1]) mountTipAfter(providerTitles[1], SECTION_HELP.connectionsTitle.tip, 'connections-title');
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
    updatePromptModelMeta();
    updateActiveModelBadge();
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
    ensureTopPicker();
    $('#btn-submit-task').addEventListener('click', () => submitNewTask());
    const clearInputBtn = $('#btn-clear-task-input');
    if (clearInputBtn) clearInputBtn.addEventListener('click', () => clearTaskInput());
    document.querySelectorAll('input[name="prompt-quality"]').forEach((radio) => {
      radio.addEventListener('change', () => {
        resetNewPlanForQualityChange();
        const hint = $('#prompt-quality-hint');
        if (hint) hint.textContent = selectedPromptQuality() === 'pro'
          ? 'Профессиональный режим делает 2 запроса к модели — план расхода покажем до запуска.'
          : 'Быстрый режим делает 1 запрос к модели — план расхода покажем до запуска.';
      });
    });
    const chainSearch = $('#chain-search');
    if (chainSearch) chainSearch.addEventListener('input', () => {
      appState.chainSearch = chainSearch.value || '';
      renderChainsList();
    });
    const chainBack = $('#chain-back-btn');
    if (chainBack) chainBack.addEventListener('click', () => {
      const workspace = document.querySelector('.chains-workspace');
      if (workspace) workspace.classList.remove('is-chain-open');
      const sidebar = document.querySelector('#chains-sidebar');
      if (sidebar && sidebar.scrollIntoView) sidebar.scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
    const chainDeleteBtn = $('#btn-chain-delete');
    if (chainDeleteBtn) chainDeleteBtn.addEventListener('click', () => requestDeleteChain());
    const chainDeleteYes = $('#btn-chain-delete-yes');
    if (chainDeleteYes) chainDeleteYes.addEventListener('click', () => confirmDeleteChain());
    const chainDeleteCancel = $('#btn-chain-delete-cancel');
    if (chainDeleteCancel) chainDeleteCancel.addEventListener('click', () => {
      const box = $('#chain-delete-confirm');
      if (box) box.hidden = true;
    });
    const chainTitleInput = $('#chain-title-input');
    if (chainTitleInput) chainTitleInput.addEventListener('input', () => {
      if (chainDraft) {
        chainDraft.title = chainTitleInput.value;
        chainDraftDirty = true;
        markChainDirty();
      }
    });
    $('#request-text').addEventListener('keydown', (event) => {
      if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') {
        event.preventDefault();
        submitNewTask();
      }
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
    if (modelFilter) modelFilter.addEventListener('input', () => applyConnectionModelFilter(appState.topPicker));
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
        updatePromptModelMeta();
        updateActiveModelBadge();
        const check = $('#prompt-confirm-paid');
        if (check) check.checked = false;
        appState.promptPendingConfirm = null;
        const btn = $('#btn-generate');
        if (btn) btn.textContent = 'Сгенерировать промпт';
        const row = $('#prompt-confirm-row');
        if (row) row.hidden = true;
        const plan = $('#prompt-plan-preview');
        if (plan) clear(plan);
        removeBudgetConfirmBoxes();
        removePromptErrorCard();
        maybeShowPromptPriceCard();
      });
    }
    const refreshPromptModelsBtn = $('#btn-refresh-prompt-models');
    if (refreshPromptModelsBtn) {
      refreshPromptModelsBtn.addEventListener('click', () => { refreshPromptModels(); });
    }
    const requestTextInput = $('#request-text');
    if (requestTextInput) {
      requestTextInput.addEventListener('input', () => {
        if (document.querySelector('[data-testid="prompt-error-card"]')) {
          removePromptErrorCard();
        }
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
      const steps = chainDraft.steps || (chainDraft.steps = []);
      const prev = steps.length ? steps[steps.length - 1] : null;
      steps.push(makeNextStep(prev));
      normalizeStepLinks();
      chainDraftDirty = true;
      renderChainSteps();
      markChainDirty();
      const cards = document.querySelectorAll('#chain-steps .chain-step-card');
      const last = cards[cards.length - 1];
      const area = last ? last.querySelector('textarea') : null;
      if (area) area.focus();
    });
    $('#btn-chain-validate').addEventListener('click', () => validateChainDraft());
    const runValidate = $('#btn-chain-run-validate');
    if (runValidate) runValidate.addEventListener('click', () => validateChainDraft());
    $('#btn-chain-save').addEventListener('click', () => saveChainDraft());
    const legacyChainRunBtn = $('#btn-chain-run');
    if (legacyChainRunBtn) legacyChainRunBtn.addEventListener('click', () => runChainDraft(false));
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
      mountStaticHelp();
      loadPromptModelChoices();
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
