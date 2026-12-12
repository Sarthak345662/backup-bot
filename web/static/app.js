/* Backup website - plain JavaScript, no external libraries. All text from the server is inserted as text (never HTML). */
(() => {
  'use strict';
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const NS = 'http://www.w3.org/2000/svg';

  /* ---------------------------------------------------------------- tiny DOM helpers */
  const h = (tag, attrs, ...kids) => {
    const el = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v == null || v === false) continue;
        if (k === 'class') el.className = v;
        else if (k === 'style' && typeof v === 'object') Object.assign(el.style, v);
        else if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2), v);
        else if (v === true) el.setAttribute(k, '');
        else el.setAttribute(k, v);
      }
    }
    for (const kid of kids.flat(Infinity)) {
      if (kid == null || kid === false) continue;
      el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
    }
    return el;
  };
  const ico = (name, cls = '') => {
    const s = document.createElementNS(NS, 'svg');
    s.setAttribute('class', 'ico ' + cls);
    s.setAttribute('aria-hidden', 'true');
    const u = document.createElementNS(NS, 'use');
    u.setAttribute('href', '#i-' + name);
    s.append(u);
    return s;
  };
  const fromHTML = (html) => { const t = document.createElement('template'); t.innerHTML = html.trim(); return t.content.firstElementChild; };

  const bytes = (n) => {
    n = Number(n) || 0;
    if (n <= 0) return '0 B';
    const u = ['B', 'KB', 'MB', 'GB', 'TB']; let i = 0;
    while (n >= 1024 && i < 4) { n /= 1024; i++; }
    return (i ? n.toFixed(n >= 100 ? 0 : 1) : n.toFixed(0)) + ' ' + u[i];
  };
  const dur = (s) => {
    s = Math.max(0, Math.round(s || 0));
    const hh = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60;
    return hh ? `${hh}h ${m}m` : m ? `${m}m ${String(x).padStart(2, '0')}s` : `${x}s`;
  };
  const ago = (ts) => {
    const d = Date.now() / 1000 - ts;
    if (d < 45) return 'just now';
    if (d < 3600) return Math.round(d / 60) + ' min ago';
    if (d < 86400) return Math.round(d / 3600) + ' h ago';
    if (d < 86400 * 30) return Math.round(d / 86400) + ' d ago';
    return new Date(ts * 1000).toLocaleDateString();
  };
  const when = (ts) => new Date(ts * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' });

  async function copyText(text) {
    try {
      if (navigator.clipboard && window.isSecureContext) { await navigator.clipboard.writeText(text); return true; }
    } catch { /* fall through */ }
    const ta = h('textarea', { style: { position: 'fixed', top: '0', left: '0', opacity: '0' }, readonly: true });
    ta.value = text; document.body.append(ta); ta.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch { ok = false; }
    ta.remove();
    return ok;
  }

  /* ---------------------------------------------------------------- toast + modal */
  function toast(msg, kind = 'ok') {
    const t = h('div', { class: 'toast ' + kind, role: 'status' }, ico(kind === 'ok' ? 'check' : 'alert'), h('span', null, msg));
    $('#toasts').append(t);
    setTimeout(() => { t.classList.add('out'); setTimeout(() => t.remove(), 320); }, 3600);
  }
  function confirmBox({ title, text, ok = 'Confirm', danger = false }) {
    return new Promise((resolve) => {
      const done = (v) => { back.remove(); document.removeEventListener('keydown', key); resolve(v); };
      const key = (e) => { if (e.key === 'Escape') done(false); };
      const okBtn = h('button', { class: 'btn ' + (danger ? 'danger solid' : 'primary'), onclick: () => done(true) }, ok);
      const back = h('div', { class: 'modal-back', onclick: (e) => { if (e.target === back) done(false); } },
        h('div', { class: 'panel modal', role: 'dialog', 'aria-modal': 'true' },
          h('h3', null, title), h('p', null, text),
          h('div', { class: 'acts' }, h('button', { class: 'btn', onclick: () => done(false) }, 'Cancel'), okBtn)));
      document.addEventListener('keydown', key);
      $('#modal-root').append(back);
      okBtn.focus();
    });
  }

  /* ---------------------------------------------------------------- state + api */
  const S = {
    pub: null, user: null, theme: null, draft: null, route: 'dashboard',
    ov: null, servers: null, backups: null, snap: null, result: null, lastSteps: [],
    opts: { servers: true, panel: true, only: '', mode: null, level: null },
    open: new Set(), bkq: '', bkf: 'all', timer: 0, ovTimer: 0, dash: null, syncs: [],
  };

  async function api(path, { method = 'GET', body, form } = {}) {
    const opt = { method, credentials: 'same-origin', headers: { 'X-Requested-With': 'bb' } };
    if (body !== undefined) { opt.headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(body); }
    if (form) opt.body = form;
    let r;
    try { r = await fetch(path, opt); } catch { throw new Error('Cannot reach the server.'); }
    let data = null;
    try { data = await r.json(); } catch { /* not json */ }
    if (r.status === 401 && path !== '/api/login') { loggedOut(); throw new Error('Please log in again.'); }
    if (!r.ok) throw new Error((data && data.error) || `Error ${r.status}`);
    return data;
  }

  /* ---------------------------------------------------------------- theme */
  const PRESETS = {
    nebula:  { name: 'Nebula',  accent: '#8b5cf6', accent2: '#22d3ee', accent3: '#f472b6', baseDark: '#0a0918', baseLight: '#eef0fb' },
    ocean:   { name: 'Ocean',   accent: '#0ea5e9', accent2: '#2dd4bf', accent3: '#6366f1', baseDark: '#04121f', baseLight: '#e8f4fb' },
    sunset:  { name: 'Sunset',  accent: '#fb923c', accent2: '#f43f5e', accent3: '#fbbf24', baseDark: '#170b0f', baseLight: '#fff1e8' },
    emerald: { name: 'Emerald', accent: '#10b981', accent2: '#a3e635', accent3: '#22d3ee', baseDark: '#05150f', baseLight: '#e9f8f0' },
    rose:    { name: 'Rose',    accent: '#ec4899', accent2: '#a78bfa', accent3: '#fb7185', baseDark: '#180913', baseLight: '#fdeef6' },
    gold:    { name: 'Gold',    accent: '#f5b942', accent2: '#f97316', accent3: '#fde68a', baseDark: '#120e05', baseLight: '#fbf3e0' },
    cyber:   { name: 'Cyber',   accent: '#00e5ff', accent2: '#ff2bd6', accent3: '#faff00', baseDark: '#07060f', baseLight: '#eaf0ff' },
    slate:   { name: 'Slate',   accent: '#94a3b8', accent2: '#60a5fa', accent3: '#e2e8f0', baseDark: '#0b0f14', baseLight: '#eef1f5' },
  };
  const FONTS = {
    sans: '"Segoe UI Variable Text", "Segoe UI", Inter, system-ui, -apple-system, Roboto, "Helvetica Neue", sans-serif',
    rounded: 'ui-rounded, "SF Pro Rounded", "Nunito", "Varela Round", "Trebuchet MS", system-ui, sans-serif',
    mono: 'ui-monospace, "SF Mono", "JetBrains Mono", Consolas, "Liberation Mono", monospace',
    serif: '"Iowan Old Style", "Palatino Linotype", Georgia, "Times New Roman", serif',
  };
  const ANIMS = [
    ['aurora', 'Aurora'], ['particles', 'Particles'], ['stars', 'Starfield'],
    ['waves', 'Waves'], ['gradient', 'Gradient'], ['none', 'Off'],
  ];
  const hex = (x) => { const n = parseInt(x.slice(1), 16); return [(n >> 16) & 255, (n >> 8) & 255, n & 255]; };
  const mix = (a, b, t) => a.map((v, i) => Math.round(v + (b[i] - v) * t));
  const lum = ([r, g, b]) => {
    const f = (c) => { c /= 255; return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4); };
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
  };
  const SAFE_BG = /^(\/bg\/bg-[0-9a-f]{12}\.(png|jpg|gif|webp)|https?:\/\/[^\s"'()<>\\]+)$/;

  function applyTheme(t) {
    const R = document.documentElement, dark = t.mode === 'dark';
    const set = (k, v) => R.style.setProperty(k, v);
    R.dataset.mode = t.mode;
    const base = hex(dark ? t.baseDark : t.baseLight);
    const surf = dark ? mix(base, [255, 255, 255], 0.075) : [255, 255, 255];
    set('--accent', t.accent); set('--accent2', t.accent2); set('--accent3', t.accent3);
    set('--accent-rgb', hex(t.accent).join(' ')); set('--accent2-rgb', hex(t.accent2).join(' ')); set('--accent3-rgb', hex(t.accent3).join(' '));
    set('--on-accent', lum(mix(hex(t.accent), hex(t.accent2), 0.5)) > 0.4 ? '#0b0b1d' : '#ffffff');
    set('--base', dark ? t.baseDark : t.baseLight);
    set('--base-rgb', base.join(' '));
    set('--surface-rgb', surf.join(' '));
    set('--glass', String(t.glass / 100));
    set('--radius', t.radius + 'px');
    set('--radius-sm', Math.max(4, Math.round(t.radius * 0.55)) + 'px');
    set('--font', FONTS[t.font] || FONTS.sans);
    const bi = $('#bg-image'), has = SAFE_BG.test(t.bgImage || '');
    if (has) {
      bi.style.backgroundImage = `url("${t.bgImage}")`;
      bi.style.backgroundSize = t.bgFit === 'tile' ? 'auto' : t.bgFit;
      bi.style.backgroundRepeat = t.bgFit === 'tile' ? 'repeat' : 'no-repeat';
      bi.style.filter = t.bgBlur ? `blur(${t.bgBlur}px)` : 'none';
      bi.style.transform = t.bgBlur ? 'scale(1.08)' : 'none';
    } else {
      bi.style.backgroundImage = 'none';
    }
    const dim = $('#bg-dim');
    dim.style.background = `rgb(${base.join(' ')} / ${t.bgDim / 100})`;
    dim.style.opacity = has ? '1' : '0';
    const mt = $('meta[name="theme-color"]'); if (mt) mt.setAttribute('content', dark ? t.baseDark : t.baseLight);
    $$('.js-tag').forEach((e) => { e.textContent = t.tagline || ''; });
    if (window.FX) window.FX.set(t);
  }

  function botName() { return (S.pub && S.pub.bot && S.pub.bot.name) || 'Backup Bot'; }
  function setBrand() {
    const b = (S.pub && S.pub.bot) || {};
    document.title = `${botName()} \u2022 Backup`;
    const fav = $('#favicon');
    if (b.avatar && /^https:\/\//.test(b.avatar)) fav.setAttribute('href', b.avatar);
  }
  function avatar(small = false) {
    const b = (S.pub && S.pub.bot) || {};
    const ph = () => h('div', { class: 'ph' }, (botName()[0] || 'B').toUpperCase());
    const box = h('div', { class: 'avatar' + (small ? ' sm' : '') });
    if (b.avatar && /^https:\/\//.test(b.avatar)) {
      const img = h('img', { src: b.avatar, alt: '', referrerpolicy: 'no-referrer' });
      img.addEventListener('error', () => img.replaceWith(ph()));
      box.append(img);
    } else box.append(ph());
    return box;
  }

  /* ---------------------------------------------------------------- boot + login */
  async function boot() {
    try { S.pub = await api('/api/public'); } catch (e) {
      $('#app').replaceChildren(h('div', { class: 'login' }, h('div', { class: 'panel login-card' },
        h('h1', { class: 'brand-name' }, 'Cannot connect'), h('p', { class: 'brand-tag' }, e.message))));
      return;
    }
    S.theme = S.pub.theme; applyTheme(S.theme); setBrand();
    if (S.pub.user) { S.user = S.pub.user; enterApp(); } else renderLogin();
  }

  function renderLogin() {
    stopPolling();
    const err = h('div', { class: 'err', role: 'alert' });
    const user = h('input', { type: 'text', name: 'username', autocomplete: 'username', required: true, maxlength: '64', autocapitalize: 'none', spellcheck: 'false' });
    const pass = h('input', { type: 'password', name: 'password', autocomplete: 'current-password', required: true, maxlength: '200' });
    const eye = h('button', { type: 'button', 'aria-label': 'Show password', onclick: () => {
      const show = pass.type === 'password'; pass.type = show ? 'text' : 'password';
      eye.replaceChildren(ico(show ? 'eyeoff' : 'eye')); eye.setAttribute('aria-label', show ? 'Hide password' : 'Show password');
    } }, ico('eye'));
    const btn = h('button', { class: 'btn primary block', type: 'submit' }, 'Sign in');
    const form = h('form', { novalidate: true },
      h('div', null, h('label', { class: 'lbl', for: 'lu' }, 'Username'), user),
      h('div', null, h('label', { class: 'lbl', for: 'lp' }, 'Password'), h('div', { class: 'pw' }, pass, eye)),
      err, btn);
    user.id = 'lu'; pass.id = 'lp';
    const card = h('div', { class: 'panel login-card' }, avatar(),
      h('h1', { class: 'brand-name' }, botName()), h('p', { class: 'brand-tag js-tag' }, S.theme.tagline), form);
    if (S.pub.needsSetup) {
      const cmd = 'cd /opt/vps-backup-bot && ./venv/bin/python webpanel.py create-admin';
      card.append(h('div', { class: 'setup-note' },
        h('b', null, 'No admin account yet.'), h('div', { class: 'dim' }, 'Create one in your VPS terminal, then sign in here:'),
        h('code', { class: 'mono' }, cmd),
        h('button', { class: 'btn sm', type: 'button', style: { marginTop: '10px' }, onclick: async () => toast(await copyText(cmd) ? 'Command copied' : 'Copy failed', 'ok') }, ico('copy'), 'Copy command')));
    }
    form.addEventListener('submit', async (e) => {
      e.preventDefault(); err.textContent = '';
      if (!user.value.trim() || !pass.value) { err.textContent = 'Enter your username and password.'; return; }
      btn.disabled = true;
      try {
        const r = await api('/api/login', { method: 'POST', body: { username: user.value, password: pass.value } });
        S.user = r.user; await enterApp();
      } catch (ex) {
        err.textContent = ex.message; btn.disabled = false; pass.value = '';
        card.classList.remove('shake'); void card.offsetWidth; card.classList.add('shake'); pass.focus();
      }
    });
    $('#app').replaceChildren(h('div', { class: 'login' }, card));
    user.focus();
  }

  function loggedOut() {
    if (!S.user) return;
    S.user = null; stopPolling();
    api('/api/public').then((p) => { S.pub = p; renderLogin(); toast('Please sign in again.', 'bad'); }).catch(() => {});
  }

  /* ---------------------------------------------------------------- shell + routing */
  const NAV = [['dashboard', 'dash', 'Dashboard'], ['backups', 'archive', 'Backups'], ['servers', 'server', 'Servers'],
    ['look', 'look', 'Appearance'], ['users', 'users', 'Account']];

  async function enterApp() {
    try { S.theme = await api('/api/theme'); S.draft = { ...S.theme }; applyTheme(S.theme); } catch { /* keep */ }
    setBrand();
    const nav = h('nav', { class: 'nav', 'aria-label': 'Main' }, NAV.map(([id, icon, label]) => h('a', { href: '#' + id, 'data-r': id }, ico(icon), h('span', null, label))));
    const rail = h('aside', { class: 'rail' },
      h('div', { class: 'rail-brand' }, avatar(true), h('div', { class: 'grow' }, h('b', null, botName()), h('span', { class: 'js-tag' }, S.theme.tagline))),
      nav,
      h('div', { class: 'rail-foot' },
        h('div', { class: 'who' }, h('b', { class: 'ell' }, S.user.name), h('span', null, S.user.role === 'owner' ? 'Owner' : 'Admin')),
        h('button', { class: 'btn icon sm', 'aria-label': 'Sign out', title: 'Sign out', onclick: logout }, ico('logout'))));
    const main = h('main', { class: 'main' },
      h('div', { class: 'topbar' }, avatar(true), h('b', { class: 'grow ell' }, botName()),
        h('button', { class: 'btn icon sm', 'aria-label': 'Sign out', onclick: logout }, ico('logout'))),
      h('div', { id: 'view' }));
    $('#app').replaceChildren(h('div', { class: 'shell' }, rail, main));
    window.removeEventListener('hashchange', route); window.addEventListener('hashchange', route);
    route(); startPolling();
  }

  async function logout() {
    try { await api('/api/logout', { method: 'POST', body: {} }); } catch { /* ignore */ }
    S.user = null; stopPolling();
    try { S.pub = await api('/api/public'); } catch { /* ignore */ }
    renderLogin();
  }

  function route() {
    if (!S.user) return;
    const id = (location.hash.slice(1) || 'dashboard');
    const next = NAV.some((n) => n[0] === id) ? id : 'dashboard';
    if (S.route === 'look' && next !== 'look' && lookDirty()) { S.draft = { ...S.theme }; applyTheme(S.theme); }
    S.route = next; S.dash = null; S.syncs = [];
    $$('.nav a').forEach((a) => { if (a.dataset.r === next) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current'); });
    const v = $('#view'); v.replaceChildren();
    const views = { dashboard: viewDash, backups: viewBackups, servers: viewServers, look: viewLook, users: viewUsers };
    Promise.resolve(views[next](v)).catch((e) => { v.replaceChildren(h('div', { class: 'panel empty' }, ico('alert'), h('strong', null, 'Could not load this page'), e.message)); });
    window.scrollTo(0, 0);
  }

  function pageHead(title, ...extra) {
    return h('div', { class: 'page-head' }, h('h1', null, title), h('div', { class: 'sp' }), extra,
      h('a', { class: 'livechip', href: '#dashboard', hidden: true }, h('span', { class: 'dot ok live' }), h('span', { class: 'lc-t' }, 'Backup running')));
  }
  function updateChip() {
    const run = !!(S.snap && S.snap.running), live = S.snap && S.snap.live;
    $$('.livechip').forEach((c) => {
      c.hidden = !run || S.route === 'dashboard';
      if (run && live) $('.lc-t', c).textContent = (live.guard && live.guard.state === 'paused' ? 'Backup paused' : 'Backup running') + ` \u2022 ${Math.round(live.percent * 100)}%`;
    });
  }

  /* ---------------------------------------------------------------- polling */
  function stopPolling() { clearTimeout(S.timer); clearInterval(S.ovTimer); S.timer = 0; S.ovTimer = 0; }
  function startPolling() {
    stopPolling();
    const tick = async () => {
      if (!S.user) return;
      try { await pollOnce(); } catch { /* ignore, retry */ }
      S.timer = setTimeout(tick, S.snap && S.snap.running ? 1000 : 5000);
    };
    tick();
    S.ovTimer = setInterval(() => { if (S.route === 'dashboard') refreshOv(); }, 15000);
  }
  async function pollOnce() {
    const s = await api('/api/progress');
    const was = !!(S.snap && S.snap.running);
    S.snap = s;
    if (s.running && s.live) { S.lastSteps = s.live.steps; S.live = s.live; S.result = null; }
    if (was && !s.running) finished(s);
    updateChip();
    if (S.route === 'dashboard') updateDash();
  }
  function finished(s) {
    const l = s.last || {};
    S.result = { ok: !!l.ok, title: l.title || 'Backup', id: l.backup_id || null, error: l.error || '' };
    toast(l.ok ? 'Backup finished. Link and password are ready.' : `Backup ${(l.error || '').startsWith('Stopped') ? 'stopped' : 'failed'}.`, l.ok ? 'ok' : 'bad');
    refreshBackups(); refreshOv();
  }
  async function refreshOv() { try { S.ov = await api('/api/overview'); if (S.route === 'dashboard') updateDash(); } catch { /* ignore */ } }
  async function refreshBackups() { try { S.backups = (await api('/api/backups')).backups; if (S.route === 'dashboard') updateDash(); if (S.route === 'backups') renderBkList(); } catch { /* ignore */ } }

  /* ---------------------------------------------------------------- shared widgets */
  function secretRow(label, value, { mask = false, link = false } = {}) {
    let shown = !mask;
    const f = h('input', { class: 'field hidden', type: 'text', readonly: true, 'aria-label': label });
    const paint = () => { f.value = shown ? value : '\u2022'.repeat(14); f.classList.toggle('hidden', !shown && mask); };
    paint();
    const kids = [f];
    if (mask) {
      const eye = h('button', { class: 'btn icon sm', 'aria-label': 'Show or hide ' + label, onclick: () => { shown = !shown; paint(); eye.replaceChildren(ico(shown ? 'eyeoff' : 'eye')); } }, ico('eye'));
      kids.push(eye);
    }
    kids.push(h('button', { class: 'btn icon sm', 'aria-label': 'Copy ' + label, title: 'Copy', onclick: async () => toast(await copyText(value) ? `${label} copied` : 'Copy failed. Select the text and copy it.', 'ok') }, ico('copy')));
    if (link) kids.push(h('a', { class: 'btn sm', href: value, target: '_blank', rel: 'noopener noreferrer' }, ico('ext'), 'Open'));
    return h('div', null, h('label', { class: 'lbl' }, label), h('div', { class: 'secret' }, kids));
  }

  function segment(items, get, set) {
    const wrap = h('div', { class: 'seg', role: 'group' });
    const btns = items.map(([v, label]) => h('button', { type: 'button', onclick: () => { set(v); paint(); } }, label));
    const paint = () => btns.forEach((b, i) => b.setAttribute('aria-pressed', String(get() === items[i][0])));
    wrap.append(...btns); paint(); wrap.paint = paint;
    return wrap;
  }

  /* ---------------------------------------------------------------- dashboard */
  const C = 2 * Math.PI * 130;
  const RING = `<svg class="ring" viewBox="0 0 300 300" aria-hidden="true">
    <defs><linearGradient id="ringgrad" gradientUnits="userSpaceOnUse" x1="20" y1="20" x2="280" y2="280">
      <stop offset="0" style="stop-color:var(--accent)"/><stop offset=".55" style="stop-color:var(--accent2)"/><stop offset="1" style="stop-color:var(--accent3)"/></linearGradient></defs>
    <circle class="ticks" cx="150" cy="150" r="146"/>
    <circle class="track" cx="150" cy="150" r="130"/>
    <circle class="arcglow" cx="150" cy="150" r="130" stroke-dasharray="0 ${C.toFixed(1)}"/>
    <circle class="arc" cx="150" cy="150" r="130" stroke-dasharray="0 ${C.toFixed(1)}"/>
    <g class="sweep"><path d="M150 12 A138 138 0 0 1 288 150"/></g>
    <g class="head" style="opacity:0"><circle cx="150" cy="20" r="6.5"/></g></svg>`;
  const PHASES = [['scan', 'Scan', 'scan'], ['zip', 'Zip', 'zip'], ['verify', 'Verify', 'verify'], ['upload', 'Upload', 'upload'], ['lock', 'Lock', 'lock']];
  const MODES = [['servers', 'One zip per server'], ['single', 'One zip total'], ['per_server', '.tar.gz parts']];
  const LEVELS = [[0, 'None'], [1, 'Fast'], [6, 'Balanced'], [9, 'Maximum']];

  async function viewDash(v) {
    const d = S.dash = { cstate: '', itemsKey: '' };
    d.ring = fromHTML(RING);
    d.center = h('div', { class: 'ring-center' });
    d.wrap = h('div', { class: 'ringwrap idle' }, h('div', { class: 'halo' }), d.ring, d.center);
    d.host = h('span', null, '');
    d.stage = h('div', { class: 'stage' });
    d.stats = h('div', { class: 'stats' });
    d.phases = h('div', { class: 'phases', hidden: true }, PHASES.map(([, label, ic]) => h('div', { class: 'phase' }, h('div', { class: 'pi' }, ico(ic)), label)));
    d.actions = h('div', { class: 'core-actions' });
    const core = h('section', { class: 'panel core' },
      h('div', { class: 'core-host' }, h('span', { class: 'dot ok' }), d.host), d.wrap, d.stage, d.stats, d.phases, d.actions);

    d.opts = h('section', { class: 'panel' });
    d.last = h('section', { class: 'panel' });
    d.strip = h('section', { class: 'panel strip' });
    d.itemsPanel = h('section', { class: 'panel items', hidden: true });
    v.append(pageHead('Dashboard'),
      h('div', { class: 'dash' }, core, h('div', { class: 'stack' }, d.opts, d.last)), d.strip, d.itemsPanel);

    if (!S.servers) { try { S.servers = (await api('/api/servers')).servers; } catch { S.servers = []; } }
    if (!S.backups) await refreshBackups();
    if (!S.ov) await refreshOv();
    if (S.ov && S.opts.mode == null) { S.opts.mode = S.ov.defaults.mode; S.opts.level = S.ov.defaults.level; }
    if (S.route !== 'dashboard') return;
    renderOpts(); updateDash();
  }

  function renderOpts() {
    const d = S.dash; if (!d) return; const o = S.opts;
    const sel = h('select', { id: 'only', 'aria-label': 'Server' },
      h('option', { value: '' }, `All servers${S.servers ? ` (${S.servers.length})` : ''}`),
      (S.servers || []).map((s) => h('option', { value: s.uuid }, s.name)));
    sel.value = o.only;
    sel.addEventListener('change', () => { o.only = sel.value; if (o.only) { o.servers = true; o.panel = false; } else { o.panel = true; } renderOpts(); });
    const chip = (key, label) => h('button', { class: 'chip', type: 'button', 'aria-pressed': String(o[key]), onclick: () => {
      o[key] = !o[key]; if (key === 'servers' && !o.servers) o.only = ''; if (!o.servers && !o.panel) o[key === 'servers' ? 'panel' : 'servers'] = true; renderOpts();
    } }, ico('check'), label);
    d.opts.replaceChildren(
      h('h2', null, 'What to back up'),
      h('div', { class: 'opt-block' }, h('div', { class: 'chips' }, chip('servers', 'Servers'), chip('panel', 'Panel + Wings config'))),
      h('div', { class: 'opt-block' }, h('label', { class: 'lbl', for: 'only' }, 'Which server'), sel),
      h('div', { class: 'opt-block' }, h('label', { class: 'lbl' }, 'Format'), segment(MODES, () => o.mode, (x) => { o.mode = x; })),
      h('div', { class: 'opt-block' }, h('label', { class: 'lbl' }, 'Compression'), segment(LEVELS, () => o.level, (x) => { o.level = x; })),
      h('p', { class: 'note', style: { marginTop: '14px' } }, 'The Gofile link and password are saved on this site and also sent to the owner by Discord DM.'));
    updateDash();
  }

  async function startBackup() {
    const o = S.opts;
    try {
      await api('/api/backup', { method: 'POST', body: { servers: o.servers, panel: o.panel, only: o.only || null, mode: o.mode, level: o.level } });
      S.result = null; toast('Backup started'); await pollOnce();
    } catch (e) { toast(e.message, 'bad'); }
  }
  async function stopBackup() {
    if (!await confirmBox({ title: 'Stop this backup?', text: 'Nothing will be uploaded and temporary files are removed.', ok: 'Stop backup', danger: true })) return;
    try { await api('/api/cancel', { method: 'POST', body: {} }); toast('Stopping\u2026'); await pollOnce(); } catch (e) { toast(e.message, 'bad'); }
  }

  function setArc(frac, show) {
    const d = S.dash, len = Math.max(0, Math.min(1, frac)) * C, da = `${len.toFixed(1)} ${C.toFixed(1)}`;
    for (const c of ['.arc', '.arcglow']) { const el = $(c, d.ring); el.setAttribute('stroke-dasharray', da); el.style.opacity = frac > 0.002 ? '' : '0'; }
    const head = $('.head', d.ring); head.style.opacity = show && frac > 0.002 ? '1' : '0'; head.style.transform = `rotate(${(frac * 360).toFixed(1)}deg)`;
  }

  function updateDash() {
    const d = S.dash; if (!d) return;
    const snap = S.snap, run = !!(snap && snap.running), live = run && snap.live;
    const res = !run && S.result;
    const state = run ? 'run' : res ? 'done' : 'idle';
    if (S.ov) d.host.textContent = `${S.ov.host} \u2022 online`;
    d.wrap.classList.toggle('run', state === 'run'); d.wrap.classList.toggle('idle', state === 'idle');

    if (d.cstate !== state) {
      d.cstate = state;
      if (state === 'idle') {
        d.go = h('button', { class: 'go', onclick: startBackup }, ico('play'), 'Back up now');
        d.center.replaceChildren(d.go);
      } else if (state === 'run') {
        d.pct = h('div', { class: 'pct num' }, '0', h('small', null, '%'));
        d.sub = h('div', { class: 'center-sub' });
        d.center.replaceChildren(h('div', null, d.pct, d.sub));
      } else {
        d.center.replaceChildren(h('div', null,
          h('div', { class: 'result-mark ' + (res.ok ? 'ok' : 'bad') }, ico(res.ok ? 'check' : 'x')),
          h('div', { class: 'center-sub', style: { margin: '0 auto' } }, res.ok ? 'Backup ready' : (res.error.startsWith('Stopped') ? 'Backup stopped' : 'Backup failed'))));
      }
    }

    if (state === 'idle') {
      setArc(0, false);
      d.wrap.classList.remove('paused'); d.stage.classList.remove('warn');
      d.stage.textContent = S.ov && !S.ov.servers && S.opts.servers && !S.ov.wingsApi ? 'No servers found on this node.' : 'Ready when you are.';
      d.stats.replaceChildren(h('span', null, S.ov && S.ov.disk ? `${bytes(S.ov.disk.free)} free for temporary files` : ''), S.ov && S.ov.cpuLimit < 100 ? h('span', null, `Uses at most ${S.ov.cpuLimit}% CPU and pauses if the VPS is overloaded`) : null);
      d.phases.hidden = true; d.actions.replaceChildren();
    } else if (state === 'run' && live) {
      const pct = Math.round(live.percent * 100);
      setArc(live.percent, true);
      d.pct.firstChild.nodeValue = String(pct);
      d.sub.textContent = live.itemsTotal ? `Item ${Math.min(live.itemsDone + 1, live.itemsTotal)} of ${live.itemsTotal}` : (live.single ? '' : 'Compressing + uploading');
      const g = live.guard || {}, paused = g.state === 'paused';
      d.wrap.classList.toggle('paused', paused);
      d.stage.classList.toggle('warn', paused);
      d.stage.textContent = paused ? g.note : live.stage;
      const st = [];
      if (g.limit && g.limit < 100) st.push(h('span', null, 'CPU limit ', h('b', { class: 'num' }, g.limit + '%')));
      if (!paused && live.speed > 0) st.push(h('span', null, 'Speed ', h('b', { class: 'num' }, bytes(live.speed) + '/s')));
      if (!paused && live.eta != null) st.push(h('span', null, 'Left ', h('b', { class: 'num' }, '~' + dur(live.eta))));
      st.push(h('span', null, 'Time ', h('b', { class: 'num' }, dur(live.elapsed))));
      if (live.files) st.push(h('span', null, 'Files ', h('b', { class: 'num' }, live.files.toLocaleString())));
      d.stats.replaceChildren(...st);
      d.phases.hidden = !live.single;
      if (live.single) {
        const cur = Math.max(0, PHASES.findIndex((p) => p[0] === live.phase));
        $$('.phase', d.phases).forEach((el, i) => { el.classList.toggle('done', i < cur); el.classList.toggle('cur', i === cur); });
      }
      if (!d.stopBtn || !d.actions.contains(d.stopBtn)) { d.stopBtn = h('button', { class: 'btn danger', onclick: stopBackup }, ico('stop'), 'Stop backup'); d.actions.replaceChildren(d.stopBtn); }
      d.stopBtn.disabled = !!live.cancelling; d.stopBtn.lastChild.nodeValue = live.cancelling ? 'Stopping\u2026' : 'Stop backup';
    } else if (state === 'done') {
      setArc(res.ok ? 1 : (S.live ? S.live.percent : 0), true);
      d.stage.textContent = res.ok ? 'Link and password are saved below.' : (res.error && res.error !== 'Stopped' ? res.error.slice(0, 200) : 'Nothing was uploaded.');
      d.stats.replaceChildren(); d.phases.hidden = true;
      if (!d.actions.querySelector('.again')) {
        d.actions.replaceChildren(h('button', { class: 'btn primary again', onclick: () => { S.result = null; updateDash(); } }, ico('play'), 'Back up again'),
          res.ok ? h('a', { class: 'btn', href: '#backups', style: { marginLeft: '8px' } }, 'See all backups') : null);
      }
    }
    if (d.go) d.go.disabled = !(S.opts.servers || S.opts.panel);
    updateLast(); updateStrip(); updateItems(run);
  }

  function updateLast() {
    const d = S.dash, b = S.backups && S.backups[0];
    if (!b) {
      d.last.replaceChildren(h('h2', null, 'Latest backup'), h('div', { class: 'empty', style: { padding: '20px 8px' } }, ico('archive'), h('strong', null, 'No backups yet'), 'Press the big button to make your first one.'));
      return;
    }
    const key = b.id;
    if (d.lastKey === key) return;
    d.lastKey = key;
    d.last.replaceChildren(
      h('div', { class: 'ptitle' }, h('span', { class: 'dot ' + (b.ok ? 'ok' : 'bad') }), 'Latest backup', h('span', { class: 'sub' }, `${ago(b.time)} \u2022 ${b.ok ? bytes(b.size) : 'failed'}`)),
      b.ok && b.link ? h('div', { class: 'lastbk' }, secretRow('Gofile link', b.link, { link: true }), b.password ? secretRow('Password', b.password, { mask: true }) : h('div', { class: 'warnbox' }, 'No password was set on this folder.'),
        h('a', { class: 'btn sm', href: '#backups', style: { alignSelf: 'flex-start' } }, 'Details and older backups'))
        : h('div', { class: 'warnbox bad' }, b.error || 'This run did not finish.'));
  }

  function updateStrip() {
    const d = S.dash, o = S.ov; if (!o) return;
    const bk = o.backups;
    const cell = (value, label, extra) => h('div', null, h('b', { class: 'num' }, value), h('span', null, label), extra);
    const free = o.disk ? o.disk.free / o.disk.total : 0;
    d.strip.replaceChildren(
      cell(String(o.servers), o.wingsApi ? 'servers on this node' : 'servers (Wings API offline)'),
      cell(String(bk.total), bk.failed ? `backups saved \u2022 ${bk.failed} not finished` : 'backups saved'),
      cell(o.disk ? bytes(o.disk.free) : '\u2014', 'free disk for temp files', o.disk ? h('div', { class: 'bar' }, h('i', { style: { width: Math.round(free * 100) + '%' } })) : null),
      cell(o.schedule ? `every ${o.schedule.hours} h` : 'Off', o.schedule ? 'auto backup \u2022 next ' + new Date(o.schedule.next * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : 'auto backup (Discord /schedule)'),
      cell(dur(o.uptime), o.latency != null ? `bot uptime \u2022 ${o.latency} ms` : 'bot uptime'));
  }

  function updateItems(run) {
    const d = S.dash, steps = run && S.snap.live ? S.snap.live.steps : (S.result ? S.lastSteps : []);
    d.itemsPanel.hidden = !steps.length;
    if (!steps.length) return;
    const key = JSON.stringify(steps.map((s) => [s.status, Math.round(s.fraction * 100)])) + steps.length;
    if (key === d.itemsKey) return; d.itemsKey = key;
    const icon = { done: 'check', failed: 'x', skipped: 'alert', pending: null, active: null };
    const done = steps.filter((s) => s.status === 'done').length;
    d.itemsPanel.replaceChildren(h('div', { class: 'ptitle' }, 'This run', h('span', { class: 'sub num' }, `${done} of ${steps.length} done`)),
      h('div', { class: 'items-scroll' }, steps.map((s) => h('div', { class: 'item ' + s.status, title: s.note || '' },
        h('div', { class: 'st' }, icon[s.status] ? ico(icon[s.status]) : h('span', { class: 'dot' + (s.status === 'active' ? ' ok live' : '') })),
        h('div', { class: 'ell' }, s.name, s.note && s.status !== 'done' ? h('span', { class: 'faint' }, ' \u2022 ' + s.note) : null),
        h('div', { class: 'mini' }, h('i', { style: { width: (s.status === 'done' ? 100 : Math.round(s.fraction * 100)) + '%' } })),
        h('div', { class: 'pc num' }, s.status === 'done' ? '100%' : s.status === 'active' ? Math.round(s.fraction * 100) + '%' : '')))));
  }

  /* ---------------------------------------------------------------- backups */
  async function viewBackups(v) {
    const q = h('input', { type: 'text', placeholder: 'Search by name, person or date', 'aria-label': 'Search backups', value: S.bkq });
    q.addEventListener('input', () => { S.bkq = q.value; renderBkList(); });
    const seg = segment([['all', 'All'], ['ok', 'Finished'], ['bad', 'Not finished']], () => S.bkf, (x) => { S.bkf = x; renderBkList(); });
    S.bkList = h('div', null, h('div', { class: 'skeleton' }));
    v.append(pageHead('Backups'), h('div', { class: 'toolbar' }, h('div', { class: 'search' }, ico('search'), q), seg), S.bkList);
    await refreshBackups(); renderBkList();
  }

  function renderBkList() {
    if (S.route !== 'backups' || !S.bkList) return;
    const q = S.bkq.trim().toLowerCase();
    const list = (S.backups || []).filter((b) => (S.bkf === 'all' || (S.bkf === 'ok') === !!b.ok) &&
      (!q || [b.title, b.by, b.name, when(b.time), (b.rows || []).map((r) => r.name).join(' ')].join(' ').toLowerCase().includes(q)));
    if (!list.length) {
      S.bkList.replaceChildren(h('div', { class: 'panel empty' }, ico('archive'), h('strong', null, S.backups && S.backups.length ? 'Nothing matches' : 'No backups yet'),
        S.backups && S.backups.length ? 'Try another search or filter.' : 'Start one from the dashboard. Every run is listed here with its link and password.'));
      return;
    }
    S.bkList.replaceChildren(...list.map(bkItem));
  }

  function bkItem(b) {
    const open = S.open.has(b.id);
    const el = h('article', { class: 'panel bk' + (open ? ' open' : '') });
    const head = h('button', { class: 'bk-head', 'aria-expanded': String(open), onclick: () => {
      const o = el.classList.toggle('open'); head.setAttribute('aria-expanded', String(o)); o ? S.open.add(b.id) : S.open.delete(b.id);
      if (o && !body.hasChildNodes()) fill();
    } },
      h('span', { class: 'dot ' + (b.ok ? 'ok' : 'bad') }),
      h('span', { class: 'grow' }, h('div', { class: 't ell' }, b.title || 'Backup'), h('div', { class: 's ell' }, `${when(b.time)} \u2022 by ${b.by || 'unknown'}`)),
      h('span', { class: 'r' }, h('div', { class: 'num' }, b.ok ? bytes(b.size) : 'Not finished'), h('div', { class: 's faint' }, ago(b.time))),
      ico('chev', 'chev'));
    const body = h('div', { class: 'bk-body' });
    const fill = () => {
      const kv = [['Format', ({ servers: 'One zip per server', single: 'One zip total', per_server: '.tar.gz parts' })[b.mode] || b.mode || '\u2014'],
        ['Size', b.ok ? bytes(b.size) : '\u2014'], ['Data read', b.src ? bytes(b.src) : '\u2014'], ['Files', b.files ? b.files.toLocaleString() : '\u2014'], ['Took', b.took ? dur(b.took) : '\u2014']];
      body.append(
        b.ok && b.link ? h('div', { class: 'stack', style: { marginTop: '16px' } }, secretRow('Gofile link', b.link, { link: true }),
          b.password ? secretRow('Password', b.password, { mask: true }) : h('div', { class: 'warnbox' }, 'No password could be set on this folder. Anyone with the link can download it.'),
          h('div', null, h('button', { class: 'btn sm', onclick: async () => toast(await copyText(`Link: ${b.link}\nPassword: ${b.password || '(none)'}`) ? 'Link and password copied' : 'Copy failed', 'ok') }, ico('copy'), 'Copy link + password')))
          : (b.error ? h('div', { class: 'warnbox bad', style: { marginTop: '16px' } }, b.error) : null),
        h('div', { class: 'kv' }, kv.map(([k, val]) => h('div', null, h('span', null, k), h('b', null, val)))),
        b.sha256 ? h('div', { class: 'note mono', style: { overflowWrap: 'anywhere' } }, 'SHA-256 ' + b.sha256) : null,
        b.zips && b.zips.length ? h('div', { class: 'sect' }, h('div', { class: 'lbl' }, `Zip files in the folder (${b.zips.length})`),
          h('div', { class: 'list' }, b.zips.map((z) => h('div', null, ico('archive'), h('span', { class: 'grow' }, z.name), h('span', { class: 'faint num' }, bytes(z.size)))))) : null,
        b.rows && b.rows.length ? h('div', { class: 'sect' }, h('div', { class: 'lbl' }, `Servers (${b.rows.length})`),
          h('div', { class: 'list' }, b.rows.map((r) => h('div', null, h('span', { class: 'grow' }, r.name),
            r.size ? h('span', { class: 'faint num' }, bytes(r.size)) : null,
            h('span', { class: 'tag ' + (r.status === 'OK' ? 'ok' : r.status === 'FAILED' ? 'bad' : 'warn') }, (r.status || '').toLowerCase()))))) : null,
        b.notes && b.notes.length ? b.notes.map((n) => h('div', { class: 'warnbox' }, n)) : null,
        h('div', { class: 'row', style: { marginTop: '18px', justifyContent: 'flex-end' } },
          h('button', { class: 'btn danger sm', onclick: async () => {
            if (!await confirmBox({ title: 'Remove this entry?', text: 'It only disappears from this list. The files on Gofile are not deleted.', ok: 'Remove', danger: true })) return;
            try { await api('/api/backups/' + encodeURIComponent(b.id), { method: 'DELETE' }); S.backups = S.backups.filter((x) => x.id !== b.id); S.open.delete(b.id); renderBkList(); toast('Entry removed'); } catch (e) { toast(e.message, 'bad'); }
          } }, ico('trash'), 'Remove from list')));
    };
    el.append(head, body);
    if (open) fill();
    return el;
  }

  /* ---------------------------------------------------------------- servers */
  async function viewServers(v) {
    const q = h('input', { type: 'text', placeholder: 'Search servers', 'aria-label': 'Search servers' });
    const box = h('div', null, h('div', { class: 'skeleton' }));
    v.append(pageHead('Servers'), h('div', { class: 'toolbar' }, h('div', { class: 'search' }, ico('search'), q)), box);
    let data;
    try { data = await api('/api/servers'); S.servers = data.servers; } catch (e) { box.replaceChildren(h('div', { class: 'panel empty' }, ico('alert'), h('strong', null, 'Could not read the servers'), e.message)); return; }
    const render = () => {
      const t = q.value.trim().toLowerCase();
      const list = data.servers.filter((s) => !t || (s.name + ' ' + s.uuid).toLowerCase().includes(t));
      const busy = !!(S.snap && S.snap.running);
      box.replaceChildren(
        ...(data.notes.length ? [h('div', { class: 'warnbox', style: { marginBottom: '12px' } }, data.notes.join(' \u2022 '))] : []),
        ...(list.length ? list.map((s) => h('div', { class: 'panel srv' },
          h('span', { class: 'dot ' + (s.state === 'running' ? 'ok live' : s.state === 'starting' ? 'warn' : '') }),
          h('div', { class: 'grow' }, h('div', { class: 'n ell' }, s.name), h('div', { class: 'note mono ell' }, s.uuid)),
          h('span', { class: 'tag ' + (s.state === 'running' ? 'ok' : '') }, s.state),
          h('button', { class: 'btn sm', disabled: busy, title: busy ? 'A backup is already running' : '', onclick: async () => {
            if (!await confirmBox({ title: `Back up ${s.name}?`, text: 'Only this server is backed up. The link and password will be saved on this site and DMed to the owner.', ok: 'Start backup' })) return;
            try {
              await api('/api/backup', { method: 'POST', body: { servers: true, panel: false, only: s.uuid, mode: S.opts.mode || (S.ov && S.ov.defaults.mode) || null, level: S.opts.level == null ? null : S.opts.level } });
              S.result = null; toast('Backup started'); location.hash = '#dashboard';
            } catch (e) { toast(e.message, 'bad'); }
          } }, ico('archive'), 'Back up')))
          : [h('div', { class: 'panel empty' }, ico('server'), h('strong', null, data.servers.length ? 'Nothing matches' : 'No servers found'), data.servers.length ? 'Try another search.' : 'Check WINGS_VOLUMES_DIR and WINGS_CONFIG_DIR in the bot .env.')]));
    };
    q.addEventListener('input', render); render();
  }

  /* ---------------------------------------------------------------- appearance */
  const LOOK_KEYS = ['mode', 'accent', 'accent2', 'accent3', 'baseDark', 'baseLight', 'anim', 'animSpeed', 'animDensity', 'bgImage', 'bgFit', 'bgBlur', 'bgDim', 'glass', 'radius', 'font', 'tagline'];
  const lookDirty = () => !!S.draft && !!S.theme && LOOK_KEYS.some((k) => S.draft[k] !== S.theme[k]);

  function viewLook(v) {
    S.draft = { ...S.theme };
    const D = S.draft, syncs = S.syncs;
    const bar = h('div', { class: 'savebar hide' });
    const touch = (patch) => { Object.assign(D, patch); applyTheme(D); syncs.forEach((f) => f()); };
    const sync = (f) => { syncs.push(f); f(); };

    const presets = h('div', { class: 'presets' }, Object.entries(PRESETS).map(([id, p]) => {
      const b = h('button', { class: 'preset', type: 'button', onclick: () => touch({ preset: id, accent: p.accent, accent2: p.accent2, accent3: p.accent3, baseDark: p.baseDark, baseLight: p.baseLight }) },
        h('i', { style: { background: `linear-gradient(135deg, ${p.accent}, ${p.accent2}, ${p.accent3})` } }), p.name);
      sync(() => b.setAttribute('aria-pressed', String(D.preset === id)));
      return b;
    }));
    const picker = (key, label, dynKey) => {
      const inp = h('input', { type: 'color', 'aria-label': label });
      inp.addEventListener('input', () => touch({ [dynKey ? (D.mode === 'dark' ? 'baseDark' : 'baseLight') : key]: inp.value, preset: 'custom' }));
      sync(() => { inp.value = dynKey ? (D.mode === 'dark' ? D.baseDark : D.baseLight) : D[key]; });
      return h('label', { class: 'c' }, inp, label);
    };
    const slider = (key, label, min, max, step, fmt = (x) => x) => {
      const out = h('output', null), inp = h('input', { type: 'range', min, max, step, 'aria-label': label });
      inp.addEventListener('input', () => touch({ [key]: Number(inp.value) }));
      sync(() => { inp.value = D[key]; out.textContent = fmt(D[key]); });
      return h('div', { class: 'slider' }, h('span', null, label), inp, out);
    };
    const tiles = h('div', { class: 'animtiles' }, ANIMS.map(([id, label]) => {
      const g = { aurora: 'radial-gradient(circle at 30% 40%, var(--accent), transparent 60%), radial-gradient(circle at 75% 60%, var(--accent2), transparent 60%)',
        particles: 'radial-gradient(circle, var(--accent2) 1.5px, transparent 2px) 0 0/12px 12px', stars: 'radial-gradient(circle, #fff 1px, transparent 1.5px) 0 0/9px 9px, var(--base)',
        waves: 'linear-gradient(170deg, transparent 40%, var(--accent) 41%, var(--accent2))', gradient: 'linear-gradient(120deg, var(--accent), var(--accent2), var(--accent3))', none: 'rgb(var(--base-rgb))' }[id];
      const b = h('button', { class: 'tile', type: 'button', onclick: () => touch({ anim: id }) }, h('span', { class: 'sw', style: { background: g, border: '1px solid var(--line)' } }), label);
      sync(() => b.setAttribute('aria-pressed', String(D.anim === id)));
      return b;
    }));

    const urlIn = h('input', { type: 'url', placeholder: 'https://example.com/wallpaper.jpg', 'aria-label': 'Background image address', maxlength: '480' });
    const prev = h('div', { class: 'bgprev' });
    const file = h('input', { type: 'file', accept: 'image/png,image/jpeg,image/gif,image/webp', class: 'sr', tabindex: '-1' });
    file.addEventListener('change', async () => {
      const f = file.files[0]; if (!f) return;
      if (f.size > 8 * 1024 * 1024) { toast('Image is too big (max 8 MB).', 'bad'); return; }
      const fd = new FormData(); fd.append('file', f);
      try { const t = await api('/api/background', { method: 'POST', form: fd }); S.theme.bgImage = t.bgImage; touch({ bgImage: t.bgImage }); toast('Background uploaded'); } catch (e) { toast(e.message, 'bad'); }
      file.value = '';
    });
    sync(() => { prev.style.backgroundImage = D.bgImage ? `url("${SAFE_BG.test(D.bgImage) ? D.bgImage : ''}")` : 'none'; prev.textContent = D.bgImage ? '' : 'No background image'; if (document.activeElement !== urlIn) urlIn.value = /^https?:/.test(D.bgImage) ? D.bgImage : ''; });
    const fit = segment([['cover', 'Fill'], ['contain', 'Fit'], ['tile', 'Tile']], () => D.bgFit, (x) => touch({ bgFit: x }));
    syncs.push(() => fit.paint());
    const mode = segment([['dark', 'Dark'], ['light', 'Light']], () => D.mode, (x) => touch({ mode: x }));
    syncs.push(() => mode.paint());
    const font = segment([['sans', 'Clean'], ['rounded', 'Rounded'], ['mono', 'Mono'], ['serif', 'Serif']], () => D.font, (x) => touch({ font: x }));
    syncs.push(() => font.paint());
    const tag = h('input', { type: 'text', maxlength: '48', 'aria-label': 'Tagline under the name' });
    tag.addEventListener('input', () => touch({ tagline: tag.value }));
    sync(() => { if (document.activeElement !== tag) tag.value = D.tagline; });

    const saveBtn = h('button', { class: 'btn primary', onclick: async () => {
      try { S.theme = await api('/api/theme', { method: 'POST', body: D }); S.draft = { ...S.theme }; Object.assign(D, S.theme); applyTheme(D); syncs.forEach((f) => f()); toast('Look saved for everyone who signs in'); } catch (e) { toast(e.message, 'bad'); }
    } }, ico('check'), 'Save look');
    const revert = h('button', { class: 'btn', onclick: () => { Object.assign(D, S.theme); applyTheme(D); syncs.forEach((f) => f()); } }, 'Undo changes');
    bar.append(h('span', { class: 'grow dim' }, 'You have unsaved changes.'), revert, saveBtn);
    syncs.push(() => bar.classList.toggle('hide', !lookDirty()));

    v.append(pageHead('Appearance',
      h('button', { class: 'btn sm', onclick: async () => {
        if (!await confirmBox({ title: 'Reset the look?', text: 'Colours, animation and background go back to the defaults. An uploaded image is deleted.', ok: 'Reset', danger: true })) return;
        try { S.theme = await api('/api/theme', { method: 'POST', body: { reset: true } }); Object.assign(D, S.theme); applyTheme(D); syncs.forEach((f) => f()); toast('Look reset'); } catch (e) { toast(e.message, 'bad'); }
      } }, 'Reset to default')),
      h('div', { class: 'look' },
        h('div', { class: 'stack' },
          h('section', { class: 'panel' }, h('h2', null, 'Colours'), presets,
            h('div', { class: 'colors', style: { marginTop: '16px' } }, picker('accent', 'Main'), picker('accent2', 'Second'), picker('accent3', 'Third'), picker('base', 'Page', true)),
            h('div', { style: { marginTop: '16px' } }, h('label', { class: 'lbl' }, 'Mode'), mode)),
          h('section', { class: 'panel' }, h('h2', null, 'Shape and text'),
            slider('glass', 'Card opacity', 20, 95, 1, (x) => x + '%'), slider('radius', 'Corner radius', 0, 30, 1, (x) => x + 'px'),
            h('div', { style: { marginTop: '16px' } }, h('label', { class: 'lbl' }, 'Font'), font),
            h('div', { style: { marginTop: '16px' } }, h('label', { class: 'lbl' }, 'Line under the name'), tag))),
        h('div', { class: 'stack' },
          h('section', { class: 'panel' }, h('h2', null, 'Animation'), tiles,
            slider('animSpeed', 'Speed', 0.2, 3, 0.1, (x) => x.toFixed(1) + 'x'), slider('animDensity', 'Amount', 0.3, 2, 0.1, (x) => x.toFixed(1) + 'x')),
          h('section', { class: 'panel' }, h('h2', null, 'Background image'), prev,
            h('div', { class: 'row', style: { marginBottom: '10px' } }, h('div', { class: 'grow' }, urlIn),
              h('button', { class: 'btn', onclick: () => {
                const val = urlIn.value.trim();
                if (!/^https?:\/\/[^\s"'()<>\\]{3,480}$/.test(val)) { toast('Paste a full image address starting with https://', 'bad'); return; }
                touch({ bgImage: val });
              } }, 'Use')),
            h('div', { class: 'row', style: { flexWrap: 'wrap' } },
              h('button', { class: 'btn', onclick: () => file.click() }, ico('upload'), 'Upload image'), file,
              h('button', { class: 'btn danger', onclick: () => touch({ bgImage: '' }) }, ico('trash'), 'Remove'), h('span', { class: 'note' }, 'PNG, JPG, GIF or WEBP, max 8 MB')),
            h('div', { style: { marginTop: '16px' } }, h('label', { class: 'lbl' }, 'Size'), fit),
            slider('bgBlur', 'Blur', 0, 40, 1, (x) => x + 'px'), slider('bgDim', 'Darken', 0, 90, 1, (x) => x + '%')))),
      bar);
  }

  /* ---------------------------------------------------------------- account */
  async function viewUsers(v) {
    const box = h('div', { class: 'stack' }, h('div', { class: 'skeleton' }));
    v.append(pageHead('Account'), box);
    const data = await api('/api/users');
    const cur = h('input', { type: 'password', autocomplete: 'current-password', maxlength: '200' });
    const n1 = h('input', { type: 'password', autocomplete: 'new-password', maxlength: '200' });
    const n2 = h('input', { type: 'password', autocomplete: 'new-password', maxlength: '200' });
    const err = h('div', { class: 'err', role: 'alert' });
    const pwForm = h('form', { class: 'stack', style: { maxWidth: '380px' }, novalidate: true },
      h('div', null, h('label', { class: 'lbl' }, 'Current password'), cur), h('div', null, h('label', { class: 'lbl' }, 'New password (8+ characters)'), n1),
      h('div', null, h('label', { class: 'lbl' }, 'Repeat new password'), n2), err, h('div', null, h('button', { class: 'btn primary', type: 'submit' }, 'Change password')));
    pwForm.addEventListener('submit', async (e) => {
      e.preventDefault(); err.textContent = '';
      if (n1.value.length < 8) { err.textContent = 'The new password needs at least 8 characters.'; return; }
      if (n1.value !== n2.value) { err.textContent = 'The two new passwords are not the same.'; return; }
      try { await api('/api/password', { method: 'POST', body: { current: cur.value, new: n1.value } }); cur.value = n1.value = n2.value = ''; toast('Password changed'); } catch (ex) { err.textContent = ex.message; }
    });
    const panels = [h('section', { class: 'panel' }, h('h2', null, 'Change your password'), pwForm)];

    const rows = h('div', { class: 'list', style: { maxHeight: 'none', marginBottom: '16px' } }, data.users.map((u) => h('div', null,
      h('span', { class: 'grow' }, u.name, S.user.name.toLowerCase() === u.name.toLowerCase() ? h('span', { class: 'faint' }, ' (you)') : null),
      h('span', { class: 'tag' }, u.role === 'owner' ? 'owner' : 'admin'),
      data.can_manage && u.role !== 'owner' ? h('button', { class: 'btn danger sm icon', 'aria-label': 'Remove ' + u.name, onclick: async () => {
        if (!await confirmBox({ title: `Remove ${u.name}?`, text: 'This person can no longer sign in to the website.', ok: 'Remove', danger: true })) return;
        try { await api('/api/users/' + encodeURIComponent(u.name), { method: 'DELETE' }); toast('User removed'); route(); } catch (ex) { toast(ex.message, 'bad'); }
      } }, ico('trash')) : null)));
    const adminPanel = h('section', { class: 'panel' }, h('h2', null, 'People who can sign in'), rows);
    if (data.can_manage) {
      const nu = h('input', { type: 'text', autocomplete: 'off', maxlength: '32', autocapitalize: 'none' }), np = h('input', { type: 'password', autocomplete: 'new-password', maxlength: '200' });
      const e2 = h('div', { class: 'err', role: 'alert' });
      const f = h('form', { class: 'grid2', novalidate: true },
        h('div', null, h('label', { class: 'lbl' }, 'Username'), nu), h('div', null, h('label', { class: 'lbl' }, 'Password (8+ characters)'), np),
        h('div', { style: { gridColumn: '1 / -1' } }, e2, h('button', { class: 'btn primary', type: 'submit' }, ico('plus'), 'Add admin')));
      f.addEventListener('submit', async (e) => {
        e.preventDefault(); e2.textContent = '';
        try { await api('/api/users', { method: 'POST', body: { username: nu.value, password: np.value } }); toast('Admin added'); route(); } catch (ex) { e2.textContent = ex.message; }
      });
      adminPanel.append(f, h('p', { class: 'note', style: { marginTop: '12px' } }, 'Owners are created in the VPS terminal: ./venv/bin/python webpanel.py create-admin'));
    }
    panels.push(adminPanel);
    box.replaceChildren(h('div', { class: 'look' }, panels[0], panels[1]));
  }

  boot();
})();
