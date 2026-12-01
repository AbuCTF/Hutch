"""Challenge extraction and token injection for an external solver bridge.

Hutch never calls a solver itself: a gated adapter does that, where the scope gate, rate budget and
ledger live. These helpers only read the parameters a solver needs off the live page, and inject the
``{token, user_agent}`` answer it hands back. Kinds: ``turnstile``, ``recaptcha_v2``, ``recaptcha_v3``
(enterprise flagged), ``arkose``.

A reCAPTCHA v3 action is passed to ``grecaptcha.execute()`` in page JavaScript, not rendered in the DOM,
so a session that needs it opts into a quiet hook (``Session.arm_solver``): a Proxy over ``execute``
that leaves ``toString``/``name``/``length`` untouched and records only ``(sitekey, action)`` into a
store held under a random, non-enumerable key -- no identifiable global, no marker on any page object.
The same store carries a stashed token so a later ``execute()`` resolves to the solved value.
"""

import json

KINDS = ("turnstile", "recaptcha_v2", "recaptcha_v3", "arkose")


# (keyName) -> descriptor | null. keyName is the random store key, or null when the session is not armed.
READ_JS = r"""(KEY) => {
  const pick = (el, a) => (el && el.getAttribute(a)) || null;
  const store = (KEY && window[KEY]) || {};
  const url = location.href;
  const ts = document.querySelector('.cf-turnstile[data-sitekey], div[data-sitekey][data-action]');
  const cfo = window._cf_chl_opt || null;
  const tsKey = pick(ts, 'data-sitekey') || store.ts_sitekey || null;
  if (tsKey || cfo) {
    return {kind: 'turnstile', url,
      sitekey: tsKey,
      action: pick(ts, 'data-action') || store.ts_action || null,
      data: pick(ts, 'data-cdata') || store.ts_cdata || null,
      pagedata: (cfo && cfo.chlPageData) || store.ts_pagedata || null};
  }
  const ark = document.querySelector(
    'script[src*="arkoselabs.com"], script[src*="funcaptcha.com"], [data-pkey]');
  if (ark) {
    const src = (ark.getAttribute && ark.getAttribute('src')) || '';
    const m = src.match(/https?:\/\/([^\/]+)\/v2\/([^\/?]+)/);
    return {kind: 'arkose', url,
      sitekey: pick(ark, 'data-pkey') || (m && m[2]) || store.ark_pkey || null,
      subdomain: (m && m[1]) || store.ark_subdomain || null,
      data: store.ark_data || null};
  }
  const api = document.querySelector(
    'script[src*="recaptcha/api.js"], script[src*="recaptcha/enterprise.js"]');
  const apiSrc = (api && api.getAttribute('src')) || '';
  const enterprise = /enterprise\.js/.test(apiSrc) || !!(window.grecaptcha && window.grecaptcha.enterprise);
  const v2 = document.querySelector('.g-recaptcha[data-sitekey]');
  if (v2) return {kind: 'recaptcha_v2', url, sitekey: pick(v2, 'data-sitekey'), enterprise};
  const rm = apiSrc.match(/[?&]render=([^&]+)/);
  const renderKey = rm && rm[1] !== 'explicit' ? decodeURIComponent(rm[1]) : null;
  const v3Key = renderKey || store.gre_sitekey || null;
  if (v3Key) return {kind: 'recaptcha_v3', url, sitekey: v3Key, action: store.gre_action || null, enterprise};
  return null;
}"""


# ({kind, token, key}) -> {applied, field, callback_fired}
APPLY_JS = r"""(a) => {
  const store = (a.key && window[a.key]) || null;
  const setAll = (name, val) => {
    let n = 0;
    document.querySelectorAll('[name="' + name + '"], #' + CSS.escape(name)).forEach(el => {
      el.value = val;
      el.dispatchEvent(new Event('input', {bubbles: true}));
      el.dispatchEvent(new Event('change', {bubbles: true}));
      n++;
    });
    return n;
  };
  const call = (name, arg) => {
    try { if (name && typeof window[name] === 'function') { window[name](arg); return true; } } catch (e) {}
    return false;
  };
  if (a.kind === 'turnstile') {
    const c = setAll('cf-turnstile-response', a.token) + setAll('g-recaptcha-response', a.token);
    const el = document.querySelector('.cf-turnstile[data-callback]');
    let fired = el ? call(el.getAttribute('data-callback'), a.token) : false;
    if (!fired && store && typeof store.ts_callback === 'function') {
      try { store.ts_callback(a.token); fired = true; } catch (e) {}
    }
    return {applied: c > 0, field: 'cf-turnstile-response', callback_fired: fired};
  }
  if (a.kind === 'arkose') {
    const c = setAll('fc-token', a.token) + setAll('verification-token', a.token);
    const el = document.querySelector('[data-callback]');
    const fired = el ? call(el.getAttribute('data-callback'), {token: a.token}) : false;
    return {applied: c > 0, field: 'fc-token', callback_fired: fired};
  }
  const c = setAll('g-recaptcha-response', a.token);
  if (store) { try { store.gre_token = a.token; } catch (e) {} }
  const el = document.querySelector('.g-recaptcha[data-callback]');
  const fired = el ? call(el.getAttribute('data-callback'), a.token) : false;
  return {applied: c > 0 || a.kind === 'recaptcha_v3', field: 'g-recaptcha-response', callback_fired: fired};
}"""


def hook_js(key):
    """The init script a session arms to capture a v3 action and a Turnstile render's parameters.

    The store lives under ``key`` (random per session) as a non-enumerable property; wrapping state is
    kept in closures, never as a marker on a page object. Each wrapper is an ordinary function (not a
    Proxy, whose toString renders as native code): ``Function.prototype.toString`` is patched once,
    backed by a WeakMap that returns each wrapper's original source and reports the patch itself as
    native, and ``name``/``length`` are copied over, so a wrapped ``execute`` is indistinguishable
    from the original by toString, name or length.
    """
    return (r"""(() => {
  var KEY = %s;
  var store = {};
  try {
    Object.defineProperty(window, KEY, {value: store, enumerable: false, configurable: true, writable: true});
  } catch (e) { return; }
  var origToString = Function.prototype.toString;
  var sources = new WeakMap();
  function patchedToString() {
    return sources.has(this) ? sources.get(this) : origToString.call(this);
  }
  sources.set(patchedToString, origToString.call(origToString));
  try {
    Object.defineProperty(patchedToString, 'name', {value: 'toString', configurable: true});
    Function.prototype.toString = patchedToString;
  } catch (e) {}
  var disguise = function (wrapper, original) {
    try {
      sources.set(wrapper, origToString.call(original));
      Object.defineProperty(wrapper, 'name', {value: original.name, configurable: true});
      Object.defineProperty(wrapper, 'length', {value: original.length, configurable: true});
    } catch (e) {}
    return wrapper;
  };
  var wrapExec = function (fn) {
    var w = function (sitekey, opts) {
      try {
        if (typeof sitekey === 'string') store.gre_sitekey = sitekey;
        if (opts && opts.action) store.gre_action = opts.action;
      } catch (e) {}
      if (store.gre_token) return Promise.resolve(store.gre_token);
      return fn.apply(this, arguments);
    };
    return disguise(w, fn);
  };
  var seen = new WeakSet();
  var wrapObj = function (obj) {
    if (!obj || seen.has(obj)) return obj;
    try {
      if (typeof obj.execute === 'function') { obj.execute = wrapExec(obj.execute); seen.add(obj); }
      if (obj.enterprise) wrapObj(obj.enterprise);
    } catch (e) {}
    return obj;
  };
  var g = window.grecaptcha;
  try {
    Object.defineProperty(window, 'grecaptcha', {
      configurable: true,
      get: function () { return g; },
      set: function (v) { g = wrapObj(v); }
    });
  } catch (e) {}
  if (g) wrapObj(g);
  var tsSeen = false;
  var wrapTs = function () {
    try {
      var ts = window.turnstile;
      if (ts && typeof ts.render === 'function' && !tsSeen) {
        var real = ts.render;
        var w = function (el, opts) {
          try {
            var o = opts || {};
            store.ts_sitekey = o.sitekey; store.ts_action = o.action;
            store.ts_cdata = o.cData; store.ts_pagedata = o.chlPageData; store.ts_callback = o.callback;
          } catch (e) {}
          return real.apply(this, arguments);
        };
        ts.render = disguise(w, real);
        tsSeen = true;
      }
    } catch (e) {}
  };
  wrapTs();
  var tries = 0;
  var iv = setInterval(function () { wrapTs(); if (++tries > 100 || tsSeen) clearInterval(iv); }, 100);
})()""" % json.dumps(key))
