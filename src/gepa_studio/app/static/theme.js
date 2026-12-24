/*
 * GEPA Prompt Studio — переключатель темы оформления.
 *
 * Правила:
 * - Без браузерных хранилищ (web storage): выбор хранится в cookie `gepa_theme`
 *   (system | light | dark) и best-effort синхронизируется с сервером
 *   через /api/ui/preferences (data_dir/ui_preferences.json).
 * - Никаких внешних запросов и ресурсов; DOM обновляется только атрибутами.
 * - Тема применяется к <html>: data-theme (dark|light) и
 *   data-theme-preference (system|light|dark); color-scheme обновляется,
 *   чтобы нативные <select>/скроллбары/инпуты были в цветах темы.
 */
(function () {
  'use strict';

  var COOKIE_NAME = 'gepa_theme';
  var ALLOWED = ['system', 'light', 'dark'];
  var MEDIA_QUERY = '(prefers-color-scheme: dark)';
  var PREFERENCES_URL = '/api/ui/preferences';

  var switchBound = false;
  var mediaBound = false;
  var serverWatchBound = false;
  var initialized = false;

  function normalize(value) {
    return ALLOWED.indexOf(value) !== -1 ? value : 'system';
  }

  function readCookie() {
    try {
      var parts = document.cookie ? document.cookie.split('; ') : [];
      for (var i = 0; i < parts.length; i += 1) {
        var part = parts[i];
        var eq = part.indexOf('=');
        if (eq < 0) continue;
        if (part.slice(0, eq) !== COOKIE_NAME) continue;
        var raw = part.slice(eq + 1);
        var value;
        try {
          value = decodeURIComponent(raw);
        } catch (err) {
          value = raw;
        }
        return ALLOWED.indexOf(value) !== -1 ? value : null;
      }
    } catch (err) {
      /* чтение cookie недоступно — работаем как system */
    }
    return null;
  }

  function writeCookie(value) {
    try {
      var cookie = COOKIE_NAME + '=' + encodeURIComponent(value)
        + '; Path=/; Max-Age=31536000; SameSite=Lax';
      if (window.location && window.location.protocol === 'https:') {
        cookie += '; Secure';
      }
      document.cookie = cookie;
    } catch (err) {
      /* cookie недоступна — тема всё равно применится на текущей странице */
    }
  }

  function darkQuery() {
    try {
      if (typeof window.matchMedia === 'function') {
        return window.matchMedia(MEDIA_QUERY);
      }
    } catch (err) {
      /* matchMedia недоступен */
    }
    return null;
  }

  function systemResolved() {
    var query = darkQuery();
    try {
      if (query && query.matches) return 'dark';
    } catch (err) {
      /* игнорируем */
    }
    return 'light';
  }

  function getPreference() {
    var fromCookie = readCookie();
    return fromCookie || 'system';
  }

  function resolve(preference) {
    var pref = normalize(preference);
    return pref === 'system' ? systemResolved() : pref;
  }

  function syncSwitch(preference) {
    var pref = normalize(preference);
    var nodes;
    try {
      nodes = document.querySelectorAll('.theme-switch [data-theme-value]');
    } catch (err) {
      return;
    }
    for (var i = 0; i < nodes.length; i += 1) {
      var node = nodes[i];
      var value = node.getAttribute('data-theme-value');
      if (ALLOWED.indexOf(value) === -1) continue;
      node.setAttribute('aria-pressed', value === pref ? 'true' : 'false');
    }
  }

  function apply(preference) {
    var pref = normalize(preference);
    var resolved = pref === 'system' ? systemResolved() : pref;
    var root = document.documentElement;
    if (root) {
      root.setAttribute('data-theme', resolved);
      root.setAttribute('data-theme-preference', pref);
      try {
        root.style.setProperty('color-scheme', resolved);
      } catch (err) {
        /* без inline-стиля остаётся CSS-правило по data-theme */
      }
    }
    syncSwitch(pref);
    return resolved;
  }

  function pushServerPreference(preference) {
    if (typeof window.fetch !== 'function') return;
    try {
      var request = window.fetch(PREFERENCES_URL, {
        method: 'PUT',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          'Accept': 'application/json',
          'X-Studio-Request': '1'
        },
        body: JSON.stringify({ theme: preference })
      });
      if (request && typeof request.catch === 'function') {
        /* 401/404/сеть — молча: тема уже работает через cookie */
        request.catch(function () {});
      }
    } catch (err) {
      /* fetch недоступен/заблокирован — молча */
    }
  }

  function setPreference(value) {
    var pref = normalize(value);
    writeCookie(pref);
    apply(pref);
    pushServerPreference(pref);
    return pref;
  }

  function pullServerPreference() {
    if (typeof window.fetch !== 'function') return;
    try {
      var request = window.fetch(PREFERENCES_URL, {
        method: 'GET',
        credentials: 'same-origin',
        headers: { 'Accept': 'application/json' }
      });
      if (!request || typeof request.then !== 'function') return;
      request.then(function (response) {
        if (!response || !response.ok) return null;
        return response.json();
      }).then(function (data) {
        if (!data || typeof data !== 'object') return;
        var serverTheme = data.theme;
        if (ALLOWED.indexOf(serverTheme) === -1) return;
        /* Явный выбор в cookie всегда свежее сервера: не перетираем. */
        if (readCookie() !== null) return;
        if (serverTheme === 'system') return;
        if (getPreference() !== 'system') return;
        apply(serverTheme);
      }).catch(function () {
        /* 401/сеть/битый JSON — тихо игнорируем, тема уже стоит */
      });
    } catch (err) {
      /* fetch недоступен — тихо */
    }
  }

  function bindSwitch() {
    if (switchBound) return;
    switchBound = true;
    document.addEventListener('click', function (event) {
      var node = event.target;
      var button = null;
      while (node && node !== document) {
        if (node.nodeType === 1 && node.hasAttribute && node.hasAttribute('data-theme-value')) {
          button = node;
          break;
        }
        node = node.parentNode;
      }
      if (!button) return;
      var host = button.parentNode;
      var inSwitch = false;
      while (host && host !== document) {
        if (host.nodeType === 1 && host.classList && host.classList.contains('theme-switch')) {
          inSwitch = true;
          break;
        }
        host = host.parentNode;
      }
      if (!inSwitch) return;
      var value = button.getAttribute('data-theme-value');
      if (ALLOWED.indexOf(value) === -1) return;
      if (typeof event.preventDefault === 'function') event.preventDefault();
      setPreference(value);
    }, false);
  }

  function bindMedia() {
    if (mediaBound) return;
    var query = darkQuery();
    if (!query) return;
    mediaBound = true;
    var handler = function () {
      /* Живое следование ОС: только если пользователь выбрал «Как в системе». */
      if (getPreference() === 'system') apply('system');
    };
    try {
      if (typeof query.addEventListener === 'function') {
        query.addEventListener('change', handler);
      } else if (typeof query.addListener === 'function') {
        query.addListener(handler);
      }
    } catch (err) {
      /* старый браузер без подписки */
    }
  }

  function init() {
    if (!document.documentElement) return GepaTheme;
    apply(getPreference());
    bindSwitch();
    bindMedia();
    if (!initialized) {
      initialized = true;
      /* Даём DOM достроиться, чтобы aria-pressed попал на кнопки шапки. */
      if (document.readyState === 'loading') {
        serverWatchBound = true;
        document.addEventListener('DOMContentLoaded', function () {
          apply(getPreference());
          pullServerPreference();
        }, false);
      } else if (!serverWatchBound) {
        serverWatchBound = true;
        pullServerPreference();
      }
    }
    return GepaTheme;
  }

  var GepaTheme = {
    COOKIE_NAME: COOKIE_NAME,
    PREFERENCES_URL: PREFERENCES_URL,
    allowed: ALLOWED.slice(),
    getPreference: getPreference,
    resolve: resolve,
    apply: apply,
    setPreference: setPreference,
    init: init
  };

  window.GepaTheme = GepaTheme;

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () {
      init();
    }, false);
  } else {
    init();
  }
})();
