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
      throw new ApiError('Внешние адреса запрещены: интерфейс работает только с локальным API приложения.', 0, null);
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
        'Не удалось связаться с локальным сервером GEPA Studio. Проверьте, что приложение запущено, и обновите страницу.',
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
    activeRun: null,
    examplesLoaded: false,
    mode: 'QUICK',
    currentTaskId: null,
    generated: {},
    previewKey: null,
    confirmKey: null,
    pollRunId: null,
    pollTimer: null,
    historyTasks: [],
    historyRuns: [],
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
    custom_header: 'Особый секретный заголовок',
    none: 'Без авторизации',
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
    } else if (name === 'history') {
      loadHistory();
    } else if (name === 'providers') {
      loadProvidersSection();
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
        ? el('p', { class: 'muted small', text: 'Показан снимок из истории: уточняющие вопросы в снимке не сохраняются.' })
        : null));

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
        container.append(renderQuestions(state));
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

  function renderQuestions(state) {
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
        renderTaskState($('#task-state'), updated, { questions: true, readyButton: true });
        if (updated.status === 'ready') {
          showToast('Уточнений больше нет — задача готова к генерации промпта.', 'success');
        }
        $('#task-state').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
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
    appState.previewKey = null;
    appState.confirmKey = null;
    $('#confirm-row').hidden = true;
    $('#confirm-paid').checked = false;
    $('#btn-launch').textContent = 'Запустить эксперимент';
    const cached = appState.currentTaskId ? appState.generated[appState.currentTaskId] : null;
    if (cached) renderPrompt($('#prompt-output'), cached);
    updateLaunchState();
    if (appState.currentTaskId) refreshPreview();
  }

  function generationMethodLabel(method) {
    if (method === 'template') return 'Шаблонная генерация (офлайн, без моделей)';
    if (method === 'demo') return 'Демо-генерация (данные подменены)';
    if (typeof method === 'string' && method.indexOf('provider:') === 0) {
      return 'Модельная генерация: ' + method.slice('provider:'.length);
    }
    return method ? String(method) : '—';
  }

  async function generatePrompt() {
    const taskId = appState.currentTaskId;
    if (!taskId) {
      setInlineError($('#prompt-error'), 'Сначала выберите задачу.');
      return;
    }
    setInlineError($('#prompt-error'), null);
    renderLoading($('#prompt-output'), 'Генерируем промпт…');
    try {
      const prompt = await api('api/tasks/' + encodeURIComponent(taskId) + '/prompt', {
        method: 'POST',
        body: {
          generator: $('#generator-kind').value || 'template',
          allow_not_ready: $('#allow-not-ready').checked,
        },
      });
      appState.generated[taskId] = prompt;
      renderPrompt($('#prompt-output'), prompt);
      updateLaunchState();
      if (prompt.ready === false) {
        showToast('Промпт создан, но задача не готова: результат помечен предупреждениями.', 'info');
      }
    } catch (err) {
      clear($('#prompt-output'));
      setInlineError($('#prompt-error'), err.message);
      updateLaunchState();
    }
  }

  function renderPrompt(container, prompt) {
    clear(container);
    const wrap = el('div', { class: 'prompt-result' });
    wrap.append(el('p', { class: 'muted small', text: 'Метод: ' + generationMethodLabel(prompt.generation_method) }));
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
    $('#confirm-row').hidden = true;
    $('#confirm-paid').checked = false;
    $('#btn-launch').textContent = 'Запустить эксперимент';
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
      wrap.append(el('table', { class: 'data-table' },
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
          el('td', { text: model.price_state === 'declared' ? 'заявленная цена (не подтверждена биллингом)' : 'цена неизвестна' }))))));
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

  function updateLaunchState() {
    const launchBtn = $('#btn-launch');
    const hint = $('#launch-hint');
    if (!launchBtn || !hint) return;
    const taskId = appState.currentTaskId;
    const mode = appState.mode || 'QUICK';
    const busy = appState.pollRunId !== null;
    const hasSeed = Boolean(taskId && appState.generated[taskId]);
    const previewReady = appState.previewKey === taskId + '|' + mode;
    const confirmNeeded = appState.confirmKey === taskId + '|' + mode && !$('#confirm-paid').checked;
    launchBtn.disabled = busy || !taskId || !hasSeed || !previewReady || confirmNeeded;
    if (busy) {
      hint.textContent = 'Эксперимент выполняется — дождитесь завершения или нажмите «Остановить».';
    } else if (!taskId) {
      hint.textContent = 'Выберите задачу выше.';
    } else if (!hasSeed) {
      hint.textContent = 'Сначала сгенерируйте промпт: он станет исходным (seed) для эксперимента.';
    } else if (!previewReady) {
      hint.textContent = 'Покажите оценку бюджета перед запуском.';
    } else if (confirmNeeded) {
      hint.textContent = 'Подтвердите запуск: галочка «Подтверждаю запуск» выше.';
    } else {
      hint.textContent = 'Готово к запуску. Помните: гарантированного жёсткого лимита нет.';
    }
  }

  async function launchRun() {
    const taskId = appState.currentTaskId;
    const mode = appState.mode || 'QUICK';
    if (!taskId) {
      setInlineError($('#prompt-error'), 'Сначала выберите задачу.');
      return;
    }
    setInlineError($('#prompt-error'), null);
    try {
      const data = await api('api/runs', {
        method: 'POST',
        body: {
          task_id: taskId,
          mode,
          providers: {},
          budget: {},
          confirm_paid: $('#confirm-paid').checked,
          // Explicit model selections (contract C): the backend validates
          // them and refuses a closed gate with a Russian message.
          selection: collectLaunchSelection(),
        },
      });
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
      if (err.status === 403 && err.data && err.data.planned) {
        renderPreview($('#budget-preview'), err.data.planned);
        appState.previewKey = taskId + '|' + mode;
        appState.confirmKey = taskId + '|' + mode;
        $('#confirm-row').hidden = false;
        $('#btn-launch').textContent = 'Подтвердить и запустить';
        setInlineError($('#prompt-error'), err.message);
      } else {
        setInlineError($('#prompt-error'), err.message);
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
      // The continuation mark is filled in after the session check (async).
      api('api/tasks/' + encodeURIComponent(task.task_id) + '/session')
        .then(() => {
          const mark = el('span', { class: 'chip chip-ok', text: 'можно продолжить' });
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
      list.append(el('li', { class: 'item-card' },
        el('div', { class: 'row-gap' },
          runStatusBadge(run),
          badge('Режим ' + (run.mode || '—'), 'muted'),
          run.demo ? badge('ДЕМО', 'demo') : null,
          el('span', { class: 'muted small', text: fmtDate(run.created_at) })),
        el('button', {
          class: 'btn btn-ghost btn-small',
          type: 'button',
          text: 'Открыть результат',
          onclick: () => openHistoryRun(run.run_id),
        })));
    });
    box.append(list);
  }

  async function openHistoryTask(taskId) {
    const box = $('#history-details');
    renderLoading(box, 'Загружаем задачу…');
    try {
      const state = await api('api/tasks/' + encodeURIComponent(taskId));
      renderTaskState(box, state, { questions: false });
      box.append(el('div', { class: 'row-gap' },
        el('button', { class: 'btn btn-ghost btn-small', type: 'button', text: 'Скрыть', onclick: () => clear(box) })));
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
        el('button', { class: 'btn btn-ghost btn-small', type: 'button', text: 'Скрыть', onclick: () => clear(box) })));
      box.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    } catch (err) {
      clear(box);
      box.append(errorBox(err.message));
    }
  }

  // ============================================================
  // 10. Section "AI providers and models"
  // ============================================================

  const LIVE_CHECK_EXPLANATION = 'Живые проверки отключены до отдельного решения владельца';

  async function loadProvidersSection() {
    renderLoading($('#providers-catalog'), 'Загружаем каталог провайдеров…');
    renderLoading($('#connections-list'), 'Загружаем подключения…');
    try {
      const providersData = await api('api/providers');
      const connectionsData = await api('api/connections');
      const providers = providersData.providers || [];
      renderCatalog($('#providers-catalog'), providers);
      const datalist = $('#provider-names');
      datalist.replaceChildren();
      providers.forEach((provider) => {
        datalist.append(el('option', { value: provider.name }));
      });
      renderConnections($('#connections-list'), connectionsData.connections || []);
    } catch (err) {
      clear($('#providers-catalog'));
      $('#providers-catalog').append(errorBox(err.message));
      clear($('#connections-list'));
      $('#connections-list').append(errorBox(err.message));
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
      container.append(el('div', { class: 'card provider-card' },
        el('h4', { text: provider.title || provider.name || 'Провайдер' }),
        el('p', { class: 'mono small muted', text: provider.name || '' }),
        el('div', { class: 'row-gap' },
          badge(status.text, status.kind),
          badge('В каталоге', 'muted')),
        provider.notes ? el('p', { class: 'muted small', text: provider.notes }) : null));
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
    kv.append(kvRow('Моделей в локальном каталоге', String(connection.models_count === null || connection.models_count === undefined ? 0 : connection.models_count)));
    card.append(kv);

    // Live checks are disabled in this build: honest, always-off buttons.
    card.append(el('div', { class: 'row-gap live-actions' },
      el('button', { class: 'btn btn-ghost btn-small', type: 'button', disabled: true, title: LIVE_CHECK_EXPLANATION }, 'Проверить подключение'),
      el('button', { class: 'btn btn-ghost btn-small', type: 'button', disabled: true, title: LIVE_CHECK_EXPLANATION }, 'Получить модели')));
    card.append(el('p', { class: 'muted small', text: LIVE_CHECK_EXPLANATION + '. Кнопки станут доступны только после явного решения владельца приложения.' }));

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
    renderLoading(box, 'Читаем локальный каталог моделей…');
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
          : emptyState('В локальном каталоге пока нет моделей: добавьте Model ID ниже.'));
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
          + '» из локального каталога этого подключения?');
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

  function clearFormFields() {
    ['#conn-name', '#conn-provider', '#conn-base-url', '#conn-default-model', '#conn-api-key',
      '#conn-secret-headers', '#conn-safe-headers', '#conn-max-cost', '#conn-max-calls',
      '#conn-price-in', '#conn-price-out', '#conn-auth-header-name'].forEach((selector) => {
      const node = $(selector);
      if (node) node.value = '';
    });
    $('#conn-auth-type').value = 'bearer';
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
    event.preventDefault();
    const status = $('#connection-form-status');
    clear(status);
    const name = $('#conn-name').value.trim();
    const provider = $('#conn-provider').value.trim();
    const baseUrl = $('#conn-base-url').value.trim();
    const defaultModel = $('#conn-default-model').value.trim();
    const problems = [];
    if (!name) problems.push('укажите название');
    if (!provider) problems.push('укажите провайдера');
    if (!baseUrl) problems.push('укажите Base URL');
    if (!defaultModel) problems.push('укажите Model ID по умолчанию');
    if (problems.length) {
      status.append(errorBox('Не хватает данных: ' + problems.join(', ') + '.'));
      return;
    }
    let secretHeaders;
    let safeHeaders;
    try {
      secretHeaders = parseHeaderLines($('#conn-secret-headers').value);
      safeHeaders = parseHeaderLines($('#conn-safe-headers').value);
    } catch (err) {
      status.append(errorBox(err.message));
      return;
    }
    const body = {
      name,
      provider,
      base_url: baseUrl,
      default_model: defaultModel,
      auth_type: $('#conn-auth-type').value || 'bearer',
    };
    if (body.auth_type === 'custom_header') {
      // The header NAME is not a secret: it is stored in the plain config.
      const headerName = $('#conn-auth-header-name').value.trim();
      if (!headerName) {
        status.append(errorBox('Для типа «Особый секретный заголовок» укажите имя заголовка авторизации.'));
        return;
      }
      body.auth_header_name = headerName;
    }
    const apiKey = $('#conn-api-key').value;
    if (apiKey) body.api_key = apiKey;
    if (Object.keys(secretHeaders).length) body.secret_headers = secretHeaders;
    if (Object.keys(safeHeaders).length) body.safe_headers = safeHeaders;
    for (const pair of [['max_cost_usd', '#conn-max-cost'], ['max_calls', '#conn-max-calls'],
      ['price_input_per_1m', '#conn-price-in'], ['price_output_per_1m', '#conn-price-out']]) {
      // Filled fields must parse as FINITE numbers (review F6); empty stays
      // unset — the key is simply not sent on creation.
      const node = $(pair[1]);
      const result = parseNumericField(node.value);
      if (result.error) {
        setFieldInvalid(node, true);
        status.append(errorBox(result.error));
        node.focus();
        return;
      }
      setFieldInvalid(node, false);
      if (result.value !== null) body[pair[0]] = result.value;
    }
    const submitBtn = $('#connection-form').querySelector('button[type="submit"]');
    if (submitBtn) submitBtn.disabled = true;
    const finish = () => {
      if (submitBtn) submitBtn.disabled = false;
    };
    api('api/connections', { method: 'POST', body }).then(() => {
      clearFormFields();
      status.append(successBox('Подключение добавлено. Ключ (если введён) сохранён только в защищённом хранилище приложения — интерфейс его больше не показывает.'));
      showToast('Подключение добавлено.', 'success');
      loadProvidersSection();
      finish();
    }).catch((err) => {
      status.append(errorBox(err.message));
      finish();
    });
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
      const body = auto ? { task_id: taskId } : {};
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
    const payload = {
      title: $('#chain-title-input').value.trim() || 'Цепочка',
      steps: chainDraft.steps || [],
    };
    try {
      await api('api/chains/' + encodeURIComponent(chainDraft.chain_id), {
        method: 'PUT', body: payload,
      });
      showToast('Цепочка сохранена.', 'success');
    } catch (err) {
      showToast('Не удалось сохранить цепочку: ' + err.message, 'error');
    }
  }

  async function validateChainDraft() {
    try {
      const data = await api('api/chains/' + encodeURIComponent(chainDraft.chain_id) + '/validate', {
        method: 'POST', body: {},
      });
      const problems = (data && data.problems) || [];
      if (problems.length) {
        showToast('Проверка нашла проблемы: ' + problems.length, 'error');
      } else {
        showToast('Проверка пройдена: проблем нет.', 'success');
      }
      return problems;
    } catch (err) {
      showToast('Проверка недоступна: ' + err.message, 'error');
      return null;
    }
  }

  async function runChainDraft() {
    try {
      const data = await api('api/chains/' + encodeURIComponent(chainDraft.chain_id) + '/runs', {
        method: 'POST', body: {},
      });
      showToast('Цепочка запущена.', 'success');
      pollChainRun(data.run_id || data.chain_id);
    } catch (err) {
      showToast('Запуск не выполнен: ' + err.message, 'error');
    }
  }

  function pollChainRun(runId) {
    // Chain runs report through the same run status endpoint; the poll is
    // best-effort and never blocks the editor.
    const timer = window.setInterval(async () => {
      try {
        const run = await api('api/runs/' + encodeURIComponent(runId));
        if (run.status === 'completed' || run.status === 'stopped_by_user'
            || run.status === 'stopped_by_budget' || run.status === 'error') {
          window.clearInterval(timer);
          showToast('Цепочка завершена.', 'success');
        }
      } catch (err) {
        window.clearInterval(timer);
      }
    }, 1000);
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
    const box = $('#versions-list');
    renderLoading(box, 'Загружаем версии…');
    try {
      const data = await api('api/tasks/' + encodeURIComponent(appState.currentTaskId) + '/versions');
      const versions = (data && data.versions) || [];
      if (!versions.length) {
        clear(box);
        box.append(el('p', { class: 'muted small', text: 'Версий пока нет: сохраните первую после генерации промпта.' }));
        return;
      }
      renderVersionsList(box, versions);
    } catch (err) {
      clear(box);
      box.append(errorBox('Версии недоступны: ' + err.message));
    }
  }

  function renderVersionsList(container, versions) {
    clear(container);
    const list = el('ul', { class: 'item-list' });
    versions.forEach((version) => {
      const item = el('li', { class: 'item-card' });
      item.append(el('div', { class: 'row-gap' },
        el('strong', { text: 'Версия ' + (version.version_number || '—') }),
        version.needs_review ? badge('требует проверки: требования задачи изменились', 'warn') : badge('актуальна', 'ok')));
      item.append(el('div', { class: 'muted small', text: 'Источник: ' + (version.source || '—') + ' · ' + fmtDate(version.created_at) }));
      const actions = el('div', { class: 'row-gap' });
      actions.append(el('button', {
        class: 'btn btn-ghost btn-small', type: 'button', text: 'Восстановить как новую версию',
        onclick: () => restoreVersion(version),
      }));
      actions.append(el('button', {
        class: 'btn btn-ghost btn-small', type: 'button', text: 'Сравнить',
        onclick: () => compareVersion(version),
      }));
      item.append(actions);
      list.append(item);
    });
    container.replaceChildren(list);
  }

  async function restoreVersion(version) {
    try {
      await api('api/versions/' + encodeURIComponent(version.version_id) + '/restore', {
        method: 'POST', body: {},
      });
      showToast('Версия восстановлена как новая.', 'success');
      loadVersions();
    } catch (err) {
      showToast('Не удалось восстановить версию: ' + err.message, 'error');
    }
  }

  // Saving a version keeps the user's text intact: the note is read from
  // the field, the prompt text from the current task's generated prompt.
  async function saveVersionNote() {
    const status = $('#versions-status');
    const noteInput = $('#versions-note');
    const note = (noteInput && noteInput.value ? noteInput.value : '').trim();
    const promptText = (appState.generated[appState.currentTaskId] || {}).prompt_text || '';
    try {
      await api('api/versions', {
        method: 'POST',
        body: {
          text: promptText,
          source: 'manual',
          note,
        },
      });
      showToast('Версия сохранена.', 'success');
      loadVersions();
    } catch (err) {
      status.textContent = 'Не удалось сохранить версию: ' + err.message;
    }
  }

  function compareVersion(version) {
    // Side-by-side comparison of two selected versions (contract C4).
    const box = $('#versions-list');
    const compare = el('div', { class: 'compare-grid' },
      el('div', {}, el('h4', { text: 'Выбранная версия' }), codeBlock(version.text || '')),
      el('div', {}, el('h4', { text: 'Текущий промпт' }), codeBlock(appState.generated[appState.currentTaskId] ? appState.generated[appState.currentTaskId].prompt_text : '')));
    box.prepend(compare);
  }

  // ============================================================
  // 12. Model selection for the run (roles -> concrete models)
  // ============================================================

  let launchChoices = []; // available (connection, model) pairs from the API

  // The role -> selection map the launch sends to the backend (only roles
  // with a chosen model are included).
  function collectLaunchSelection() {
    const selection = {};
    launchChoices.forEach(() => {});
    document.querySelectorAll('#launch-roles select').forEach((select) => {
      if (select.value) selection[select.dataset.role || ''] = {
        connection_id: select.value.split('|')[0] || '',
        model_id: select.value.split('|')[1] || '',
      };
    });
    return selection;
  }

  async function loadLaunchChoices() {
    try {
      const data = await api('api/launch/choices');
      launchChoices = (data && data.choices) || [];
    } catch (err) {
      launchChoices = [];
    }
    renderLaunchRoles();
  }

  function renderLaunchRoles() {
    const box = $('#launch-roles');
    if (!box) return;
    clear(box);
    const roles = ['task', 'reflection', 'evaluator'];
    roles.forEach((role) => {
      const select = el('select', {
        class: 'input', id: 'launch-role-' + role,
        'aria-label': 'Модель для роли ' + role,
        'data-role': role,
      });
      select.append(el('option', { value: '', text: '— модель не выбрана —' }));
      launchChoices.forEach((choice) => {
        const label = (choice.connection_name || choice.connection_id)
          + ' · ' + (choice.model_id || '?');
        const option = el('option', { value: choice.connection_id + '|' + choice.model_id, text: label });
        if (choice.demo) option.setAttribute('data-demo', '1');
        select.append(option);
      });
      select.value = appState.launchSelection[role] || '';
      select.addEventListener('change', () => {
        appState.launchSelection[role] = select.value;
      });
      const wrap = el('div', { class: 'field' },
        el('label', { for: 'launch-role-' + role, text: 'Роль: ' + role }),
        select);
      box.append(wrap);
    });
  }

  // ============================================================
  // 13. Global state, demo banner, init
  // ============================================================

  function applyAppState(state) {
    if (!state) return;
    appState.demoMode = Boolean(state.demo_mode);
    $('#demo-banner').hidden = !appState.demoMode;
    appState.liveCallsEnabled = Boolean(state.live_calls_enabled);
    $('#app-version').textContent = (state.app ? 'Приложение: ' + state.app : 'GEPA Prompt Studio')
      + (state.version ? ' · версия ' + state.version : '');
    appState.activeRun = state.active_run || null;
    renderActiveRunNote();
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
    $('#btn-refresh-history').addEventListener('click', () => loadHistory());
    $('#history-task-filter').addEventListener('change', () => renderHistoryRuns());
    $('#connection-form').addEventListener('submit', onConnectionFormSubmit);
    $('#conn-auth-type').addEventListener('change', updateAuthHeaderFieldVisibility);
    $('#btn-reset-connection-form').addEventListener('click', clearFormFields);
    $('#btn-save-version').addEventListener('click', () => saveVersionNote());
    $('#btn-refresh-versions').addEventListener('click', () => loadVersions());
    $('#btn-create-chain').addEventListener('click', () => createChain(true));
    $('#btn-create-empty-chain').addEventListener('click', () => createChain(false));
    $('#btn-chain-add-step').addEventListener('click', () => {
      chainDraft.steps.push({ title: '', goal: '', prompt_text: '' });
      renderChainSteps();
    });
    $('#btn-chain-validate').addEventListener('click', () => validateChainDraft());
    $('#btn-chain-save').addEventListener('click', () => saveChainDraft());
    $('#btn-chain-run').addEventListener('click', () => runChainDraft());
  }

  function init() {
    wireStaticHandlers();
    renderModes($('#modes-list'));
    window.addEventListener('hashchange', () => showSection(currentSectionName()));
    showSection(currentSectionName());
    loadLaunchChoices();
    api('api/state').then((state) => {
      applyAppState(state);
    }).catch((err) => {
      showToast(err.message, 'error');
    });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
