/* Theme controller: light / dark / follow system.
   Loaded in <head> so the first paint already uses the chosen theme.
   Works on the Center console, the Monitor page and the pairing page (no inline script needed). */
(function () {
  'use strict';
  var KEY = 'expman_theme';
  var META = { light: '#f5f7f9', dark: '#0b1116' };
  var root = document.documentElement;

  function read() {
    try { return localStorage.getItem(KEY) || 'system'; } catch (error) { return 'system'; }
  }
  function systemPrefersDark() {
    try { return !!(window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches); } catch (error) { return false; }
  }
  function resolve(choice) {
    return choice === 'dark' || choice === 'light' ? choice : (systemPrefersDark() ? 'dark' : 'light');
  }
  function paint(choice) {
    var resolved = resolve(choice);
    root.setAttribute('data-theme', resolved);
    root.setAttribute('data-theme-choice', choice);
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute('content', META[resolved]);
    var buttons = document.querySelectorAll('[data-theme-toggle]');
    for (var i = 0; i < buttons.length; i++) {
      var button = buttons[i];
      var next = resolved === 'dark' ? 'light' : 'dark';
      button.setAttribute('aria-pressed', String(resolved === 'dark'));
      button.setAttribute('aria-label', next === 'dark' ? '切换到深色外观' : '切换到浅色外观');
      button.setAttribute('title', next === 'dark' ? '切换到深色外观' : '切换到浅色外观');
    }
    var choices = document.querySelectorAll('[data-theme-choice]');
    for (var j = 0; j < choices.length; j++) {
      var option = choices[j];
      option.setAttribute('aria-pressed', String(option.getAttribute('data-theme-choice') === choice));
    }
    try { window.dispatchEvent(new CustomEvent('exlab-theme', { detail: { theme: resolved, choice: choice } })); } catch (error) { /* ignore */ }
    return resolved;
  }
  function write(choice) {
    try { localStorage.setItem(KEY, choice); } catch (error) { /* private mode: keep in memory only */ }
  }

  /* A #theme=dark|light|system fragment wins for this page load (handy for links and screenshots). */
  var fromHash = null;
  try {
    var hash = (location.hash || '').replace(/^#/, '');
    var match = /(?:^|&)theme=(light|dark|system)(?:&|$)/.exec(hash);
    if (match) fromHash = match[1];
  } catch (error) { /* ignore */ }

  var current = fromHash || read();
  paint(current);

  function set(choice) {
    if (choice !== 'light' && choice !== 'dark' && choice !== 'system') choice = 'system';
    current = choice;
    write(choice);
    return paint(choice);
  }
  function toggle() {
    return set(resolve(current) === 'dark' ? 'light' : 'dark');
  }

  function bind() {
    var buttons = document.querySelectorAll('[data-theme-toggle]');
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].addEventListener('click', function () { toggle(); });
    }
    var choices = document.querySelectorAll('[data-theme-choice]');
    for (var j = 0; j < choices.length; j++) {
      choices[j].addEventListener('click', function (event) {
        set(event.currentTarget.getAttribute('data-theme-choice'));
      });
    }
    paint(current);
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', bind);
  else bind();

  try {
    if (window.matchMedia) {
      var query = window.matchMedia('(prefers-color-scheme: dark)');
      var onChange = function () { if (current === 'system') paint(current); };
      if (query.addEventListener) query.addEventListener('change', onChange);
      else if (query.addListener) query.addListener(onChange);
    }
  } catch (error) { /* ignore */ }

  window.ExLabTheme = {
    get: function () { return current; },
    resolved: function () { return resolve(current); },
    set: set,
    toggle: toggle,
    paint: function () { return paint(current); }
  };
})();
