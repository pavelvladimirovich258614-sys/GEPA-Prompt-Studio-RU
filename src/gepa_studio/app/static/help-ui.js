/*
 * GEPA Prompt Studio — движок подсказок «?» и свёрнутых инструкций разделов.
 *
 * Правила:
 * - Vanilla JS, IIFE, 'use strict', без браузерных хранилищ (web storage),
 *   без innerHTML и без внешних запросов. Текст подсказок и шагов — только textContent.
 * - Один общий попап <div class="tooltip-popover" role="tooltip" hidden> в document.body,
 *   поэтому overflow-карточки его не обрезают.
 * - Позиционирование — локальный Floating UI (vendor/floating-ui.min.js):
 *   глобалы window.FloatingUIDOM (+ window.FloatingUICore). Если окно FloatingUI
 *   уже занято или сборка недоступна — используется встроенный fallback (fixed
 *   позиционирование по getBoundingClientRect с зажимом в viewport).
 * - Открытие: hover (задержка 80 мс), focusin (сразу), click/tap (переключение).
 *   Закрытие: mouseleave с паузой 150 мс (можно навести курсор на попап),
 *   focusout, повторный click, pointerdown вне, Escape (с возвратом фокуса).
 *
 * Публичный API: window.GepaHelp — см. .bb/tmp/fleet-ai/f2-handoff.md
 */
(function () {
  'use strict';

  var POPOVER_ID = 'gepa-help-tooltip';
  var HOVER_OPEN_DELAY = 80;
  var HOVER_CLOSE_GRACE = 150;
  var VIEWPORT_PADDING = 8;
  var GUIDE_SUMMARY = 'Как этим пользоваться — инструкция';

  var tipTexts = new WeakMap();
  var registry = Object.create(null);
  var pop = null;
  var active = null; // { button: Element, pinned: boolean }
  var openTimer = 0;
  var closeTimer = 0;
  var autoUpdateCleanup = null;
  var fallbackUnbind = null;
  var skipFocusAnchor = null;
  var bound = false;

  function hasOwn(obj, key) {
    return Object.prototype.hasOwnProperty.call(obj, key);
  }

  function shallowCopy(source) {
    var out = {};
    var key;
    for (key in source) {
      if (hasOwn(source, key)) out[key] = source[key];
    }
    return out;
  }

  function getFloatingUI() {
    var fui = null;
    try {
      fui = window.FloatingUIDOM || window.FloatingUI || null;
    } catch (err) {
      fui = null;
    }
    if (fui && typeof fui.computePosition === 'function') {
      try {
        if (!window.FloatingUI) window.FloatingUI = fui;
      } catch (err) {
        /* алиас не критичен */
      }
      return fui;
    }
    return null;
  }

  function closestHelpTip(node) {
    var cur = node;
    while (cur && cur !== document) {
      if (cur.nodeType === 1 && cur.classList && cur.classList.contains('help-tip')) {
        return cur;
      }
      cur = cur.parentNode;
    }
    return null;
  }

  function tipTextOf(button) {
    if (!button) return '';
    var stored = tipTexts.get(button);
    if (stored) return stored;
    var attr = button.getAttribute('data-help-tip') || button.getAttribute('data-tip');
    return attr ? String(attr) : '';
  }

  /* ------------------------------------------------------------
   * Общий попап
   * ------------------------------------------------------------ */

  function ensurePopover() {
    if (pop && pop.parentNode) return pop;
    var existing = document.getElementById(POPOVER_ID);
    if (existing) {
      pop = existing;
      if (!pop.classList.contains('tooltip-popover')) pop.classList.add('tooltip-popover');
      if (!pop.getAttribute('role')) pop.setAttribute('role', 'tooltip');
      return pop;
    }
    if (!document.body && !document.documentElement) return null;
    pop = document.createElement('div');
    pop.className = 'tooltip-popover';
    pop.id = POPOVER_ID;
    pop.setAttribute('role', 'tooltip');
    pop.hidden = true;
    (document.body || document.documentElement).appendChild(pop);
    return pop;
  }

  function applyPosition(x, y, placement) {
    if (!pop) return;
    var nx = Number.isFinite(x) ? Math.round(x) : 0;
    var ny = Number.isFinite(y) ? Math.round(y) : 0;
    pop.style.left = nx + 'px';
    pop.style.top = ny + 'px';
    if (placement) pop.setAttribute('data-placement', placement);
  }

  /* Запасное позиционирование без Floating UI: над кнопкой, с зажимом в viewport. */
  function placeFallback(anchor) {
    var p = ensurePopover();
    if (!p || !anchor || typeof anchor.getBoundingClientRect !== 'function') return;
    var rect = anchor.getBoundingClientRect();
    var docEl = document.documentElement;
    var vw = window.innerWidth || (docEl && docEl.clientWidth) || 0;
    var vh = window.innerHeight || (docEl && docEl.clientHeight) || 0;
    var pw = p.offsetWidth || 0;
    var ph = p.offsetHeight || 0;
    var pad = VIEWPORT_PADDING;
    var left = rect.left + (rect.width / 2) - (pw / 2);
    var maxLeft = vw - pad - pw;
    if (left > maxLeft) left = maxLeft;
    if (left < pad) left = pad;
    var top = rect.top - ph - pad;
    var placement = 'top';
    if (top < pad) {
      top = rect.bottom + pad;
      placement = 'bottom';
    }
    var maxTop = vh - pad - ph;
    if (top > maxTop) top = maxTop;
    if (top < pad) top = pad;
    applyPosition(left, top, placement);
  }

  function computeAndPlace(anchor) {
    var p = ensurePopover();
    if (!p) return;
    var fui = getFloatingUI();
    if (!fui) {
      placeFallback(anchor);
      return;
    }
    var middleware = [];
    if (typeof fui.offset === 'function') middleware.push(fui.offset(8));
    if (typeof fui.flip === 'function') middleware.push(fui.flip());
    if (typeof fui.shift === 'function') middleware.push(fui.shift({ padding: VIEWPORT_PADDING }));
    var pending;
    try {
      pending = fui.computePosition(anchor, p, {
        strategy: 'fixed',
        placement: 'top',
        middleware: middleware
      });
    } catch (err) {
      placeFallback(anchor);
      return;
    }
    Promise.resolve(pending).then(function (result) {
      if (!active || active.button !== anchor) return;
      if (!pop || pop.hidden || !result) return;
      applyPosition(result.x, result.y, result.placement);
    }).catch(function () {
      if (active && active.button === anchor) placeFallback(anchor);
    });
  }

  function stopAutoUpdate() {
    if (typeof autoUpdateCleanup === 'function') {
      try { autoUpdateCleanup(); } catch (err) { /* игнорируем */ }
    }
    autoUpdateCleanup = null;
    if (typeof fallbackUnbind === 'function') {
      try { fallbackUnbind(); } catch (err) { /* игнорируем */ }
    }
    fallbackUnbind = null;
  }

  function startAutoUpdate(anchor) {
    stopAutoUpdate();
    var fui = getFloatingUI();
    if (fui && typeof fui.autoUpdate === 'function') {
      try {
        autoUpdateCleanup = fui.autoUpdate(anchor, pop, function () {
          if (active && active.button === anchor) computeAndPlace(anchor);
        });
        return;
      } catch (err) {
        autoUpdateCleanup = null;
      }
    }
    var handler = function () {
      if (active && active.button === anchor && pop && !pop.hidden) placeFallback(anchor);
    };
    window.addEventListener('resize', handler, true);
    window.addEventListener('scroll', handler, true);
    fallbackUnbind = function () {
      window.removeEventListener('resize', handler, true);
      window.removeEventListener('scroll', handler, true);
    };
  }

  function openTip(button, source) {
    if (!button || !button.isConnected) return;
    clearTimeout(openTimer);
    openTimer = 0;
    clearTimeout(closeTimer);
    closeTimer = 0;
    var text = tipTextOf(button);
    if (!text) return;
    if (active && active.button === button) {
      if (source === 'click') active.pinned = true;
      return;
    }
    if (active) closeTip(false);
    var p = ensurePopover();
    if (!p) return;
    p.textContent = text;
    p.hidden = false;
    button.setAttribute('aria-describedby', POPOVER_ID);
    button.setAttribute('data-help-open', 'true');
    active = { button: button, pinned: source === 'click' };
    /* Сначала синхронный fallback (без прыжка в угол), затем уточнение Floating UI. */
    placeFallback(button);
    computeAndPlace(button);
    startAutoUpdate(button);
  }

  function closeTip(restoreFocus) {
    clearTimeout(openTimer);
    openTimer = 0;
    clearTimeout(closeTimer);
    closeTimer = 0;
    stopAutoUpdate();
    var previous = active;
    active = null;
    if (previous && previous.button) {
      previous.button.removeAttribute('aria-describedby');
      previous.button.removeAttribute('data-help-open');
    }
    if (pop) {
      pop.hidden = true;
      pop.textContent = '';
      pop.removeAttribute('data-placement');
      pop.style.left = '';
      pop.style.top = '';
    }
    if (restoreFocus && previous && previous.button && previous.button.isConnected) {
      skipFocusAnchor = previous.button;
      try {
        previous.button.focus({ preventScroll: true });
      } catch (err) {
        try { previous.button.focus(); } catch (err2) { /* фокус не критичен */ }
      }
      skipFocusAnchor = null;
    }
  }

  function scheduleClose() {
    clearTimeout(closeTimer);
    closeTimer = window.setTimeout(function () {
      closeTimer = 0;
      if (active && !active.pinned) closeTip(false);
    }, HOVER_CLOSE_GRACE);
  }

  /* ------------------------------------------------------------
   * Делегированные обработчики
   * ------------------------------------------------------------ */

  function onMouseOver(event) {
    var btn = closestHelpTip(event.target);
    if (btn) {
      clearTimeout(closeTimer);
      closeTimer = 0;
      if (active && active.button === btn) {
        clearTimeout(openTimer);
        openTimer = 0;
        return;
      }
      clearTimeout(openTimer);
      openTimer = window.setTimeout(function () {
        openTimer = 0;
        openTip(btn, 'hover');
      }, HOVER_OPEN_DELAY);
      return;
    }
    if (pop && pop.contains(event.target)) {
      clearTimeout(closeTimer);
      closeTimer = 0;
    }
  }

  function onMouseOut(event) {
    var btn = closestHelpTip(event.target);
    var related = event.relatedTarget || null;
    if (btn) {
      if (related && (btn.contains(related) || (pop && pop.contains(related)))) return;
      clearTimeout(openTimer);
      openTimer = 0;
      if (active && active.button === btn && !active.pinned) scheduleClose();
      return;
    }
    if (pop && pop.contains(event.target)) {
      if (related && (pop.contains(related) || (active && active.button && active.button.contains(related)))) return;
      if (active && !active.pinned) scheduleClose();
    }
  }

  function onFocusIn(event) {
    var btn = closestHelpTip(event.target);
    if (!btn) return;
    if (btn === skipFocusAnchor) return;
    openTip(btn, 'focus');
  }

  function onFocusOut(event) {
    var btn = closestHelpTip(event.target);
    if (!btn) return;
    var related = event.relatedTarget || null;
    if (related && (btn.contains(related) || (pop && pop.contains(related)))) return;
    if (active && active.button === btn) closeTip(false);
  }

  function onClick(event) {
    var btn = closestHelpTip(event.target);
    if (!btn) return;
    if (typeof event.preventDefault === 'function') event.preventDefault();
    clearTimeout(openTimer);
    openTimer = 0;
    clearTimeout(closeTimer);
    closeTimer = 0;
    if (active && active.button === btn) {
      if (!active.pinned) {
        active.pinned = true;
        return;
      }
      closeTip(false);
      return;
    }
    openTip(btn, 'click');
  }

  function onPointerDown(event) {
    if (!active) return;
    var target = event.target;
    if (closestHelpTip(target)) return;
    if (pop && pop.contains(target)) return;
    closeTip(false);
  }

  function onKeyDown(event) {
    if (!active) return;
    var key = event.key;
    if (key === 'Escape' || key === 'Esc' || event.keyCode === 27) {
      if (typeof event.preventDefault === 'function') event.preventDefault();
      if (typeof event.stopPropagation === 'function') event.stopPropagation();
      closeTip(true);
    }
  }

  function onWindowBlur() {
    clearTimeout(openTimer);
    openTimer = 0;
  }

  function bind() {
    if (bound) return;
    bound = true;
    document.addEventListener('mouseover', onMouseOver, false);
    document.addEventListener('mouseout', onMouseOut, false);
    document.addEventListener('focusin', onFocusIn, true);
    document.addEventListener('focusout', onFocusOut, true);
    document.addEventListener('click', onClick, false);
    document.addEventListener('pointerdown', onPointerDown, true);
    document.addEventListener('keydown', onKeyDown, false);
    window.addEventListener('blur', onWindowBlur, false);
  }

  /* ------------------------------------------------------------
   * Построение элементов
   * ------------------------------------------------------------ */

  function tipButton(text, ariaLabel) {
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'help-tip';
    var tip = text === null || text === undefined ? '' : String(text);
    var label = ariaLabel === null || ariaLabel === undefined || ariaLabel === ''
      ? ('Подсказка: ' + tip)
      : String(ariaLabel);
    btn.setAttribute('aria-label', label);
    btn.textContent = '?';
    if (tip) tipTexts.set(btn, tip);
    return btn;
  }

  function normalizeSteps(steps) {
    var list;
    if (steps === null || steps === undefined) return [];
    if (typeof steps === 'string') {
      list = steps.split('\n');
    } else if (Array.isArray(steps)) {
      list = steps;
    } else {
      list = [steps];
    }
    var out = [];
    for (var i = 0; i < list.length; i += 1) {
      var item = list[i];
      var value;
      if (item === null || item === undefined) continue;
      if (typeof item === 'string') value = item;
      else if (typeof item === 'object' && item.text !== null && item.text !== undefined) value = String(item.text);
      else value = String(item);
      value = value.replace(/^\s+|\s+$/g, '');
      if (value) out.push(value);
    }
    return out;
  }

  function guideBlock(steps, title) {
    var details = document.createElement('details');
    details.className = 'section-guide';
    var summary = document.createElement('summary');
    summary.textContent = title === null || title === undefined || title === ''
      ? GUIDE_SUMMARY
      : String(title);
    details.appendChild(summary);
    var items = normalizeSteps(steps);
    var ol = document.createElement('ol');
    for (var i = 0; i < items.length; i += 1) {
      var li = document.createElement('li');
      li.textContent = items[i];
      ol.appendChild(li);
    }
    details.appendChild(ol);
    return details;
  }

  function findHeading(sectionEl, item) {
    if (item && item.heading) {
      if (typeof item.heading === 'string') {
        var found = sectionEl.querySelector(item.heading);
        if (found) return found;
      } else if (item.heading.nodeType === 1) {
        return item.heading;
      }
    }
    return sectionEl.querySelector('h2, h3, .section-title, [data-help-title]');
  }

  function removePreviousMount(sectionEl, heading) {
    var oldButtons = heading.querySelectorAll('.help-tip[data-gepa-help-btn="1"]');
    for (var i = 0; i < oldButtons.length; i += 1) {
      var btn = oldButtons[i];
      if (active && active.button === btn) closeTip(false);
      if (btn.parentNode) btn.parentNode.removeChild(btn);
    }
    var guides = sectionEl.querySelectorAll('.section-guide[data-gepa-guide="1"]');
    for (var j = 0; j < guides.length; j += 1) {
      if (guides[j].parentNode) guides[j].parentNode.removeChild(guides[j]);
    }
  }

  function attachSection(sectionEl, helpItem) {
    if (!sectionEl || sectionEl.nodeType !== 1 || !helpItem) return null;
    var heading = findHeading(sectionEl, helpItem);
    if (!heading) return null;
    var mountId = helpItem.id !== null && helpItem.id !== undefined && helpItem.id !== ''
      ? String(helpItem.id)
      : '1';
    removePreviousMount(sectionEl, heading);
    sectionEl.setAttribute('data-help-mounted', mountId);
    var button = null;
    var tip = helpItem.tip === null || helpItem.tip === undefined ? '' : String(helpItem.tip);
    if (tip) {
      button = tipButton(tip, helpItem.ariaLabel);
      button.setAttribute('data-gepa-help-btn', '1');
      heading.appendChild(button);
    }
    var steps = normalizeSteps(helpItem.steps);
    if (steps.length) {
      var guide = guideBlock(steps, helpItem.guideTitle);
      guide.setAttribute('data-gepa-guide', '1');
      if (heading.nextSibling) heading.parentNode.insertBefore(guide, heading.nextSibling);
      else heading.parentNode.appendChild(guide);
    }
    return button;
  }

  function queryTarget(key) {
    if (!key) return null;
    var el = null;
    try {
      el = document.querySelector(key);
    } catch (err) {
      el = null;
    }
    if (el) return el;
    if (typeof key === 'string') {
      if (key.charAt(0) === '#') return document.getElementById(key.slice(1));
      if (key.charAt(0) !== '.') return document.getElementById(key);
    }
    return null;
  }

  function mountAll(map) {
    var out = [];
    if (!map) return out;
    if (Array.isArray(map)) {
      for (var i = 0; i < map.length; i += 1) {
        var entry = map[i];
        if (!entry) continue;
        var target = null;
        if (entry.element && entry.element.nodeType === 1) target = entry.element;
        else if (entry.selector) target = queryTarget(entry.selector);
        else if (entry.id) target = document.getElementById(entry.id) || queryTarget('#' + entry.id);
        if (!target) continue;
        var item = entry.help ? shallowCopy(entry.help) : shallowCopy(entry);
        if (!item.id && entry.id) item.id = String(entry.id);
        if (item.id) registry[String(item.id)] = item;
        var btn = attachSection(target, item);
        if (btn) out.push(btn);
      }
      return out;
    }
    var keys = Object.keys(map);
    for (var k = 0; k < keys.length; k += 1) {
      var key = keys[k];
      var raw = map[key];
      if (!raw) continue;
      var targetEl = queryTarget(key);
      if (!targetEl) continue;
      var help = shallowCopy(raw);
      if (help.id === null || help.id === undefined || help.id === '') help.id = key;
      registry[String(help.id)] = help;
      var mounted = attachSection(targetEl, help);
      if (mounted) out.push(mounted);
    }
    return out;
  }

  function register(id, helpItem) {
    if (!id || !helpItem) return null;
    var copy = shallowCopy(helpItem);
    copy.id = String(id);
    registry[String(id)] = copy;
    return copy;
  }

  function refresh(root) {
    var scope = root && root.nodeType === 1 ? root : document;
    var nodes = [];
    if (scope.nodeType === 1 && scope.hasAttribute && scope.hasAttribute('data-help-id')) {
      nodes.push(scope);
    }
    var found = scope.querySelectorAll ? scope.querySelectorAll('[data-help-id]') : [];
    for (var i = 0; i < found.length; i += 1) nodes.push(found[i]);
    var out = [];
    for (var j = 0; j < nodes.length; j += 1) {
      var el = nodes[j];
      var id = el.getAttribute('data-help-id');
      if (!id) continue;
      /* Не трогаем собственные кнопки/инструкции, если на них случайно попал атрибут. */
      if (el.classList && (el.classList.contains('help-tip') || el.classList.contains('section-guide'))) continue;
      var item = registry[id];
      if (!item) continue;
      var btn = attachSection(el, item);
      if (btn) out.push(btn);
    }
    return out;
  }

  function tipText(buttonOrText) {
    if (!buttonOrText) return '';
    if (typeof buttonOrText === 'string') return buttonOrText;
    if (buttonOrText.nodeType === 1) return tipTextOf(buttonOrText);
    return '';
  }

  function currentButton() {
    return active ? active.button : null;
  }

  var GepaHelp = {
    version: '1.0.0',
    POPOVER_ID: POPOVER_ID,
    tipButton: tipButton,
    guideBlock: guideBlock,
    attachSection: attachSection,
    mountAll: mountAll,
    register: register,
    refresh: refresh,
    tipText: tipText,
    currentButton: currentButton,
    close: function () { closeTip(false); },
    hasFloatingUI: function () { return !!getFloatingUI(); }
  };

  window.GepaHelp = GepaHelp;

  bind();
  getFloatingUI();
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () {
      ensurePopover();
    }, false);
  } else {
    ensurePopover();
  }
})();
