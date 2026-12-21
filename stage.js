// stage.js: the shared, dependency-free controller for interactive paper pages.
// Without JavaScript every panel, tab panel and drawer stays readable; this file only
// narrows the view to one selection at a time. See docs/paper-style.md.
(function () {
  'use strict';
  var reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  function all(root, sel) { return Array.prototype.slice.call(root.querySelectorAll(sel)); }
  function activate(el, fn) {
    el.addEventListener('click', fn);
    if (el.tagName !== 'BUTTON' && el.tagName !== 'A') {
      el.addEventListener('keydown', function (e) {
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); fn(e); }
      });
    }
  }

  // 1. Stages: selectable blocks (.hit[data-k]) that reveal one inspector panel (.pn[data-for]).
  all(document, '.stage').forEach(function (stage) {
    var pns = all(stage, '.pn[data-for]');
    if (!pns.length) return;
    var hits = all(stage, '.hit[data-k]');
    var order = (stage.getAttribute('data-order') || '').split(/\s+/).filter(Boolean);
    if (!order.length) order = pns.map(function (p) { return p.getAttribute('data-for'); });
    var names = {};
    pns.forEach(function (p) {
      var h = p.querySelector('h3, h4');
      names[p.getAttribute('data-for')] = p.getAttribute('data-name') || (h ? h.textContent : '');
    });
    var def = stage.querySelector('.pn[data-default]');
    var cur = def ? def.getAttribute('data-for') : order[0];
    var tour = stage.querySelector('.tour'), hint = stage.querySelector('.hint');
    var prev = tour && tour.querySelector('.tprev'), next = tour && tour.querySelector('.tnext');
    var step = tour && tour.querySelector('.tstep');
    var ids = [];
    pns.forEach(function (p, i) {
      if (!p.id) p.id = (stage.id || 'stage') + '-pn-' + i;
      ids.push(p.id);
    });
    hits.forEach(function (h) {
      var p = stage.querySelector('.pn[data-for="' + h.getAttribute('data-k') + '"]');
      if (p) h.setAttribute('aria-controls', p.id);
      if (h.tagName !== 'BUTTON') { h.setAttribute('role', 'button'); h.setAttribute('tabindex', '0'); }
    });
    if (tour) tour.hidden = false;
    if (hint) hint.hidden = false;
    stage.classList.add('js');
    function show(k, scroll) {
      if (!names.hasOwnProperty(k)) return;
      cur = k;
      hits.forEach(function (h) {
        var on = h.getAttribute('data-k') === k;
        h.classList.toggle('on', on);
        h.setAttribute('aria-pressed', on ? 'true' : 'false');
      });
      pns.forEach(function (p) { p.hidden = p.getAttribute('data-for') !== k; });
      all(stage, '[data-also]').forEach(function (el) {
        el.classList.toggle('lit', (' ' + el.getAttribute('data-also') + ' ').indexOf(' ' + k + ' ') >= 0);
      });
      if (tour) {
        var i = order.indexOf(k);
        step.textContent = (i + 1) + ' of ' + order.length + ': ' + names[k];
        prev.disabled = i <= 0;
        next.disabled = i >= order.length - 1;
        next.textContent = i < order.length - 1 ? 'Next' : 'End';
      }
      if (scroll) {
        var p = stage.querySelector('.pn:not([hidden])');
        var r = p.getBoundingClientRect();
        if (r.top > window.innerHeight * 0.8 || r.bottom < 0) {
          p.scrollIntoView({ block: 'nearest', behavior: reduce ? 'auto' : 'smooth' });
        }
      }
    }
    hits.forEach(function (h) { activate(h, function () { show(h.getAttribute('data-k'), true); }); });
    if (prev) prev.addEventListener('click', function () { var i = order.indexOf(cur); if (i > 0) show(order[i - 1], false); });
    if (next) next.addEventListener('click', function () { var i = order.indexOf(cur); if (i < order.length - 1) show(order[i + 1], false); });
    show(cur, false);
  });

  // 2. Tabs: [role=tablist] buttons switch [role=tabpanel] views. No JS: the tablist stays
  // hidden and every panel shows in sequence, each with its own heading.
  all(document, '.tabs[role="tablist"]').forEach(function (list) {
    var tabs = all(list, '[role="tab"]');
    var panels = tabs.map(function (t) { return document.getElementById(t.getAttribute('aria-controls')); });
    var start = 0;
    panels.forEach(function (p, i) { if (p && p.hasAttribute('data-default')) start = i; });
    list.hidden = false;
    panels.forEach(function (p) { if (p) p.classList.add('tabbed'); });
    function select(i, focus) {
      tabs.forEach(function (t, j) {
        var on = i === j;
        t.setAttribute('aria-selected', on ? 'true' : 'false');
        t.setAttribute('tabindex', on ? '0' : '-1');
        if (panels[j]) panels[j].hidden = !on;
      });
      var scope = list.closest('[data-tabscope]');
      if (scope) scope.setAttribute('data-view', tabs[i].getAttribute('data-view') || String(i));
      if (focus) tabs[i].focus();
    }
    tabs.forEach(function (t, i) {
      t.addEventListener('click', function () { select(i, false); });
      t.addEventListener('keydown', function (e) {
        var n = tabs.length, j = -1;
        if (e.key === 'ArrowRight' || e.key === 'ArrowDown') j = (i + 1) % n;
        else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') j = (i - 1 + n) % n;
        else if (e.key === 'Home') j = 0;
        else if (e.key === 'End') j = n - 1;
        if (j >= 0) { e.preventDefault(); select(j, true); }
      });
    });
    function fromHash() {
      var t = null;
      try { t = location.hash.length > 1 && document.getElementById(decodeURIComponent(location.hash.slice(1))); } catch (e) { t = null; }
      var p = t && t.closest('[role="tabpanel"]');
      while (p && panels.indexOf(p) < 0) p = p.parentElement && p.parentElement.closest('[role="tabpanel"]');
      var i = p ? panels.indexOf(p) : -1;
      if (i >= 0) { select(i, false); setTimeout(function () { list.scrollIntoView({ block: 'start', behavior: reduce ? 'auto' : 'smooth' }); }, 0); }
    }
    select(start, false);
    fromHash();
    window.addEventListener('hashchange', fromHash);
    document.addEventListener('click', function (e) {
      var a = e.target.closest && e.target.closest('a[href^="#"]');
      if (a && a.getAttribute('href') === location.hash) fromHash();
    });
  });

  // 3. Drawers: native <details class="drawer">. A hash that points into a drawer opens it;
  // the bar opens or closes all of them; printing opens all and restores them afterwards.
  var drawers = all(document, 'details.drawer');
  function openFor(hash) {
    if (!hash || hash.length < 2) return;
    var target;
    try { target = document.getElementById(decodeURIComponent(hash.slice(1))); } catch (e) { return; }
    if (!target) return;
    var d = target.closest('details');
    var opened = false;
    while (d) { if (!d.open) { d.open = true; opened = true; } d = d.parentElement && d.parentElement.closest('details'); }
    if (opened || target.tagName === 'DETAILS') {
      setTimeout(function () { target.scrollIntoView({ block: 'start', behavior: reduce ? 'auto' : 'smooth' }); }, 0);
    }
  }
  if (drawers.length) {
    all(document, '.drawerbar').forEach(function (bar) {
      bar.hidden = false;
      var scope = document.getElementById(bar.getAttribute('data-scope')) || document;
      var mine = all(scope, 'details.drawer');
      var status = bar.querySelector('[aria-live]');
      all(bar, 'button[data-drawers]').forEach(function (b) {
        b.addEventListener('click', function () {
          var open = b.getAttribute('data-drawers') === 'open';
          mine.forEach(function (d) { d.open = open; });
          if (status) status.textContent = (open ? 'Opened ' : 'Closed ') + mine.length + ' drawers.';
        });
      });
    });
    openFor(location.hash);
    window.addEventListener('hashchange', function () { openFor(location.hash); });
    document.addEventListener('click', function (e) {
      var a = e.target.closest && e.target.closest('a[href^="#"]');
      if (a && a.getAttribute('href') === location.hash) openFor(location.hash);
    });
  }
  var closed = [];
  window.addEventListener('beforeprint', function () {
    closed = all(document, 'details:not([open])');
    closed.forEach(function (d) { d.open = true; });
    all(document, '.pn[hidden], [role="tabpanel"][hidden]').forEach(function (p) { p.setAttribute('data-print', ''); p.hidden = false; });
  });
  window.addEventListener('afterprint', function () {
    closed.forEach(function (d) { d.open = false; });
    closed = [];
    all(document, '[data-print]').forEach(function (p) { p.removeAttribute('data-print'); p.hidden = true; });
  });
})();
