// Файловый менеджер в духе Google Drive: папки, загрузка, ссылки, пользователи.
import {
  h, api, errText, qs, dlUrl, humanSize, fmtDate, fmtDateTime, fmtIn, kindOf, previewKind,
  copyText, THEMES, applyTheme, getTheme, AuthLost, triggerAuthLost, qrSvg, keyGroups, recoveryText,
} from './util.js';
import { t, tp, tn, quote, lang, setLang, LANGS } from './i18n.js';
import { icon } from './icons.js';
import { createUploader, collectDropped } from './upload.js';

const coarse = window.matchMedia('(pointer: coarse)').matches;
const PERMS = [
  ['r', t('Download'), t('view and download files')],
  ['w', t('Upload'), t('upload files and create folders')],
  ['d', t('Delete'), t('delete, rename and move')],
  ['s', t('Share'), t('create public download links')],
  ['a', t('Admin'), t('everything + manage users')],
];

const D = {
  me: null, user: '', host: 'vault', perms: '', home: '',
  view: 'files', cwd: [], entries: [], query: '',
  sort: { key: 'name', dir: 1 },
  layout: 'list',
  selected: new Set(), anchor: null, order: [],
  sharedPaths: new Set(),
  loadToken: 0, dialogs: 0, preview: null, menu: null,
  openDialogs: [],   // функции закрытия открытых диалогов (сверху — последний)
};
let refs = {};
let ctl = null;   // AbortController для всех слушателей событий
let callbacks = {};

const can = (p) => D.perms.includes(p) || D.perms.includes('a');
/** replaceChildren без «null» в тексте: пропускает пустые значения. */
const fill = (node, ...kids) => node.replaceChildren(...kids.flat(Infinity).filter((k) => k != null && k !== false));
const isAdmin = () => D.perms.includes('a');
const keyOf = (e) => e.segs.join('/');
const folderHash = (segs) => '#/f/' + segs.map(encodeURIComponent).join('/');
const pathLabel = (segs) => '~' + (segs.length ? '/' + segs.join('/') : '');
const go = (hash) => { if (location.hash === hash) route(); else location.hash = hash; };
const store = {
  get(k, d) { try { const v = localStorage.getItem('vault.' + k); return v == null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem('vault.' + k, JSON.stringify(v)); } catch { /* ignore */ } },
};

/** Обёртка для обработчиков: AuthLost молча, остальное — во всплывающее сообщение. */
const safe = (fn) => async (...args) => {
  try { return await fn(...args); } catch (e) {
    if (!(e instanceof AuthLost)) toast(e.message || String(e), 'err');
    return undefined;
  }
};

// ================================================================= start
export function startDrive(me, cbs) {
  callbacks = cbs;
  D.me = me;
  D.user = me.user;
  D.host = me.host || 'vault';
  D.perms = me.perms || '';
  D.home = me.home || '';
  D.layout = store.get('layout', 'list');
  D.sort = store.get('sort', { key: 'name', dir: 1 });
  ctl = new AbortController();
  buildShell();
  document.getElementById('app').hidden = false;
  document.body.classList.add('in-app');
  const on = (target, ev, fn, o = {}) => target.addEventListener(ev, fn, { ...o, signal: ctl.signal });
  on(window, 'hashchange', route);
  on(document, 'keydown', onKey);
  on(window, 'dragenter', onDragEnter);
  on(window, 'dragover', onDragOver);
  on(window, 'dragleave', onDragLeave);
  on(window, 'drop', onDrop);
  on(window, 'resize', closeMenu);
  if (!location.hash.startsWith('#/')) history.replaceState(null, '', '#/f/');
  route();
  loadStorage();
  renderNotice();
}

export function stopDrive() {
  if (ctl) ctl.abort();
  ctl = null;
  closeMenu();
  [...D.openDialogs].reverse().forEach((c) => c(null));
  if (D.preview) D.preview.close();
  document.querySelectorAll('.modal-wrap, .pv, .menu, .toasts').forEach((n) => n.remove());
  D.dialogs = 0;
  D.openDialogs = [];
  D.preview = null;
  const app = document.getElementById('app');
  fill(app, );
  app.hidden = true;
  document.body.classList.remove('in-app');
}

// ================================================================= shell
function buildShell() {
  const search = h('input', {
    type: 'search', placeholder: t('Search files'), 'aria-label': t('Search files'), autocomplete: 'off', spellcheck: 'false',
    oninput: onSearchInput,
    onkeydown: (e) => { if (e.key === 'Escape') { search.value = ''; onSearchInput(); search.blur(); } },
  });
  const top = h('header', { class: 'top' },
    h('button', { class: 'icon-btn only-mobile', type: 'button', 'aria-label': t('Menu'), onclick: () => refs.app.classList.toggle('drawer-open') }, icon('menu')),
    h('a', { class: 'brand', href: '#/f/' }, h('span', { class: 'brand-mark', text: '>_' }), h('span', { class: 'brand-name', text: D.host }), h('span', { class: 'brand-cursor' })),
    h('label', { class: 'search' }, icon('search'), search),
    h('button', {
      class: 'lang-btn hide-sm', type: 'button', title: LANGS.find(([c]) => c !== lang)[1],
      'aria-label': `${t('Language')}: ${lang.toUpperCase()}`,
      onclick: () => setLang(LANGS.find(([c]) => c !== lang)[0]),
    }, icon('globe'), lang.toUpperCase()),
    h('button', { class: 'user-btn', type: 'button', onclick: (e) => openAccountMenu(e.currentTarget) },
      h('span', { class: 'avatar', text: D.user.slice(0, 1).toUpperCase() }),
      h('span', { class: 'user-name', text: D.user }), icon('chevron-down')));

  const navItem = (view, ic, text, href) => h('a', { class: 'nav-item', href, 'data-view': view }, icon(ic), h('span', { text }));
  const nav = h('nav', { class: 'nav' },
    navItem('files', 'drive', t('My files'), '#/f/'),
    can('s') ? navItem('links', 'link', t('Shared links'), '#/links') : null,
    isAdmin() ? navItem('users', 'users', t('Users'), '#/users') : null);
  const storage = h('div', { class: 'storage' });
  const side = h('aside', { class: 'side' },
    can('w') ? h('button', { class: 'new-btn', type: 'button', onclick: (e) => openNewMenu(e.currentTarget) }, icon('plus'), h('span', { text: t('New') })) : null,
    nav, h('div', { class: 'side-fill' }), storage);

  const bar = h('div', { class: 'bar' });
  const content = h('div', {
    class: 'content',
    oncontextmenu: (e) => {
      if (e.target.closest('.row, .card, .tbl-row')) return;
      if (D.view !== 'files' || !can('w')) return;
      e.preventDefault();
      clearSelection();
      openMenu(newItems(), { x: e.clientX, y: e.clientY });
    },
    onclick: (e) => { if (!e.target.closest('.row, .card, button, a, input') && D.selected.size) clearSelection(); },
  });
  const notice = h('div', { class: 'notice', hidden: true });
  const main = h('main', { class: 'main' }, notice, bar, content);
  const toasts = h('div', { class: 'toasts', 'aria-live': 'polite' });
  refs.toasts = toasts;
  const uploader = createUploader({ toast, onFileDone: onUploadDone });
  const drop = h('div', { class: 'drop', hidden: true }, h('div', { class: 'drop-box' }, icon('upload'), h('div', { class: 'drop-text' })));
  const fab = can('w') ? h('button', { class: 'fab only-mobile', type: 'button', 'aria-label': t('New'), onclick: (e) => openNewMenu(e.currentTarget, true) }, icon('plus')) : null;
  const scrim = h('div', { class: 'scrim', onclick: () => refs.app.classList.remove('drawer-open') });

  const app = document.getElementById('app');
  fill(app, top, side, main, scrim, uploader.el, fab, drop);
  document.body.append(toasts); // поверх диалогов
  refs = { app, top, side, nav, storage, notice, bar, content, search, uploader, drop, toasts };
}

function updateNav() {
  const active = D.view === 'search' ? 'files' : D.view;
  refs.nav.querySelectorAll('.nav-item').forEach((a) => a.classList.toggle('active', a.dataset.view === active));
  refs.app.classList.remove('drawer-open');
}

async function loadStorage() {
  try {
    const r = await api('/api/df');
    if (!r.ok) return;
    const { total, used } = r.data;
    const pct = total ? Math.min(100, (used / total) * 100) : 0;
    fill(refs.storage, 
      h('div', { class: 'storage-label' }, icon('drive'), h('span', { text: t('Storage') })),
      h('div', { class: 'meter' + (pct > 90 ? ' full' : '') }, h('div', { class: 'meter-fill', style: { width: `${pct.toFixed(1)}%` } })),
      h('div', { class: 'storage-text', text: t('{0} of {1} used', humanSize(used), humanSize(total)) }));
  } catch { /* ignore */ }
}

// ================================================================ routing
function route() {
  closeMenu();
  [...D.openDialogs].reverse().forEach((c) => c(null)); // переход по ссылке/кнопке «назад» закрывает диалоги
  if (D.preview) D.preview.close();
  const hash = location.hash || '#/f/';
  D.selected.clear();
  if (hash.startsWith('#/links') && can('s')) {
    D.view = 'links';
    refs.search.value = '';
    safe(renderLinks)();
  } else if (hash.startsWith('#/users') && isAdmin()) {
    D.view = 'users';
    refs.search.value = '';
    safe(renderUsers)();
  } else if (hash.startsWith('#/search/')) {
    D.view = 'search';
    try { D.query = decodeURIComponent(hash.slice(9)); } catch { D.query = ''; }
    if (refs.search.value !== D.query) refs.search.value = D.query;
    safe(loadSearch)();
  } else {
    D.view = 'files';
    let segs = [];
    try { segs = (hash.startsWith('#/f/') ? hash.slice(4) : '').split('/').filter(Boolean).map(decodeURIComponent); } catch { segs = []; }
    D.cwd = segs;
    refs.search.value = '';
    safe(loadDir)();
  }
  updateNav();
}

let searchTimer = null;
function onSearchInput() {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    const q = refs.search.value.trim();
    if (q) go('#/search/' + encodeURIComponent(q));
    else if (D.view === 'search') go(folderHash(D.cwd));
  }, 280);
}

// ============================================================ data loads
async function loadShares() {
  if (!can('s')) { D.sharedPaths = new Set(); return; }
  const r = await api('/api/shares');
  if (r.ok) D.sharedPaths = new Set(r.data.shares.map((s) => s.path).filter((p) => p != null));
}

async function loadDir() {
  const token = ++D.loadToken;
  renderBar();
  if (!refs.content.firstChild || refs.content.dataset.view !== 'files') fill(refs.content, loading());
  refs.content.dataset.view = 'files';
  const [r] = await Promise.all([api('/api/ls?path=' + qs(D.cwd)), loadShares()]);
  if (token !== D.loadToken) return;
  if (!r.ok) {
    if (D.cwd.length) { toast(`${pathLabel(D.cwd)}: ${errText(r)}`, 'err'); go('#/f/'); return; }
    fill(refs.content, empty('folder', t('Cannot open your files'), errText(r)));
    return;
  }
  if (r.data.kind !== 'dir') { go(folderHash(D.cwd.slice(0, -1))); return; }
  D.entries = r.data.entries.map((e) => ({ ...e, segs: [...D.cwd, e.name] }));
  document.title = `${pathLabel(D.cwd)} — ${D.host}`;
  renderBar();
  renderEntries();
}

async function loadSearch() {
  const token = ++D.loadToken;
  refs.content.dataset.view = 'search';
  fill(refs.content, loading());
  renderBar();
  const [r] = await Promise.all([api(`/api/walk?path=&q=${encodeURIComponent(D.query)}`), loadShares()]);
  if (token !== D.loadToken) return;
  if (!r.ok) { fill(refs.content, empty('search', t('Search failed'), errText(r))); return; }
  D.entries = r.data.entries.map((e) => ({ ...e, segs: e.path.split('/') }));
  D.truncated = r.data.truncated;
  document.title = t('Search: {0} — {1}', D.query, D.host);
  renderBar();
  renderEntries();
}

const refresh = () => (D.view === 'search' ? safe(loadSearch)() : D.view === 'files' ? safe(loadDir)() : route());

function onUploadDone(job) {
  if (D.view === 'files' && job.dest.join('/') === D.cwd.join('/')) {
    clearTimeout(onUploadDone.t);
    onUploadDone.t = setTimeout(refresh, 250);
  }
  loadStorage();
}

// ============================================================ rendering
const loading = () => h('div', { class: 'loading' }, h('span', { class: 'spinner' }), t('Loading…'));
function empty(ic, title, text, ...extra) {
  return h('div', { class: 'empty' }, icon(ic, 'empty-ic'), h('div', { class: 'empty-title', text: title }),
    text ? h('div', { class: 'empty-text', text }) : null, ...extra);
}

function sortedEntries() {
  const { key, dir } = D.sort;
  const cmpName = (a, b) => a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: 'base' });
  return [...D.entries].sort((a, b) => {
    if (a.type !== b.type) return a.type === 'dir' ? -1 : 1;
    let c = 0;
    if (key === 'size') c = (a.size || 0) - (b.size || 0);
    else if (key === 'mtime') c = a.mtime - b.mtime;
    return (c || cmpName(a, b)) * dir;
  });
}

function renderEntries() {
  const list = sortedEntries();
  D.order = list.map(keyOf);
  const c = refs.content;
  if (!list.length) {
    if (D.view === 'search') {
      fill(c, empty('search', t('Nothing found for “{0}”', D.query), t('Try another part of the name.')));
    } else {
      fill(c, empty('folder', t('This folder is empty'),
        can('w') ? (coarse ? t('Tap + to upload files.') : t('Drop files here or use the Upload button.')) : t('No files here yet.'),
        can('w') ? h('button', { class: 'btn primary', type: 'button', onclick: () => pickFiles(false) }, icon('upload'), t('Upload files')) : null));
    }
    return;
  }
  const view = D.layout === 'grid' ? gridView(list) : listView(list);
  fill(c, view, D.truncated && D.view === 'search' ? h('div', { class: 'note', text: t('Too many results — refine the search.') }) : null);
}

function sortHead(label, key, cls) {
  const active = D.sort.key === key;
  return h('button', {
    class: `th ${cls}${active ? ' active' : ''}`, type: 'button',
    onclick: () => {
      D.sort = { key, dir: active ? -D.sort.dir : 1 };
      store.set('sort', D.sort);
      renderEntries();
    },
  }, label, active ? h('span', { class: 'sort-arrow', text: D.sort.dir > 0 ? '↑' : '↓' }) : null);
}

function listView(list) {
  const all = list.length && list.every((e) => D.selected.has(keyOf(e)));
  const head = h('div', { class: 'row head' },
    h('span', { class: 'c-check' }, h('input', {
      type: 'checkbox', checked: all, 'aria-label': t('Select all'),
      onclick: () => { if (all) clearSelection(); else { D.selected = new Set(list.map(keyOf)); updateSelection(); } },
    })),
    sortHead(t('Name'), 'name', 'c-name'), sortHead(t('Size'), 'size', 'c-size'), sortHead(t('Modified'), 'mtime', 'c-date'),
    h('span', { class: 'c-act' }));
  return h('div', { class: 'list', role: 'grid' }, head, list.map(rowView));
}

function nameCell(e) {
  const kind = kindOf(e);
  const inSearch = D.view === 'search' && e.segs.length > 1;
  return h('span', { class: 'c-name' },
    icon(kind, 'k-' + kind),
    h('span', { class: 'nm-wrap' },
      h('span', { class: 'nm', text: e.name, title: e.name }),
      inSearch ? h('span', { class: 'in-path', text: pathLabel(e.segs.slice(0, -1)) }) : null,
      h('span', { class: 'meta-m', text: `${e.type === 'dir' ? t('Folder') : humanSize(e.size)} · ${fmtDate(e.mtime)}` })),
    D.sharedPaths.has(keyOf(e)) ? h('span', { class: 'shared-mark', title: t('Has a public link') }, icon('link')) : null);
}

function rowView(e) {
  const key = keyOf(e);
  const sel = D.selected.has(key);
  const quick = [];
  if (!coarse) {
    if (can('r')) quick.push(h('button', { class: 'icon-btn sm', type: 'button', title: e.type === 'dir' ? t('Download as .zip') : t('Download'), onclick: () => downloadEntries([e]) }, icon('download')));
    if (can('s') && can('r')) quick.push(h('button', { class: 'icon-btn sm', type: 'button', title: t('Share link'), onclick: () => safe(shareDialog)(e) }, icon('link')));
  }
  quick.push(h('button', {
    class: 'icon-btn sm', type: 'button', title: t('More actions'),
    onclick: (ev) => { ev.stopPropagation(); if (!D.selected.has(key)) selectOnly(key); openMenu(actionItems(selectedEntries()), ev.currentTarget); },
  }, icon('more')));
  const row = h('div', { class: `row${sel ? ' sel' : ''}`, 'data-key': key, role: 'row' },
    h('span', { class: 'c-check' }, h('input', {
      type: 'checkbox', checked: sel, 'aria-label': t('Select {0}', e.name),
      onclick: (ev) => { ev.stopPropagation(); toggle(key); },
    })),
    nameCell(e),
    h('span', { class: 'c-size', text: e.type === 'dir' ? '—' : humanSize(e.size) }),
    h('span', { class: 'c-date', text: fmtDate(e.mtime), title: fmtDateTime(e.mtime) }),
    h('span', { class: 'c-act' }, quick));
  bindItem(row, e);
  return row;
}

function gridView(list) {
  return h('div', { class: 'grid' }, list.map((e) => {
    const key = keyOf(e);
    const kind = kindOf(e);
    const thumb = kind === 'image' && can('r') && e.size < 15 * 1024 * 1024 && previewKind(e.name) === 'image'
      ? h('img', { src: dlUrl(e.segs, true), alt: '', loading: 'lazy', draggable: 'false' })
      : icon(kind, 'k-' + kind + ' big');
    const card = h('div', { class: `card${D.selected.has(key) ? ' sel' : ''}`, 'data-key': key },
      h('div', { class: 'thumb' }, thumb),
      h('div', { class: 'card-name' }, icon(kind, 'k-' + kind), h('span', { class: 'nm', text: e.name, title: e.name }),
        D.sharedPaths.has(key) ? h('span', { class: 'shared-mark' }, icon('link')) : null),
      h('div', { class: 'card-meta', text: e.type === 'dir' ? t('Folder') : `${humanSize(e.size)} · ${fmtDate(e.mtime)}` }),
      h('button', {
        class: 'icon-btn sm card-more', type: 'button', title: t('More actions'),
        onclick: (ev) => { ev.stopPropagation(); if (!D.selected.has(key)) selectOnly(key); openMenu(actionItems(selectedEntries()), ev.currentTarget); },
      }, icon('more')));
    bindItem(card, e);
    return card;
  }));
}

function bindItem(node, e) {
  const key = keyOf(e);
  node.addEventListener('click', (ev) => {
    if (ev.target.closest('button, input, a')) return;
    if (coarse && !D.selected.size) { openEntry(e); return; }
    if (ev.shiftKey && D.anchor && D.order.includes(D.anchor)) {
      const [a, b] = [D.order.indexOf(D.anchor), D.order.indexOf(key)].sort((x, y) => x - y);
      D.selected = new Set(D.order.slice(a, b + 1));
      updateSelection();
    } else if (ev.ctrlKey || ev.metaKey || coarse) {
      toggle(key);
    } else {
      selectOnly(key);
    }
  });
  node.addEventListener('dblclick', (ev) => { if (!ev.target.closest('button, input')) openEntry(e); });
  node.addEventListener('contextmenu', (ev) => {
    ev.preventDefault();
    if (!D.selected.has(key)) selectOnly(key);
    openMenu(actionItems(selectedEntries()), { x: ev.clientX, y: ev.clientY });
  });
}

// ============================================================ selection
function selectedEntries() { return D.entries.filter((e) => D.selected.has(keyOf(e))); }
function selectOnly(key) { D.selected = new Set([key]); D.anchor = key; updateSelection(); }
function toggle(key) {
  if (D.selected.has(key)) D.selected.delete(key); else D.selected.add(key);
  D.anchor = key;
  updateSelection();
}
function clearSelection() { D.selected.clear(); updateSelection(); }
function updateSelection() {
  refs.content.querySelectorAll('[data-key]').forEach((n) => {
    const on = D.selected.has(n.dataset.key);
    n.classList.toggle('sel', on);
    const cb = n.querySelector('.c-check input');
    if (cb) cb.checked = on;
  });
  const headCb = refs.content.querySelector('.row.head input');
  if (headCb) headCb.checked = D.order.length > 0 && D.order.every((k) => D.selected.has(k));
  renderBar();
}

// ================================================================== bar
function btn(ic, label, onclick, cls = '') {
  return h('button', { class: `btn ${cls}`.trim(), type: 'button', onclick, title: label }, icon(ic), h('span', { class: 'btn-label', text: label }));
}
function iconBtn(ic, title, onclick, cls = '') {
  return h('button', { class: `icon-btn ${cls}`.trim(), type: 'button', title, 'aria-label': title, onclick }, icon(ic));
}

function renderBar() {
  const bar = refs.bar;
  if (D.view !== 'files' && D.view !== 'search') return;
  const sel = selectedEntries();
  if (sel.length) {
    bar.className = 'bar selecting';
    const one = sel.length === 1 ? sel[0] : null;
    fill(bar, 
      iconBtn('close', t('Clear selection'), clearSelection),
      h('span', { class: 'sel-count', text: t('{0} selected', sel.length) }),
      h('div', { class: 'bar-actions' },
        can('r') ? btn('download', t('Download'), () => downloadEntries(sel)) : null,
        one && can('s') && can('r') ? btn('link', t('Share'), () => safe(shareDialog)(one)) : null,
        one && can('d') ? btn('edit', t('Rename'), () => safe(renameEntry)(one)) : null,
        can('d') ? btn('move', t('Move'), () => safe(moveEntries)(sel)) : null,
        can('d') ? btn('trash', t('Delete'), () => safe(deleteEntries)(sel), 'danger') : null));
    return;
  }
  bar.className = 'bar';
  const layoutBtn = iconBtn(D.layout === 'grid' ? 'list' : 'grid', D.layout === 'grid' ? t('List view') : t('Grid view'), () => {
    D.layout = D.layout === 'grid' ? 'list' : 'grid';
    store.set('layout', D.layout);
    renderBar();
    renderEntries();
  });
  if (D.view === 'search') {
    fill(bar, 
      h('div', { class: 'bar-title' }, icon('search'), h('span', { text: t('Results for “{0}”', D.query) })),
      h('div', { class: 'bar-actions' }, layoutBtn));
    return;
  }
  const crumb = h('div', { class: 'crumb', title: pathLabel(D.cwd) },
    h('span', { class: 'p-user', text: `${D.user}@${D.host}` }), h('span', { text: ':' }),
    h('a', { class: 'p-path', href: '#/f/', text: '~' }),
    D.cwd.map((s, i) => [h('span', { class: 'p-path', text: '/' }), h('a', { class: 'p-path', href: folderHash(D.cwd.slice(0, i + 1)), text: s })]),
    h('span', { class: 'p-sign', text: isAdmin() ? '#' : '$' }), h('span', { class: 'cursor' }));
  fill(bar, 
    D.cwd.length ? iconBtn('arrow-up', t('Up one folder'), () => go(folderHash(D.cwd.slice(0, -1)))) : null,
    crumb,
    h('div', { class: 'bar-actions' },
      can('w') ? btn('folder-plus', t('New folder'), () => safe(newFolder)(), 'hide-sm') : null,
      can('w') ? btn('upload', t('Upload'), (e) => openMenu(uploadItems(), e.currentTarget), 'primary hide-sm') : null,
      layoutBtn,
      iconBtn('refresh', t('Refresh'), refresh, 'hide-sm')));
}

// ================================================================ menus
function closeMenu() {
  if (D.menu) { D.menu.remove(); D.menu = null; }
}
function openMenu(items, anchor) {
  closeMenu();
  const m = h('div', { class: 'menu', role: 'menu' }, items.filter(Boolean).map((it) => {
    if (it === '-') return h('div', { class: 'menu-sep' });
    if (it.header) return h('div', { class: 'menu-header' }, it.header);
    return h('button', {
      class: `menu-item${it.danger ? ' danger' : ''}${it.checked ? ' checked' : ''}`, type: 'button', role: 'menuitem',
      onclick: () => { closeMenu(); it.run(); },
    }, icon(it.icon || 'check'), h('span', { class: 'menu-label', text: it.label }), it.hint ? h('span', { class: 'menu-hint', text: it.hint }) : null);
  }));
  document.body.append(m);
  const r = anchor instanceof Element ? anchor.getBoundingClientRect() : { left: anchor.x, right: anchor.x, top: anchor.y, bottom: anchor.y };
  const mw = m.offsetWidth;
  const mh = m.offsetHeight;
  let x = anchor instanceof Element ? r.right - mw : r.left;
  let y = r.bottom + 4;
  if (x + mw > innerWidth - 8) x = innerWidth - mw - 8;
  if (x < 8) x = 8;
  if (y + mh > innerHeight - 8) y = Math.max(8, (anchor instanceof Element ? r.top : r.top) - mh - 4);
  m.style.setProperty('left', `${x}px`);
  m.style.setProperty('top', `${y}px`);
  D.menu = m;
  const first = m.querySelector('.menu-item');
  if (first && !coarse) first.focus({ preventScroll: true });
  const outside = (ev) => {
    if (D.menu !== m) { document.removeEventListener('pointerdown', outside, true); return; }
    if (!m.contains(ev.target)) { closeMenu(); document.removeEventListener('pointerdown', outside, true); }
  };
  setTimeout(() => document.addEventListener('pointerdown', outside, true), 0);
  m.addEventListener('keydown', (ev) => {
    const btns = [...m.querySelectorAll('.menu-item')];
    const i = btns.indexOf(document.activeElement);
    if (ev.key === 'ArrowDown') { ev.preventDefault(); btns[(i + 1) % btns.length].focus(); }
    if (ev.key === 'ArrowUp') { ev.preventDefault(); btns[(i - 1 + btns.length) % btns.length].focus(); }
    if (ev.key === 'Escape') { ev.preventDefault(); closeMenu(); }
  });
}

function uploadItems() {
  return [
    { icon: 'upload', label: t('Upload files'), run: () => pickFiles(false) },
    { icon: 'folder-up', label: t('Upload folder'), run: () => pickFiles(true) },
  ];
}
function newItems() {
  return [
    { icon: 'folder-plus', label: t('New folder'), run: safe(newFolder) },
    '-',
    ...uploadItems(),
    // ссылка, по которой человек без аккаунта пришлёт файлы (раздел «Ссылки» → «Передачи»)
    ...(isAdmin() ? ['-', { icon: 'send', label: t('New transfer'), run: safe(newTransferDialog) }] : []),
  ];
}
function openNewMenu(anchor, above = false) {
  // над кнопкой «+» на телефоне: openMenu сам поднимет меню, раз ниже нет места
  const r = anchor.getBoundingClientRect();
  openMenu(newItems(), above ? { x: r.right - 220, y: r.top } : anchor);
}

function actionItems(sel) {
  if (!sel.length) return [];
  const one = sel.length === 1 ? sel[0] : null;
  const pk = one && one.type !== 'dir' ? previewKind(one.name) : null;
  return [
    one && one.type === 'dir' ? { icon: 'folder', label: t('Open'), run: () => openEntry(one) } : null,
    pk && can('r') ? { icon: 'eye', label: t('Preview'), run: () => openPreview(one) } : null,
    can('r') ? { icon: 'download', label: one && one.type !== 'dir' ? t('Download') : t('Download as .zip'), run: () => downloadEntries(sel) } : null,
    one && can('s') && can('r') ? { icon: 'link', label: t('Share link…'), run: safe(() => shareDialog(one)) } : null,
    D.view === 'search' && one ? { icon: 'folder', label: t('Show in folder'), run: () => go(folderHash(one.segs.slice(0, -1))) } : null,
    can('d') ? '-' : null,
    one && can('d') ? { icon: 'edit', label: t('Rename…'), hint: coarse ? '' : 'F2', run: safe(() => renameEntry(one)) } : null,
    can('d') ? { icon: 'move', label: t('Move to…'), run: safe(() => moveEntries(sel)) } : null,
    can('d') ? { icon: 'trash', label: t('Delete'), hint: coarse ? '' : 'Del', danger: true, run: safe(() => deleteEntries(sel)) } : null,
  ];
}

function openAccountMenu(anchor) {
  const theme = getTheme();
  openMenu([
    { header: [h('b', { text: D.user }), h('span', { class: 'muted', text: isAdmin() ? t('administrator') : permWords(D.perms) }), D.home ? h('span', { class: 'muted', text: t('folder /{0}', D.home) }) : null] },
    '-',
    { icon: 'key', label: t('Change password'), run: safe(changeOwnPassword) },
    { icon: 'shield', label: t('Two-factor authentication'), run: safe(twoFactorDialog) },
    { icon: 'send', label: t('Telegram bot'), run: safe(telegramDialog) },
    { icon: 'terminal', label: t('Sessions'), run: safe(sessionsDialog) },
    isAdmin() ? { icon: 'lock', label: t('Encryption'), run: safe(encryptionDialog) } : null,
    isAdmin() ? { icon: 'refresh', label: t('Updates'), run: safe(updateDialog) } : null,
    ...THEMES.map((th) => ({ icon: th === theme ? 'check' : 'palette', checked: th === theme, label: t('Theme: {0}', THEME_NAMES[th] || th), run: () => applyTheme(th) })),
    '-',
    ...LANGS.map(([code, name]) => ({ icon: code === lang ? 'check' : 'globe', checked: code === lang, label: name, run: () => { if (code !== lang) setLang(code); } })),
    '-',
    { icon: 'logout', label: t('Log out'), run: safe(logout) },
  ], anchor);
}

const THEME_NAMES = { default: t('classic'), matrix: t('matrix'), amber: t('amber') };
const permWords = (p) => PERMS.filter(([c]) => p.includes(c) && c !== 'a').map(([, n]) => n.toLowerCase()).join(', ') || t('no access');

// =============================================================== toasts
function toast(text, kind = '') {
  const el = h('div', { class: `toast ${kind}`.trim(), role: kind === 'err' ? 'alert' : 'status' }, icon(kind === 'err' ? 'close' : 'check'), h('span', { text }));
  refs.toasts.append(el);
  setTimeout(() => el.classList.add('out'), kind === 'err' ? 5000 : 2800);
  setTimeout(() => el.remove(), kind === 'err' ? 5400 : 3200);
}

// ============================================================== dialogs
function dialog({ title, body, actions = [], wide = false, onClose, autofocus = true }) {
  let closed = false;
  const close = (value) => {
    if (closed) return;
    closed = true;
    wrap.remove();
    D.dialogs--;
    D.openDialogs = D.openDialogs.filter((c) => c !== close);
    document.removeEventListener('keydown', onEsc, true);
    if (onClose) onClose(value);
  };
  // Escape закрывает верхний диалог, даже если фокус ушёл из него
  const onEsc = (e) => {
    if (e.key === 'Escape' && D.openDialogs[D.openDialogs.length - 1] === close) {
      e.preventDefault();
      e.stopPropagation();
      close(null);
    }
  };
  const submitAction = actions.find((a) => a.submit);
  const form = h('form', {
    class: `modal${wide ? ' wide' : ''}`, role: 'dialog', 'aria-modal': 'true', 'aria-label': title,
    onsubmit: (e) => { e.preventDefault(); if (submitAction) submitAction.run(close); },
  },
  h('div', { class: 'modal-head' }, h('h2', { text: title }), h('button', { class: 'icon-btn sm', type: 'button', 'aria-label': t('Close'), onclick: () => close(null) }, icon('close'))),
  h('div', { class: 'modal-body' }, body),
  actions.length ? h('div', { class: 'modal-actions' }, actions.map((a) => h('button', {
    class: `btn${a.primary ? ' primary' : ''}${a.danger ? ' danger-solid' : ''}`, type: a.submit ? 'submit' : 'button',
    onclick: a.submit ? null : () => (a.run ? a.run(close) : close(a.value)),
  }, a.label))) : null);
  const wrap = h('div', { class: 'modal-wrap', onmousedown: (e) => { if (e.target === wrap) close(null); } }, form);
  document.body.append(wrap);
  D.dialogs++;
  D.openDialogs.push(close);
  document.addEventListener('keydown', onEsc, true);
  requestAnimationFrame(() => {
    if (!autofocus) { form.tabIndex = -1; form.focus({ preventScroll: true }); return; }
    const f = form.querySelector('input:not([type=checkbox]):not([readonly]), select, .btn.primary');
    if (f) f.focus();
  });
  return { close, form };
}

/** Поле ввода в диалоге. onSubmit(value) -> строка ошибки или null (успех). */
function promptDialog({ title, label, value = '', ok = 'OK', hint, selectStem = false, onSubmit }) {
  return new Promise((resolve) => {
    const inp = h('input', { class: 'field', type: 'text', autocomplete: 'off', spellcheck: 'false' });
    inp.value = value;
    const err = h('div', { class: 'field-err', role: 'alert' });
    let busy = false;
    const d = dialog({
      title,
      body: [h('label', { class: 'lbl' }, h('span', { text: label }), inp), hint ? h('div', { class: 'hint', text: hint }) : null, err],
      actions: [{ label: t('Cancel'), value: null }, {
        label: ok, primary: true, submit: true,
        run: async (close) => {
          if (busy) return;
          const v = inp.value.trim();
          if (!v) { err.textContent = t('This field cannot be empty'); return; }
          if (onSubmit) {
            busy = true;
            const problem = await onSubmit(v).catch((e) => e.message);
            busy = false;
            if (problem) { err.textContent = problem; return; }
          }
          close(v);
        },
      }],
      onClose: resolve,
    });
    requestAnimationFrame(() => {
      inp.focus();
      const dot = value.lastIndexOf('.');
      inp.setSelectionRange(0, selectStem && dot > 0 ? dot : value.length);
    });
    return d;
  });
}

function confirmDialog({ title, text, ok = 'OK', danger = false }) {
  return new Promise((resolve) => {
    dialog({
      title,
      body: h('p', { class: 'muted', text }),
      actions: [{ label: t('Cancel'), value: false }, { label: ok, primary: !danger, danger, value: true }],
      onClose: (v) => resolve(Boolean(v)),
    });
  });
}

function selectField(options, value) {
  const s = h('select', { class: 'field' }, options.map(([v, label]) => h('option', { value: v, text: label })));
  s.value = value;
  return s;
}

// ============================================================== actions
function openEntry(e) {
  if (e.type === 'dir') { go(folderHash(e.segs)); return; }
  if (!can('r')) { toast(t('Your account can upload, but not download files'), 'err'); return; }
  if (previewKind(e.name)) openPreview(e); else downloadEntries([e]);
}

function triggerDownload(url) {
  const a = h('a', { href: url, download: '' });
  document.body.append(a);
  a.click();
  a.remove();
}

function downloadEntries(list) {
  if (!can('r') || !list.length) return;
  if (list.length === 1) {
    triggerDownload(dlUrl(list[0].segs));
    toast(list[0].type === 'dir' ? t('Preparing {0}.zip…', list[0].name) : t('Downloading {0}', list[0].name));
    return;
  }
  const name = D.cwd.length ? D.cwd[D.cwd.length - 1] : D.host;
  triggerDownload('/zip?' + list.map((e) => 'p=' + encodeURIComponent(keyOf(e))).join('&') + '&name=' + encodeURIComponent(name));
  toast(t('Downloading {0} as {1}.zip', tp(list.length, 'item'), name));
}

function pickFiles(folder) {
  const input = h('input', { type: 'file', multiple: true, hidden: true });
  if (folder) input.webkitdirectory = true;
  const dest = [...D.cwd];
  input.addEventListener('change', () => {
    const items = [...input.files].map((f) => ({ file: f, rel: (folder && f.webkitRelativePath) || f.name }));
    input.remove();
    if (items.length) refs.uploader.add(items, dest, pathLabel(dest));
  });
  input.addEventListener('cancel', () => input.remove());
  document.body.append(input);
  input.click();
}

async function newFolder() {
  const base = [...D.cwd];
  const name = await promptDialog({
    title: t('New folder'), label: t('Folder name'), value: t('New folder'), ok: t('Create'),
    onSubmit: async (v) => {
      if (v.includes('/')) return t('Name cannot contain “/”');
      const r = await api('/api/mkdir', { method: 'POST', body: { path: [...base, v].join('/') } });
      return r.ok ? null : errText(r);
    },
  });
  if (name) { toast(t('Folder “{0}” created', name)); refresh(); }
}

async function renameEntry(e) {
  const name = await promptDialog({
    title: t('Rename'), label: t('New name'), value: e.name, ok: t('Rename'), selectStem: e.type !== 'dir',
    onSubmit: async (v) => {
      if (v === e.name) return null;
      if (v.includes('/')) return t('Name cannot contain “/”');
      if (v.startsWith('.')) return t('Name cannot start with “.”');
      const r = await api('/api/mv', { method: 'POST', body: { src: keyOf(e), dst: [...e.segs.slice(0, -1), v].join('/'), rename: true } });
      return r.ok ? null : errText(r);
    },
  });
  if (name && name !== e.name) { toast(t('Renamed to “{0}”', name)); refresh(); }
}

async function deleteEntries(list) {
  const dirs = list.filter((e) => e.type === 'dir').length;
  const what = list.length === 1 ? quote(list[0].name) : tp(list.length, 'item');
  const ok = await confirmDialog({
    title: t('Delete {0}?', what),
    text: (dirs ? t('Folders are deleted together with everything inside. ') : '') + t('This cannot be undone. Public links to these files stop working.'),
    ok: t('Delete'), danger: true,
  });
  if (!ok) return;
  let done = 0;
  for (const e of list) {
    const r = await api('/api/rm', { method: 'POST', body: { path: keyOf(e), recursive: true } });
    if (r.ok) done++; else toast(`${e.name}: ${errText(r)}`, 'err');
  }
  if (done) toast(t('Deleted {0}', done === 1 && list.length === 1 ? what : tp(done, 'item')));
  refresh();
  loadStorage();
}

async function moveEntries(list) {
  let at = [...D.cwd];
  const sources = new Set(list.map(keyOf));
  const crumb = h('div', { class: 'picker-crumb' });
  const body = h('div', { class: 'picker' });
  let moveBtn = null;
  const parents = new Set(list.map((e) => e.segs.slice(0, -1).join('/')));

  async function load() {
    fill(crumb, 
      h('button', { class: 'linkish', type: 'button', text: '~', onclick: () => { at = []; load(); } }),
      at.map((s, i) => [h('span', { class: 'muted', text: '/' }), h('button', { class: 'linkish', type: 'button', text: s, onclick: () => { at = at.slice(0, i + 1); load(); } })]));
    fill(body, loading());
    const r = await api('/api/ls?path=' + qs(at));
    if (!r.ok) { fill(body, h('div', { class: 'field-err', text: errText(r) })); return; }
    const folders = r.data.entries.filter((e) => e.type === 'dir' && !sources.has([...at, e.name].join('/')));
    fill(body, 
      at.length ? h('button', { class: 'pick-item', type: 'button', onclick: () => { at = at.slice(0, -1); load(); } }, icon('arrow-up'), h('span', { text: '..' })) : null,
      folders.length ? folders.map((f) => h('button', { class: 'pick-item', type: 'button', onclick: () => { at = [...at, f.name]; load(); } }, icon('folder', 'k-folder'), h('span', { text: f.name }), icon('chevron', 'muted')))
        : h('div', { class: 'muted pick-empty', text: t('No subfolders here') }));
    if (moveBtn) moveBtn.disabled = parents.size === 1 && parents.has(at.join('/'));
  }

  const d = dialog({
    title: t('Move {0}', list.length === 1 ? quote(list[0].name) : tp(list.length, 'item')),
    body: [crumb, body],
    actions: [{ label: t('Cancel'), value: null }, {
      label: t('Move here'), primary: true, submit: true,
      run: async (close) => {
        let done = 0;
        for (const e of list) {
          const r = await api('/api/mv', { method: 'POST', body: { src: keyOf(e), dst: at.join('/') } });
          if (r.ok) done++; else toast(`${e.name}: ${errText(r)}`, 'err');
        }
        close(true);
        if (done) toast(t('Moved {0} to {1}', tp(done, 'item'), pathLabel(at)));
        refresh();
      },
    }],
  });
  moveBtn = d.form.querySelector('.btn.primary');
  load();
}

// =========================================================== share links
function linkBox(url) {
  const field = h('input', { class: 'field mono', type: 'text', readonly: true });
  field.value = url;
  field.addEventListener('focus', () => field.select());
  return h('div', { class: 'link-box' }, field,
    h('button', { class: 'btn primary', type: 'button', onclick: async () => toast(await copyText(url) ? t('Link copied') : t('Copy failed — select the text and copy it')) }, icon('copy'), t('Copy')));
}

function shareMeta(s) {
  const dl = s.max_downloads ? t('{0} of {1} downloads', s.downloads, s.max_downloads) : tp(s.downloads, 'download');
  const exhausted = s.max_downloads && s.downloads >= s.max_downloads;
  const expired = s.expires && s.expires * 1000 < Date.now();
  return { text: `${dl} · ${s.expires ? t('expires {0}', fmtIn(s.expires)) : t('never expires')}`, dead: exhausted || expired };
}

async function shareDialog(entry) {
  const expSel = selectField([['3600', t('1 hour')], ['86400', t('1 day')], ['604800', t('7 days')], ['2592000', t('30 days')], ['', t('Never')]], store.get('shareExp', '604800'));
  const maxSel = selectField([['', t('Unlimited')], ['1', t('1 — one-time link')], ['5', '5'], ['10', '10'], ['100', '100']], '');
  const created = h('div', { class: 'share-new' });
  const listEl = h('div', { class: 'share-list' });
  const createBtn = h('button', { class: 'btn primary', type: 'button', onclick: safe(create) }, icon('link'), t('Create link'));

  dialog({
    title: t('Share “{0}”', entry.name),
    wide: true,
    body: [
      h('p', { class: 'muted', text: entry.type === 'dir'
        ? t('Anyone with the link can download this folder as a .zip — no account or password needed.')
        : t('Anyone with the link can download this file — no account or password needed.') }),
      h('div', { class: 'share-form' },
        h('label', { class: 'lbl' }, h('span', { text: t('Link expires') }), expSel),
        h('label', { class: 'lbl' }, h('span', { text: t('Download limit') }), maxSel),
        createBtn),
      created,
      h('div', { class: 'sub-title', text: t('Links to this item') }),
      listEl,
    ],
    actions: [{ label: t('Done'), primary: true, value: true }],
    onClose: () => {
      // обновить значки ссылок, только если мы всё ещё на списке файлов
      const isList = () => ['files', 'search'].includes(refs.content.dataset.view) && ['files', 'search'].includes(D.view);
      if (isList()) safe(loadShares)().then(() => { if (isList()) renderEntries(); });
    },
  });
  await refreshList();

  async function create() {
    createBtn.disabled = true;
    store.set('shareExp', expSel.value);
    const r = await api('/api/shares', {
      method: 'POST',
      body: { path: keyOf(entry), expires_in: expSel.value ? +expSel.value : null, max_downloads: maxSel.value ? +maxSel.value : null },
    });
    createBtn.disabled = false;
    if (!r.ok) { toast(errText(r), 'err'); return; }
    const url = `${location.origin}/s/${r.data.token}`;
    fill(created, h('div', { class: 'sub-title ok', text: t('New link — send it to anyone:') }), linkBox(url));
    toast(await copyText(url) ? t('Link created and copied') : t('Link created'));
    await refreshList();
  }

  async function refreshList() {
    const r = await api('/api/shares?path=' + qs(entry.segs));
    if (!r.ok) { fill(listEl, h('div', { class: 'field-err', text: errText(r) })); return; }
    if (!r.data.shares.length) { fill(listEl, h('div', { class: 'muted', text: t('No links yet.') })); return; }
    fill(listEl, ...r.data.shares.map((s) => {
      const url = `${location.origin}/s/${s.token}`;
      const meta = shareMeta(s);
      return h('div', { class: `share-item${meta.dead ? ' dead' : ''}` },
        h('div', { class: 'share-info' }, h('span', { class: 'mono share-url', text: url }), h('span', { class: 'muted small', text: meta.text })),
        iconBtn('copy', t('Copy link'), async () => toast(await copyText(url) ? t('Link copied') : t('Copy failed'))),
        iconBtn('trash', t('Disable link'), safe(async () => {
          const rr = await api(`/api/shares/${encodeURIComponent(s.token)}`, { method: 'DELETE' });
          if (!rr.ok) { toast(errText(rr), 'err'); return; }
          toast(t('Link disabled'));
          await refreshList();
        }), 'danger'));
    }));
  }
}

// ============================================================== preview
function openPreview(entry) {
  const files = sortedEntries().filter((e) => e.type !== 'dir' && previewKind(e.name));
  let i = Math.max(0, files.findIndex((e) => keyOf(e) === keyOf(entry)));
  const stage = h('div', { class: 'pv-stage' });
  const nameEl = h('span', { class: 'pv-name' });
  const kindEl = h('span');
  const prev = iconBtn('chevron-left', t('Previous'), () => show(i - 1), 'pv-nav pv-prev');
  const next = iconBtn('chevron', t('Next'), () => show(i + 1), 'pv-nav pv-next');
  const close = () => { wrap.remove(); D.preview = null; document.removeEventListener('keydown', onKeyPv, true); };

  const wrap = h('div', { class: 'pv', role: 'dialog', 'aria-modal': 'true' },
    h('div', { class: 'pv-top' }, kindEl, nameEl, h('span', { class: 'pv-fill' }),
      iconBtn('download', t('Download'), () => downloadEntries([files[i]])),
      can('s') ? iconBtn('link', t('Share link'), () => { close(); safe(shareDialog)(files[i]); }) : null,
      iconBtn('external', t('Open in new tab'), () => window.open(dlUrl(files[i].segs, true), '_blank', 'noopener')),
      iconBtn('close', t('Close'), close)),
    h('div', { class: 'pv-main' }, prev, stage, next));
  function show(idx) {
    if (idx < 0 || idx >= files.length) return;
    i = idx;
    const e = files[i];
    nameEl.textContent = e.name;
    fill(kindEl, icon(kindOf(e), 'k-' + kindOf(e)));
    prev.disabled = i === 0;
    next.disabled = i === files.length - 1;
    const src = dlUrl(e.segs, true);
    const pk = previewKind(e.name);
    let node;
    if (pk === 'image') node = h('img', { src, alt: e.name });
    else if (pk === 'video') node = h('video', { src, controls: true, autoplay: true, playsinline: true });
    else if (pk === 'audio') node = h('div', { class: 'pv-audio' }, icon('audio', 'k-audio huge'), h('audio', { src, controls: true, autoplay: true }));
    else if (pk === 'pdf') node = h('iframe', { src, title: e.name });
    else {
      node = h('pre', { class: 'pv-text', text: t('Loading…') });
      api('/api/cat?path=' + qs(e.segs)).then((r) => { node.textContent = r.ok ? r.data.text : errText(r); }).catch(() => {});
    }
    fill(stage, node);
  }
  function onKeyPv(ev) {
    if (ev.key === 'Escape') { ev.preventDefault(); close(); }
    else if (ev.key === 'ArrowLeft') show(i - 1);
    else if (ev.key === 'ArrowRight') show(i + 1);
  }
  document.addEventListener('keydown', onKeyPv, true);
  wrap.addEventListener('click', (ev) => { if (ev.target === wrap || ev.target === stage) close(); });
  document.body.append(wrap);
  D.preview = { close };
  show(i);
}

// =========================================================== links page
async function renderLinks() {
  refs.bar.className = 'bar';
  fill(refs.bar, h('div', { class: 'bar-title' }, icon('link'), h('span', { text: t('Shared links') })),
    h('div', { class: 'bar-actions' },
      isAdmin() ? h('button', { class: 'btn', type: 'button', onclick: safe(newTransferDialog) }, icon('send'), h('span', { class: 'btn-label', text: t('New transfer') })) : null,
      iconBtn('refresh', t('Refresh'), () => safe(renderLinks)())));
  refs.content.dataset.view = 'links';
  fill(refs.content, loading());
  document.title = t('Shared links — {0}', D.host);
  const [r, tr] = await Promise.all([api('/api/shares'), isAdmin() ? api('/api/transfers') : null]);
  if (!r.ok) { fill(refs.content, empty('link', t('Cannot load links'), errText(r))); return; }
  const transfers = tr ? transfersSection(tr) : null;
  const shares = r.data.shares;
  const intro = h('p', { class: 'page-intro muted', text: t('Anyone with one of these links can download the file without logging in. Disable a link to revoke access.') });
  const linksTitle = transfers ? h('h2', { class: 'section-title', text: t('Download links') }) : null;
  if (!shares.length) {
    fill(refs.content, transfers, linksTitle, intro, empty('link', t('No shared links yet'), t('Select a file, then choose “Share link”.')));
    return;
  }
  const head = h('div', { class: 'tbl-row tbl-head' }, h('span', { text: t('File') }), h('span', { text: t('Link') }), h('span', { text: t('Downloads') }),
    h('span', { text: t('Expires') }), isAdmin() ? h('span', { text: t('Created by') }) : null, h('span'));
  const rows = shares.map((s) => {
    const url = `${location.origin}/s/${s.token}`;
    const kind = kindOf({ name: s.name, type: s.type });
    const meta = shareMeta(s);
    const folder = s.path != null ? s.path.split('/').filter(Boolean).slice(0, -1) : null;
    return h('div', { class: `tbl-row${meta.dead ? ' dead' : ''}${isAdmin() ? '' : ' no-owner'}` },
      h('span', { class: 'cell-file' }, icon(kind, 'k-' + kind),
        h('span', { class: 'nm-wrap' }, h('span', { class: 'nm', text: s.name }),
          folder ? h('a', { class: 'in-path', href: folderHash(folder), text: pathLabel(folder) }) : h('span', { class: 'in-path', text: t('outside your folder') }))),
      h('span', { class: 'mono small share-url', text: `/s/${s.token}` }),
      h('span', { text: s.max_downloads ? t('{0} of {1}', s.downloads, s.max_downloads) : String(s.downloads) }),
      h('span', { class: meta.dead ? 'c-err' : '', text: s.expires ? t('expires {0}', fmtIn(s.expires)) : t('never expires'), title: s.expires ? fmtDateTime(s.expires) : '' }),
      isAdmin() ? h('span', { class: 'muted', text: s.owner || '?' }) : null,
      h('span', { class: 'row-actions' },
        iconBtn('copy', t('Copy link'), async () => toast(await copyText(url) ? t('Link copied') : t('Copy failed'))),
        iconBtn('trash', t('Disable link'), safe(async () => {
          const ok = await confirmDialog({ title: t('Disable this link?'), text: t('Nobody will be able to download “{0}” with it anymore.', s.name), ok: t('Disable'), danger: true });
          if (!ok) return;
          const rr = await api(`/api/shares/${encodeURIComponent(s.token)}`, { method: 'DELETE' });
          if (!rr.ok) { toast(errText(rr), 'err'); return; }
          toast(t('Link disabled'));
          renderLinks();
        }), 'danger')));
  });
  fill(refs.content, transfers, linksTitle, intro, h('div', { class: `tbl links${isAdmin() ? '' : ' no-owner'}` }, head, rows));
}

// ========================================================== transfers
// «Передача»: человек без аккаунта отправляет файлы по ссылке /u/… и получает ссылку на скачивание /t/….
const TRANSFER_SIZES = [['1', t('{0} GB', 1)], ['5', t('{0} GB', 5)], ['20', t('{0} GB', 20)], ['', t('No limit')]];
const TRANSFER_DAYS = [['1', t('1 day')], ['7', t('7 days')], ['30', t('30 days')]];

function transfersSection(r) {
  const intro = h('p', { class: 'page-intro muted', text: t('A transfer link lets someone without an account send you files once. They get a download link to pass on; after the chosen number of days the link stops working and the files are deleted.') });
  const title = h('h2', { class: 'section-title', text: t('Transfers') });
  if (!r.ok) return [title, h('p', { class: 'page-intro field-err', text: errText(r) })];
  const list = r.data.transfers;
  if (!list.length) {
    return [title, intro, h('div', { class: 'section-empty' },
      h('button', { class: 'btn primary', type: 'button', onclick: safe(newTransferDialog) }, icon('send'), t('New transfer')))];
  }
  const head = h('div', { class: 'tbl-row tbl-head' }, h('span', { text: t('Transfer') }), h('span', { text: t('Status') }),
    h('span', { text: t('Downloads') }), h('span', { text: t('Deleted') }), h('span'));
  const rows = list.map((x) => {
    const done = x.state === 'done';
    const url = done ? `${location.origin}/t/${x.dl_token}` : `${location.origin}/u/${x.token}`;
    const name = x.label || t('Transfer #{0}', x.id);
    const folder = x.folder != null ? x.folder.split('/').filter(Boolean) : null;
    const status = done ? t('Received {0} · {1}', tp(x.files, 'file'), humanSize(x.bytes))
      : x.state === 'sending' ? t('Files are being sent…')
        : t('Waiting for files') + (x.max_bytes ? ' · ' + t('up to {0}', humanSize(x.max_bytes)) : '');
    const when = done ? x.delete_at : x.expires;
    return h('div', { class: 'tbl-row' },
      h('span', { class: 'cell-file' }, icon(done ? 'folder' : 'send', done ? 'k-folder' : ''),
        h('span', { class: 'nm-wrap' }, h('span', { class: 'nm', text: name }),
          folder && done ? h('a', { class: 'in-path', href: folderHash(folder), text: pathLabel(folder) })
            : h('span', { class: 'in-path mono', text: done ? `/t/${x.dl_token}` : `/u/${x.token}` }))),
      h('span', { class: done ? 'c-ok' : 'muted', text: status }),
      h('span', { text: done ? String(x.downloads) : '—' }),
      h('span', { text: fmtIn(when), title: fmtDateTime(when) }),
      h('span', { class: 'row-actions' },
        iconBtn('copy', done ? t('Copy download link') : t('Copy link for sending'), async () => toast(await copyText(url) ? t('Link copied') : t('Copy failed'))),
        iconBtn('trash', t('Delete transfer'), safe(async () => {
          const ok = await confirmDialog({
            title: t('Delete transfer “{0}”?', name),
            text: done ? t('The download link stops working and the received files are deleted.') : t('The link for sending stops working.'),
            ok: t('Delete'), danger: true,
          });
          if (!ok) return;
          const rr = await api(`/api/transfers/${x.id}`, { method: 'DELETE' });
          if (!rr.ok) { toast(errText(rr), 'err'); return; }
          toast(t('Transfer deleted'));
          renderLinks();
        }), 'danger')));
  });
  return [title, intro, h('div', { class: 'tbl transfers' }, head, rows)];
}

async function newTransferDialog() {
  const label = h('input', { class: 'field', maxlength: 60, placeholder: t('e.g. from Anna'), autocomplete: 'off' });
  const sizeSel = selectField(TRANSFER_SIZES, store.get('trSize', '1'));
  const daysSel = selectField(TRANSFER_DAYS, store.get('trDays', '7'));
  const result = h('div', { class: 'share-new' });
  let created = false;
  let busy = false;
  const d = dialog({
    title: t('New transfer'),
    wide: true,
    body: [
      h('p', { class: 'muted', text: t('The person opens the link, sends files once (no account needed) and gets a download link to pass on.') }),
      h('label', { class: 'lbl' }, h('span', { text: t('Label (optional)') }), label),
      h('div', { class: 'form-grid' },
        h('label', { class: 'lbl' }, h('span', { text: t('Size limit') }), sizeSel),
        h('label', { class: 'lbl' }, h('span', { text: t('Files are kept for') }), daysSel)),
      result,
    ],
    actions: [{ label: t('Cancel'), value: null }, {
      label: t('Create link'), primary: true, submit: true,
      run: async (close) => {
        if (created) { close(true); return; }
        if (busy) return;
        busy = true;
        store.set('trSize', sizeSel.value);
        store.set('trDays', daysSel.value);
        const r = await api('/api/transfers', {
          method: 'POST',
          body: { label: label.value, max_gb: sizeSel.value ? +sizeSel.value : null, days: +daysSel.value },
        });
        busy = false;
        if (!r.ok) { toast(errText(r), 'err'); return; }
        created = true;
        const url = `${location.origin}/u/${r.data.transfer.token}`;
        [label, sizeSel, daysSel].forEach((el) => { el.disabled = true; });
        fill(result, h('div', { class: 'sub-title ok', text: t('Link for sending — give it to the person:') }), linkBox(url),
          h('p', { class: 'muted small', text: t('Works once, until {0}.', fmtDateTime(r.data.transfer.expires)) }));
        const btns = d.form.querySelectorAll('.modal-actions .btn');
        btns[0].hidden = true;
        btns[1].textContent = t('Done');
        toast(await copyText(url) ? t('Link created and copied') : t('Link created'));
        if (refs.content.dataset.view === 'links') renderLinks();
      },
    }],
  });
  label.focus();
}

// =========================================================== users page
function permChips(perms, onToggle) {
  return h('span', { class: 'chips' }, PERMS.map(([c, label, desc]) => {
    const on = perms.includes(c) || perms.includes('a');
    return h('button', {
      class: `chip${on ? ' on' : ''}${c === 'a' ? ' admin' : ''}`, type: 'button', title: desc, 'aria-pressed': String(on),
      onclick: onToggle ? () => onToggle(c, on) : null, disabled: !onToggle,
    }, on ? icon('check') : null, label);
  }));
}

function nextPerms(perms, c, on) {
  let set = new Set(perms.includes('a') ? ['r', 'w', 'd', 's', 'a'] : perms.split('').filter((x) => x !== '-'));
  if (on) {
    set.delete(c);
    if (c === 'a') set = new Set(['r', 'w', 'd', 's']);
    if (c === 'r') set.delete('s');      // ссылки без права скачивания не имеют смысла
  } else {
    set.add(c);
    if (c === 's') set.add('r');
  }
  if (c !== 'a' && on) set.delete('a');
  return [...set].join('');
}

async function renderUsers() {
  refs.bar.className = 'bar';
  fill(refs.bar, h('div', { class: 'bar-title' }, icon('users'), h('span', { text: t('Users') })),
    h('div', { class: 'bar-actions' }, btn('plus', t('Add user'), safe(addUserDialog), 'primary')));
  refs.content.dataset.view = 'users';
  fill(refs.content, loading());
  document.title = t('Users — {0}', D.host);
  const r = await api('/api/users');
  if (!r.ok) { fill(refs.content, empty('users', t('Cannot load users'), errText(r))); return; }
  const head = h('div', { class: 'tbl-row tbl-head' }, h('span', { text: t('User') }), h('span', { text: t('Permissions') }),
    h('span', { text: t('Folder') }), h('span', { text: t('Last login') }), h('span'));
  const rows = r.data.users.map((u) => {
    const me = u.name === D.user;
    return h('div', { class: 'tbl-row' },
      h('span', { class: 'cell-user' }, h('span', { class: 'avatar', text: u.name.slice(0, 1).toUpperCase() }),
        h('span', { class: 'nm-wrap' }, h('span', { class: 'nm', text: u.name }),
          me || u.telegram || u.totp ? h('span', { class: 'user-meta' },
            me ? h('span', { text: t('you') }) : null,
            u.totp ? h('span', { class: 'tfa-mark', title: t('Signs in with a code from an authenticator app') }, icon('shield'), t('2FA')) : null,
            u.telegram ? h('span', { class: 'tg-mark', title: t('Telegram linked') }, icon('send'), u.telegram) : null) : null)),
      permChips(u.perms, safe(async (c, on) => {
        const perms = nextPerms(u.perms, c, on);
        const rr = await api(`/api/users/${encodeURIComponent(u.name)}`, { method: 'PATCH', body: { perms } });
        if (!rr.ok) { toast(errText(rr), 'err'); return; }
        toast(`${u.name}: ${rr.data.user.perms.includes('a') ? t('administrator') : permWords(rr.data.user.perms)}`);
        if (me) { D.perms = rr.data.user.perms; }
        renderUsers();
      })),
      h('button', { class: 'linkish folder-btn', type: 'button', title: t('Change folder'), onclick: safe(() => folderDialog(u)) },
        icon('folder', 'k-folder'), h('span', { text: '/' + u.home })),
      h('span', { class: 'muted small', text: u.last_login ? `${fmtDateTime(u.last_login)}${u.last_ip ? ' · ' + u.last_ip : ''}` : t('never') }),
      h('span', { class: 'row-actions' },
        iconBtn('key', t('Set password'), safe(() => setPasswordDialog(u))),
        u.totp && !me ? iconBtn('shield', t('Reset two-factor authentication'), safe(async () => {
          const ok = await confirmDialog({
            title: t('Reset two-factor authentication for “{0}”?', u.name),
            text: u.perms.includes('a')
              ? t('For a lost phone. The administrator will set up the app again at the next sign-in.')
              : t('For a lost phone. The user will sign in with the password only and can turn the code on again in the account menu.'),
            ok: t('Reset'), danger: true,
          });
          if (!ok) return;
          const rr = await api(`/api/users/${encodeURIComponent(u.name)}/2fa`, { method: 'DELETE' });
          if (!rr.ok) { toast(errText(rr), 'err'); return; }
          toast(t('{0}: two-factor authentication reset', u.name));
          renderUsers();
        })) : null,
        me ? null : iconBtn('trash', t('Delete user'), safe(async () => {
          const ok = await confirmDialog({ title: t('Delete user “{0}”?', u.name), text: t('Their files stay. Their public links stop working.'), ok: t('Delete'), danger: true });
          if (!ok) return;
          const rr = await api(`/api/users/${encodeURIComponent(u.name)}`, { method: 'DELETE' });
          if (!rr.ok) { toast(errText(rr), 'err'); return; }
          toast(t('User {0} deleted', u.name));
          renderUsers();
        }), 'danger')));
  });
  fill(refs.content, 
    h('p', { class: 'page-intro muted', text: t('Click a permission to switch it on or off — changes apply immediately. “Folder” limits what the user can see.') }),
    h('div', { class: 'tbl users' }, head, rows));
}

function randomPassword() {
  const chars = 'abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789';
  const buf = new Uint32Array(16);
  crypto.getRandomValues(buf);
  return [...buf].map((n) => chars[n % chars.length]).join('');
}

function passwordField() {
  const inp = h('input', { class: 'field mono', type: 'text', autocomplete: 'new-password', spellcheck: 'false', minlength: '8' });
  return { inp, el: h('div', { class: 'with-btn' }, inp, h('button', { class: 'btn', type: 'button', title: t('Generate'), onclick: () => { inp.value = randomPassword(); inp.focus(); } }, icon('dice'), t('Generate'))) };
}

async function addUserDialog() {
  const name = h('input', { class: 'field', type: 'text', autocomplete: 'off', spellcheck: 'false', placeholder: t('e.g. anna') });
  const pw = passwordField();
  const folder = h('input', { class: 'field', type: 'text', autocomplete: 'off', spellcheck: 'false', placeholder: t('/  (all files)') });
  let perms = 'r';
  const chipsSlot = h('div');
  const drawChips = () => fill(chipsSlot, permChips(perms, (c, on) => { perms = nextPerms(perms, c, on); drawChips(); }));
  drawChips();
  const err = h('div', { class: 'field-err', role: 'alert' });
  dialog({
    title: t('Add user'),
    wide: true,
    body: [
      h('div', { class: 'form-grid' },
        h('label', { class: 'lbl' }, h('span', { text: t('User name') }), name),
        h('label', { class: 'lbl' }, h('span', { text: t('Password') }), pw.el)),
      h('div', { class: 'lbl' }, h('span', { text: t('Permissions') }), chipsSlot),
      h('div', { class: 'perm-help muted small' }, PERMS.map(([, l, d]) => h('div', {}, h('b', { text: l }), ` — ${d}`))),
      h('label', { class: 'lbl' }, h('span', { text: t('Folder (optional)') }), folder,
        h('span', { class: 'hint', text: t('Limit the user to one folder, e.g. “inbox” or “shared/anna”. It is created if missing.') })),
      err,
    ],
    actions: [{ label: t('Cancel'), value: null }, {
      label: t('Create user'), primary: true, submit: true,
      run: async (close) => {
        err.textContent = '';
        const body = { name: name.value.trim().toLowerCase(), password: pw.inp.value, perms, home: folder.value.trim() };
        if (!body.name) { err.textContent = t('Enter a user name'); return; }
        if (body.password.length < 8) { err.textContent = t('Password must be at least 8 characters'); return; }
        const r = await api('/api/users', { method: 'POST', body });
        if (!r.ok) { err.textContent = errText(r); return; }
        close(true);
        renderUsers();
        credentialsDialog(r.data.user.name, body.password);
      },
    }],
  });
}

function credentialsDialog(user, password) {
  const text = t('{0}\nlogin: {1}\npassword: {2}', location.origin, user, password);
  dialog({
    title: t('User {0} created', user),
    body: [h('p', { class: 'muted', text: t('Send these details to the person (the password is not shown again):') }),
      h('pre', { class: 'creds', text })],
    actions: [{ label: t('Copy'), run: async () => toast(await copyText(text) ? t('Copied') : t('Copy failed')) }, { label: t('Done'), primary: true, value: true }],
  });
}

async function setPasswordDialog(u) {
  const pw = passwordField();
  const err = h('div', { class: 'field-err', role: 'alert' });
  dialog({
    title: t('New password for {0}', u.name),
    body: [h('label', { class: 'lbl' }, h('span', { text: t('New password') }), pw.el),
      h('p', { class: 'hint', text: u.name === D.user ? '' : t('The user will be logged out everywhere.') }), err],
    actions: [{ label: t('Cancel'), value: null }, {
      label: t('Set password'), primary: true, submit: true,
      run: async (close) => {
        if (pw.inp.value.length < 8) { err.textContent = t('At least 8 characters'); return; }
        const r = await api(`/api/users/${encodeURIComponent(u.name)}`, { method: 'PATCH', body: { password: pw.inp.value } });
        if (!r.ok) { err.textContent = errText(r); return; }
        close(true);
        if (u.name !== D.user) credentialsDialog(u.name, pw.inp.value); else toast(t('Password changed'));
      },
    }],
  });
}

async function folderDialog(u) {
  const v = await promptDialog({
    title: t('Folder for {0}', u.name), label: t('Folder (empty or “/” — all files)'), value: '/' + u.home, ok: t('Save'),
    hint: t('The user will only see this folder. It is created if missing.'),
    onSubmit: async (val) => {
      const r = await api(`/api/users/${encodeURIComponent(u.name)}`, { method: 'PATCH', body: { home: val } });
      return r.ok ? null : errText(r);
    },
  });
  if (v != null) { toast(t('{0}: folder updated', u.name)); renderUsers(); }
}

async function changeOwnPassword() {
  const cur = h('input', { class: 'field', type: 'password', autocomplete: 'current-password' });
  const n1 = h('input', { class: 'field', type: 'password', autocomplete: 'new-password' });
  const n2 = h('input', { class: 'field', type: 'password', autocomplete: 'new-password' });
  const err = h('div', { class: 'field-err', role: 'alert' });
  dialog({
    title: t('Change password'),
    body: [h('label', { class: 'lbl' }, h('span', { text: t('Current password') }), cur),
      h('label', { class: 'lbl' }, h('span', { text: t('New password') }), n1),
      h('label', { class: 'lbl' }, h('span', { text: t('Repeat new password') }), n2), err],
    actions: [{ label: t('Cancel'), value: null }, {
      label: t('Change'), primary: true, submit: true,
      run: async (close) => {
        if (n1.value.length < 8) { err.textContent = t('At least 8 characters'); return; }
        if (n1.value !== n2.value) { err.textContent = t('Passwords do not match'); return; }
        const r = await api('/api/passwd', { method: 'POST', body: { current: cur.value, new: n1.value } });
        if (!r.ok) { err.textContent = errText(r); return; }
        close(true);
        toast(t('Password changed'));
      },
    }],
  });
}

// ============================================ two-factor authentication
// Вход по коду из приложения-аутентификатора. Администраторам он обязателен (настраивается
// при входе), остальным — по желанию. Все изменения подтверждаются паролем.
async function twoFactorDialog() {
  const first = await api('/api/2fa');
  if (!first.ok) { toast(errText(first), 'err'); return; }
  let st = first.data;
  const body = h('div', { class: 'enc-body tfa' });
  dialog({ title: t('Two-factor authentication'), wide: true, autofocus: false, body, actions: [{ label: t('Close'), value: null }] });
  const focusLater = (el) => requestAnimationFrame(() => el.focus());

  /** Поле «Ваш пароль» с кнопкой; run(password) -> строка ошибки или null. */
  function passwordForm(label, run, cls = 'primary') {
    const err = h('div', { class: 'field-err', role: 'alert' });
    let busy = false;
    const go = safe(async () => {
      if (busy) return;
      if (!pw.value) { err.textContent = t('Enter your password'); pw.focus(); return; }
      busy = true;
      b.disabled = true;
      try {
        const problem = await run(pw.value);
        if (problem) { err.textContent = problem; pw.select(); }
      } finally { busy = false; b.disabled = false; }
    });
    const pw = h('input', {
      class: 'field', type: 'password', autocomplete: 'current-password',
      onkeydown: (ev) => { if (ev.key === 'Enter') { ev.preventDefault(); go(); } },
    });
    const b = h('button', { class: `btn ${cls}`, type: 'button', onclick: go }, label);
    focusLater(pw);
    return h('div', { class: 'enc-form' },
      h('label', { class: 'lbl' }, h('span', { text: t('Your password') }), h('div', { class: 'with-btn' }, pw, b)), err);
  }
  const back = () => h('button', { class: 'linkish tfa-back', type: 'button', onclick: statusView }, t('← Back'));

  function statusView() {
    if (!st.on) {
      fill(body,
        h('p', { class: 'muted', text: t('Besides the password, signing in will ask for a 6-digit code from an authenticator app on your phone. A stolen password alone is then not enough.') }),
        passwordForm(t('Set up'), startSetup));
      return;
    }
    fill(body,
      h('div', { class: 'enc-status' }, icon('check'), h('span', { text: t('On: signing in asks for your password and a code from the authenticator app.') })),
      h('dl', { class: 'kv' }, h('dt', { text: t('Recovery codes left') }), h('dd', { text: t('{0} of {1}', st.codes_left, 10) })),
      st.codes_left <= 3 ? h('div', { class: 'enc-warn' }, icon('shield'), h('span', { text: t('Few recovery codes are left. Make new ones.') })) : null,
      st.required ? h('p', { class: 'hint' }, tn('Required for administrators. If both the phone and the recovery codes are lost, it is reset on the server: {0}',
        h('code', { text: `python3 vaultctl.py 2fa-off ${D.user}` }))) : null,
      h('div', { class: 'tg-actions' },
        btn('key', t('New recovery codes'), () => confirmView(t('New recovery codes'), t('You get 10 new recovery codes. The old ones stop working.'), t('Make new codes'), newCodes)),
        btn('refresh', t('Move to a new phone'), () => confirmView(t('Move to a new phone'), t('Add the account to the app on the new phone. The code from the old phone works until the new one is confirmed.'), t('Continue'), startSetup)),
        st.required ? null : btn('close', t('Turn off'), () => confirmView(t('Turn off two-factor authentication'), t('Signing in will ask only for the password. Recovery codes stop working.'), t('Turn off'), turnOff, 'danger-solid'), 'danger')));
  }

  function confirmView(title, text, label, run, cls = 'primary') {
    fill(body, back(), h('div', { class: 'sub-title', text: title }), h('p', { class: 'muted', text }), passwordForm(label, run, cls));
  }

  async function startSetup(password) {
    const r = await api('/api/2fa/setup', { method: 'POST', body: { password } });
    if (!r.ok) return errText(r);
    setupView(r.data);
    return null;
  }

  function setupView(info) {
    const code = h('input', {
      class: 'field mono tfa-code', type: 'text', inputmode: 'numeric', autocomplete: 'one-time-code', maxlength: '7', placeholder: '123456',
      onkeydown: (ev) => { if (ev.key === 'Enter') { ev.preventDefault(); confirm(); } },
    });
    const err = h('div', { class: 'field-err', role: 'alert' });
    let busy = false;
    const confirm = safe(async () => {
      if (busy) return;
      if (!/^\d{6}$/.test(code.value.replace(/\s/g, ''))) { err.textContent = t('Enter the 6-digit code from the app'); code.focus(); return; }
      busy = true;
      ok.disabled = true;
      try {
        const r = await api('/api/2fa/enable', { method: 'POST', body: { code: code.value } });
        if (!r.ok) {
          if (r.data.code === 'expired') { toast(errText(r), 'err'); statusView(); return; }
          err.textContent = errText(r);
          code.select();
          return;
        }
        st = { ...st, on: true, codes_left: r.data.codes.length };
        codesView(r.data.codes, t('Two-factor authentication is on.'));
      } finally { busy = false; ok.disabled = false; }
    });
    const ok = h('button', { class: 'btn primary', type: 'button', onclick: confirm }, t('Confirm'));
    fill(body, back(),
      h('ol', { class: 'tfa-steps' },
        h('li', {}, t('Install an authenticator app on your phone: Google Authenticator, Microsoft Authenticator, Aegis, 2FAS or any other.')),
        h('li', {}, t('In the app, add an account and scan this QR code:'),
          h('div', { class: 'tfa-qr' },
            info.qr ? h('div', { class: 'qr-box' }, qrSvg(info.qr, t('QR code for the authenticator app'))) : null,
            h('div', { class: 'tfa-key' },
              h('span', { class: 'muted', text: info.qr ? t('Cannot scan? Enter this key in the app:') : t('Enter this key in the app:') }),
              h('code', { text: keyGroups(info.secret) }),
              h('div', { class: 'tg-actions' },
                h('button', { class: 'btn sm', type: 'button', onclick: safe(async () => { if (await copyText(info.secret)) toast(t('Copied')); }) }, icon('copy'), t('Copy key')),
                coarse ? h('a', { class: 'btn sm', href: info.uri }, icon('external'), t('Open in the app')) : null)))),
        h('li', {}, t('Enter the 6-digit code that the app shows for {0}:', `${info.issuer}: ${info.account}`),
          h('div', { class: 'with-btn tfa-confirm' }, code, ok), err)));
    if (!coarse) focusLater(code);
  }

  function codesView(codes, title) {
    const text = recoveryText(codes, D.user, D.host);
    const name = `vault-recovery-${D.user}.txt`;
    fill(body,
      h('div', { class: 'enc-saved' }, icon('check'), h('span', { text: title })),
      h('p', { class: 'muted', text: t('Recovery codes. If you lose your phone, each of them works once instead of the code from the app:') }),
      h('pre', { class: 'creds tfa-codes', text: codes.join('\n') }),
      h('div', { class: 'tg-actions' },
        h('button', { class: 'btn', type: 'button', onclick: safe(async () => { if (await copyText(text)) toast(t('Copied')); }) }, icon('copy'), t('Copy')),
        h('button', { class: 'btn', type: 'button', onclick: () => saveText(text, name) }, icon('download'), t('Download'))),
      h('div', { class: 'enc-warn' }, icon('shield'), h('span', { text: t('Save them now in a password manager or on paper: they are shown only once.') })),
      h('button', { class: 'linkish tfa-back', type: 'button', onclick: statusView }, t('Done')));
  }

  async function newCodes(password) {
    const r = await api('/api/2fa/codes', { method: 'POST', body: { password } });
    if (!r.ok) return errText(r);
    st = { ...st, codes_left: r.data.codes.length };
    codesView(r.data.codes, t('New recovery codes are ready. The old ones no longer work.'));
    return null;
  }

  async function turnOff(password) {
    const r = await api('/api/2fa/disable', { method: 'POST', body: { password } });
    if (!r.ok) return errText(r);
    st = { ...st, on: false, codes_left: 0 };
    toast(t('Two-factor authentication is off'));
    statusView();
    return null;
  }

  statusView();
}

// ========================================================= Telegram bot
async function telegramDialog() {
  const first = await api('/api/telegram');
  if (!first.ok) { toast(errText(first), 'err'); return; }
  const body = h('div', { class: 'tg-body' });
  let timer = null;
  dialog({ title: t('Telegram bot'), body, actions: [{ label: t('Close'), value: null }], onClose: () => clearInterval(timer) });

  async function render(tg) {
    clearInterval(timer);
    if (!tg.bot) {
      fill(body, h('p', { class: 'muted', text: t('The Telegram bot is not set up on this server yet. The administrator can enable it by running ./install.sh on the server.') }));
      return;
    }
    const botLink = `https://t.me/${tg.bot}`;
    if (tg.linked) {
      fill(body,
        h('div', { class: 'tg-ok' }, icon('check'), h('span', {}, tg.tg_name
          ? tn('Connected as @{0} to {1}', tg.tg_name, h('b', { text: `@${tg.bot}` }))
          : tn('Connected to {0}', h('b', { text: `@${tg.bot}` })))),
        h('ul', { class: 'tg-help muted' },
          h('li', {}, tn('Send any file, photo or video to the bot — it is saved to {0}.', h('code', { text: `~/${tg.upload_dir}` }))),
          h('li', { text: t('/files in the bot — browse folders, download files, create share links.') }),
          h('li', { text: t('Type part of a file name to search.') })),
        h('div', { class: 'tg-actions' },
          h('a', { class: 'btn primary', href: botLink, target: '_blank', rel: 'noopener' }, icon('send'), t('Open the bot')),
          h('button', {
            class: 'btn danger', type: 'button',
            onclick: safe(async () => {
              const r = await api('/api/telegram/link', { method: 'DELETE' });
              if (!r.ok) { toast(errText(r), 'err'); return; }
              toast(t('Telegram disconnected'));
              render({ ...tg, linked: false, tg_name: null });
            }),
          }, t('Disconnect'))));
      return;
    }
    const r = await api('/api/telegram/link', { method: 'POST' });
    if (!r.ok) { fill(body, h('p', { class: 'field-err', text: errText(r) })); return; }
    const cmd = `/start ${r.data.code}`;
    fill(body,
      h('p', { class: 'muted', text: t('Upload files by sending them to the bot, browse and download them right in Telegram.') }),
      h('ol', { class: 'tg-steps' },
        h('li', {}, tn('Press {0} (on your phone or computer).', h('b', { text: t('Open Telegram') }))),
        h('li', {}, tn('In the bot, press {0} — your account gets connected.', h('b', { text: t('Start') })))),
      h('a', { class: 'btn primary tg-open', href: r.data.url, target: '_blank', rel: 'noopener' }, icon('send'), t('Open Telegram')),
      h('div', { class: 'hint' }, tn('Or send this message to {0}:', h('b', { text: `@${tg.bot}` }))),
      linkBox(cmd),
      h('div', { class: 'hint', text: t('The link works once and expires in 10 minutes. This window updates when the bot is connected.') }));
    timer = setInterval(async () => {
      try {
        const s = await api('/api/telegram');
        if (s.ok && s.data.linked) { toast(t('Telegram connected')); render(s.data); }
      } catch { clearInterval(timer); }
    }, 3000);
  }
  render(first.data);
}

// ============================================================ encryption
// Файлы на диске зашифрованы. Администратор видит состояние и сохраняет резервную копию ключа.

/** Полоса над списком файлов: ключ не сохранён или с ним беда. Только для администратора. */
function renderNotice() {
  const n = refs.notice;
  const enc = isAdmin() && D.me && D.me.encryption;
  const bad = enc && (enc.state === 'missing' || enc.state === 'mismatch');
  const show = enc && (bad || (enc.backup_needed && !D.noticeHidden));
  n.hidden = !show;
  n.classList.toggle('danger', !!bad);
  if (!show) { fill(n); return; }
  fill(n,
    icon('shield'),
    h('span', { class: 'notice-text', text: bad
      ? t('Problem with the encryption key: encrypted files cannot be opened.')
      : t('Save a backup of the encryption key. Without it the files cannot be recovered if the server data is lost.') }),
    h('button', { class: 'btn sm', type: 'button', onclick: safe(encryptionDialog) }, bad ? t('Details') : t('Save the key…')),
    bad ? null : h('button', {
      class: 'icon-btn sm', type: 'button', 'aria-label': t('Hide'), title: t('Hide'),
      onclick: () => { D.noticeHidden = true; renderNotice(); },
    }, icon('close')));
}

async function encryptionDialog() {
  const r = await api('/api/encryption');
  if (!r.ok) { toast(errText(r), 'err'); return; }
  const e = r.data;
  const sw = e.sweep;
  const working = e.state === 'ok' && e.encrypt_new;
  const STATUS = {
    ok: e.encrypt_new
      ? t('File contents are stored encrypted on the disk ({0}). File and folder names stay readable.', e.algorithm)
      : t('Encryption is turned off (VAULT_ENCRYPTION=off): new files are stored unencrypted. Files encrypted earlier still open as usual.'),
    off: t('Encryption is not set up: the storage is read-only, so the key could not be created.'),
    missing: t('The encryption key file is missing on the server. Encrypted files cannot be opened until the key is put back.'),
    mismatch: t('The key file on the server is not the key the files were encrypted with. Encrypted files cannot be opened.'),
  };
  const kv = (k, v) => [h('dt', { text: k }), h('dd', {}, v)];
  let progress;
  if (sw.last == null) progress = t('The first check runs a few seconds after the server starts.');
  else if (!sw.plain) progress = t('All files are encrypted.');
  else progress = t('Files copied to the server directly (for example, by scp) are encrypted automatically a couple of minutes after they appear.');
  const stats = h('dl', { class: 'kv' },
    kv(t('Key ID'), h('code', { text: e.key_id || '—' })),
    sw.last != null ? kv(t('Encrypted'), `${tp(sw.encrypted, 'file')} · ${humanSize(sw.encrypted_bytes)}`) : null,
    sw.last != null && sw.plain ? kv(t('Not encrypted yet'), `${tp(sw.plain, 'file')} · ${humanSize(sw.plain_bytes)}`) : null,
    sw.last != null ? kv(t('Last check'), sw.running ? t('in progress…') : fmtDateTime(sw.last)) : null);

  const errors = e.error_count ? h('div', { class: 'enc-errors' },
    h('div', { class: 'sub-title', text: t('Could not be encrypted: {0}', e.error_count) }),
    h('ul', {}, e.errors.map((x) => h('li', {}, h('code', { text: '/' + x.path }), h('span', { class: 'muted', text: ` — ${x.error}` })))),
    h('div', { class: 'hint', text: t('Usually it is the file owner or permissions. On the server: python3 vaultctl.py fixperms') })) : null;

  const keyPart = h('div', { class: 'enc-key' });
  if (e.state === 'ok') renderKeyForm();
  else if (e.state !== 'off') {
    fill(keyPart,
      h('div', { class: 'sub-title', text: t('How to fix') }),
      h('p', { class: 'muted', text: t('Put the key backup into the file data/vault.key on the server (permissions 600) and restart the site:') }),
      h('pre', { class: 'creds', text: 'chmod 600 data/vault.key\ndocker compose restart' }));
  }

  function renderKeyForm() {
    // не <form>: диалог сам является формой, а вложенные формы недопустимы
    const err = h('div', { class: 'field-err', role: 'alert' });
    let busy = false;
    const save = safe(async () => {
      if (busy) return;
      if (!pw.value) { err.textContent = t('Enter your password'); pw.focus(); return; }
      busy = true;
      btn.disabled = true;
      try {
        const res = await fetch('/api/encryption/key', {
          method: 'POST', credentials: 'same-origin', cache: 'no-store',
          headers: { 'X-Vault': '1', 'X-Lang': lang, 'Content-Type': 'application/json', Accept: 'text/plain, application/json' },
          body: JSON.stringify({ password: pw.value }),
        }).catch(() => { throw new Error(t('Connection to the server was lost')); });
        if (!res.ok) {
          let data = {};
          try { data = await res.json(); } catch { /* not json */ }
          if (res.status === 401) { triggerAuthLost(); return; }
          err.textContent = errText({ status: res.status, data });
          pw.select();
          return;
        }
        const text = await res.text();
        const cd = res.headers.get('Content-Disposition') || '';
        const name = (/filename="([^"]+)"/.exec(cd) || [])[1] || 'vault-key.txt';
        saveText(text, name);
        if (D.me.encryption) D.me.encryption.backup_needed = false;
        renderNotice();
        fill(keyPart,
          h('div', { class: 'enc-saved' }, icon('check'), h('span', {}, tn('Key saved as {0}', h('code', { text: name })))),
          h('p', { class: 'muted', text: t('Move this file to a password manager or a USB stick and delete it from the Downloads folder. Anyone with this key and a copy of the files can read them.') }),
          h('pre', { class: 'creds enc-keytext', text }),
          h('div', { class: 'tg-actions' },
            h('button', {
              class: 'btn', type: 'button',
              onclick: safe(async () => { await copyText(text); toast(t('Copied')); }),
            }, icon('copy'), t('Copy')),
            h('button', { class: 'btn', type: 'button', onclick: () => saveText(text, name) }, icon('download'), t('Download again'))));
      } finally {
        busy = false;
        btn.disabled = false;
      }
    });
    const pw = h('input', {
      class: 'field', type: 'password', autocomplete: 'current-password',
      onkeydown: (ev) => { if (ev.key === 'Enter') { ev.preventDefault(); save(); } },
    });
    const btn = h('button', { class: 'btn primary', type: 'button', onclick: save }, icon('download'), t('Download key'));
    const form = h('div', { class: 'enc-form' },
      h('label', { class: 'lbl' }, h('span', { text: t('Your password') }), h('div', { class: 'with-btn' }, pw, btn)), err);
    fill(keyPart,
      h('div', { class: 'sub-title', text: t('Key backup') }),
      h('p', { class: 'muted', text: t('Keep a copy of the key outside this server, in a password manager or on a USB stick. If the server data folder is lost or damaged, the files can only be recovered with this key.') }),
      e.key_saved
        ? h('div', { class: 'hint', text: t('A backup was last downloaded {0}.', fmtDateTime(e.key_saved)) })
        : h('div', { class: 'enc-warn' }, icon('shield'), h('span', { text: t('No backup of the key has been saved yet.') })),
      form);
  }

  dialog({
    title: t('Encryption'),
    wide: true,
    autofocus: false,   // не открывать клавиатуру на телефоне и не прокручивать мимо состояния
    body: h('div', { class: 'enc-body' },
      h('div', { class: `enc-status${working ? '' : ' bad'}` }, icon(working ? 'check' : 'shield'), h('span', { text: STATUS[e.state] || e.state })),
      e.state !== 'off' ? stats : null,
      working ? h('p', { class: 'hint', text: progress }) : null,
      errors, keyPart),
    actions: [{ label: t('Close'), value: null }],
  });
}

/** Отдать текст как файл (ключ скачивается через fetch, чтобы пароль не попал в адрес). */
function saveText(text, name) {
  const url = URL.createObjectURL(new Blob([text], { type: 'text/plain' }));
  const a = h('a', { href: url, download: name, hidden: true });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
}

// ============================================================== sessions
// Где выполнен вход. Чужой сеанс можно завершить сразу — его cookie перестаёт работать.
async function sessionsDialog() {
  const body = h('div', { class: 'enc-body' });
  const list = h('div', { class: 'share-list' });
  let endOthers = null;
  const d = dialog({
    title: t('Sessions'),
    wide: true,
    autofocus: false,
    body: [body],
    actions: [{ label: t('Close'), value: null }],
  });
  const actions = d.form.querySelector('.modal-actions');

  async function load() {
    const r = await api('/api/sessions');
    if (!r.ok) { fill(body, h('p', { class: 'field-err', text: errText(r) })); return; }
    const rows = r.data.sessions;
    const others = rows.filter((x) => !x.current).length;
    const now = Date.now() / 1000;
    fill(list, rows.map((x) => h('div', { class: 'share-item sess-item' + (x.current ? ' current' : '') },
      h('div', { class: 'share-info' },
        h('div', { class: 'sess-title' },
          h('b', { text: x.agent || t('Unknown device') }),
          x.current ? h('span', { class: 'badge', text: t('this device') }) : null),
        h('span', { class: 'muted', text: [
          x.ip || '',
          now - x.seen < 120 ? t('active now') : t('active {0}', fmtDateTime(x.seen)),
          t('signed in {0}', fmtDateTime(x.created)),
        ].filter(Boolean).join(' · ') })),
      x.current ? null : h('button', {
        class: 'btn danger sm', type: 'button',
        onclick: safe(async () => {
          const e = await api(`/api/sessions/${encodeURIComponent(x.id)}`, { method: 'DELETE' });
          if (!e.ok) { toast(errText(e), 'err'); return; }
          toast(t('Session ended'));
          load();
        }),
      }, t('End')))));
    fill(body,
      h('p', { class: 'muted', text: t('Devices where you are signed in. If you do not recognise one, end it and change your password.') }),
      list);
    if (endOthers) endOthers.remove();
    endOthers = others ? h('button', {
      class: 'btn danger', type: 'button',
      onclick: safe(async () => {
        const e = await api('/api/sessions/end-others', { method: 'POST' });
        if (!e.ok) { toast(errText(e), 'err'); return; }
        toast(t('Ended {0}', tp(e.data.ended, 'session')));
        load();
      }),
    }, t('End all other sessions')) : null;
    if (endOthers) actions.prepend(endOthers);
  }
  await load();
}

// ================================================================ update
// Кнопка «Обновить с GitHub». Сайт только оставляет запрос, а проверяет и обновляет
// помощник на сервере (deploy/update_helper.py). Во время обновления сайт перезапускается.
const UPDATE_ERRORS = {
  fetch_failed: 'Could not reach GitHub. Check the internet connection of the server (and the deploy key, if the repository is private).',
  no_upstream: 'The copy on the server is not linked to a GitHub branch.',
  diverged: 'The server has its own commits that are not on GitHub. Update it by hand on the server.',
  local_changes: 'Project files were changed on the server by hand. Undo the changes (git status) or update by hand.',
  pull_failed: 'Could not download the new version.',
  build_failed: 'The new version was downloaded, but the build failed. The site keeps running the previous version. Details are in the log.',
  unsafe_owner: 'The project folder on the server must belong to root. Updating from the site works with the Docker installation.',
  internal: 'The update helper failed. Details are in the log.',
};

async function updateDialog() {
  const body = h('div', { class: 'enc-body upd-body' });
  let timer = null;
  let closed = false;
  let restarting = false;
  let sawUpdating = false;
  dialog({
    title: t('Updates'), wide: true, autofocus: false, body,
    actions: [{ label: t('Close'), value: null }],
    onClose: () => { closed = true; clearTimeout(timer); },
  });
  const again = (ms = 2000) => { clearTimeout(timer); if (!closed) timer = setTimeout(load, ms); };

  async function request(action) {
    const r = await api(`/api/update/${action}`, { method: 'POST' });
    if (!r.ok) { toast(errText(r), 'err'); return; }
    load();
  }

  async function load() {
    let r = null;
    try { r = await api('/api/update'); } catch (e) { if (e instanceof AuthLost) return; }
    if (closed) return;
    if (!r || r.status === 502 || r.status === 503 || r.status === 504) {
      // сайт перезапускается после обновления — ждём, пока он вернётся
      if (sawUpdating || restarting) {
        restarting = true;
        fill(body, h('div', { class: 'enc-status' }, icon('refresh', 'spin'), h('span', { text: t('Restarting the site… This page will update when it is back.') })));
        again(3000);
      } else {
        fill(body, h('p', { class: 'field-err', text: r ? errText(r) : t('Connection to the server was lost') }));
      }
      return;
    }
    if (!r.ok) { fill(body, h('p', { class: 'field-err', text: errText(r) })); return; }
    render(r.data);
  }

  function render(data) {
    if (!data.available) {
      fill(body,
        h('p', { class: 'muted', text: t('Updating from the site is not set up on this server yet. Run ./install.sh on the server once more: it adds the update helper. Or update by hand:') }),
        h('pre', { class: 'creds', text: 'cd /opt/quickfiles\ngit pull\ndocker compose up -d --build' }));
      return;
    }
    const st = data.status || {};
    const cur = st.current || {};
    const busy = data.pending || st.state === 'checking' || st.state === 'updating';
    const recentDone = st.state === 'done' && Date.now() / 1000 - (st.finished || 0) < 900;
    if (st.state === 'updating') sawUpdating = true;
    const parts = [];
    parts.push(h('dl', { class: 'kv' },
      h('dt', { text: t('Version') }),
      h('dd', {}, cur.commit ? [h('code', { text: cur.commit.slice(0, 7) }), ` · ${fmtDateTime(cur.date)}`] : '—'),
      cur.subject ? [h('dt', { text: t('Latest change') }), h('dd', { text: cur.subject })] : null,
      st.branch ? [h('dt', { text: t('Branch') }), h('dd', {}, h('code', { text: st.branch }))] : null,
      st.checked ? [h('dt', { text: t('Last check') }), h('dd', { text: fmtDateTime(st.checked) })] : null));

    if (data.no_answer) {
      parts.push(h('div', { class: 'enc-status bad' }, icon('shield'), h('span', { text: t('The server did not pick up the request. Check the update helper on the server: systemctl status quickfiles-update.path') })));
    } else if (busy) {
      const text = st.state === 'updating'
        ? (st.step === 'build' ? t('Building and restarting the site… This usually takes 1–3 minutes.') : t('Downloading the new version…'))
        : (data.pending === 'run' ? t('Starting the update…') : t('Checking GitHub…'));
      parts.push(h('div', { class: 'enc-status' }, icon('refresh', 'spin'), h('span', { text })));
      if (st.state === 'updating' && st.log) parts.push(h('pre', { class: 'creds upd-log', text: st.log }));
    } else if (st.state === 'error') {
      parts.push(h('div', { class: 'enc-status bad' }, icon('shield'), h('span', { text: t(UPDATE_ERRORS[st.error] || UPDATE_ERRORS.internal) })));
      if (st.detail) parts.push(h('pre', { class: 'creds upd-log', text: st.detail }));
      if (st.log) parts.push(h('details', { class: 'upd-details' }, h('summary', { text: t('Log') }), h('pre', { class: 'creds upd-log', text: st.log })));
    } else if (recentDone) {
      parts.push(h('div', { class: 'enc-status' }, icon('check'), h('span', { text: t('Updated. Reload the page to use the new version.') })));
      parts.push(h('div', { class: 'tg-actions' }, h('button', { class: 'btn primary', type: 'button', onclick: () => location.reload() }, icon('refresh'), t('Reload the page'))));
    } else if (st.state === 'checked' && !st.behind && st.pending_deploy) {
      parts.push(h('div', { class: 'enc-status bad' }, icon('shield'), h('span', { text: t('The new version is downloaded, but the site still runs the previous one: the last build did not finish. Press “Update now” to build it again.') })));
    } else if ((st.state === 'checked' || st.state === 'uptodate') && !st.behind) {
      parts.push(h('div', { class: 'enc-status' }, icon('check'), h('span', { text: t('You have the latest version.') })));
    } else if (st.state === 'checked' && st.behind) {
      parts.push(h('div', { class: 'sub-title', text: t('New changes: {0}', st.behind) }));
      parts.push(h('ul', { class: 'upd-changes' }, (st.changes || []).map((c) => h('li', {},
        h('code', { text: c.commit }), h('span', { text: ` ${c.subject}` }), h('span', { class: 'muted', text: ` · ${fmtDate(c.date)}` })))));
      parts.push(h('p', { class: 'hint', text: t('During the update the site restarts and is unavailable for a minute or two. Uploads in progress will be interrupted.') }));
    }

    const buttons = [];
    if (!busy && !recentDone) {
      buttons.push(h('button', { class: 'btn', type: 'button', onclick: safe(() => request('check')) }, icon('refresh'), t('Check for updates')));
      if (st.state === 'checked' && (st.behind || st.pending_deploy)) {
        buttons.push(h('button', {
          class: 'btn primary', type: 'button',
          onclick: safe(async () => {
            const ok = await confirmDialog({
              title: t('Update now?'),
              text: t('The site restarts and is unavailable for a minute or two. Uploads in progress will be interrupted.'),
              ok: t('Update'),
            });
            if (ok) request('run');
          }),
        }, icon('download'), t('Update now')));
      }
    }
    if (buttons.length) parts.push(h('div', { class: 'tg-actions' }, buttons));
    fill(body, parts);
    if (busy || restarting) {
      restarting = false;
      again();
    }
  }
  await load();
}

async function logout() {
  if (refs.uploader.busy() && !confirm(t('Uploads are in progress. Cancel them and log out?'))) return;
  refs.uploader.cancelAll();
  await api('/api/logout', { method: 'POST' }).catch(() => {});
  history.replaceState(null, '', '#');
  callbacks.onLogout();
}

// ============================================================ keyboard
function onKey(e) {
  if (D.dialogs || D.preview) return;
  const target = e.target;
  const typing = target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.tagName === 'SELECT');
  if (e.key === 'Escape') { if (D.menu) closeMenu(); else if (D.selected.size) clearSelection(); return; }
  if (typing || D.menu) return;
  if (e.key === '/' ) { e.preventDefault(); refs.search.focus(); return; }
  if (D.view !== 'files' && D.view !== 'search') return;
  const sel = selectedEntries();
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'a') { e.preventDefault(); D.selected = new Set(D.order); updateSelection(); return; }
  if (e.key === 'Delete' && sel.length && can('d')) { e.preventDefault(); safe(deleteEntries)(sel); return; }
  if (e.key === 'F2' && sel.length === 1 && can('d')) { e.preventDefault(); safe(renameEntry)(sel[0]); return; }
  if (e.key === 'Enter' && sel.length === 1) { e.preventDefault(); openEntry(sel[0]); return; }
  if ((e.key === 'Backspace' || (e.altKey && e.key === 'ArrowUp')) && D.view === 'files' && D.cwd.length) {
    e.preventDefault();
    go(folderHash(D.cwd.slice(0, -1)));
  }
}

// ========================================================= drag & drop
let dragDepth = 0;
const hasFiles = (e) => e.dataTransfer && [...e.dataTransfer.types].includes('Files');
const dropAllowed = () => D.view === 'files' && can('w') && !D.dialogs && !D.preview;
function onDragEnter(e) {
  if (!hasFiles(e)) return;
  e.preventDefault();
  dragDepth++;
  if (dropAllowed()) {
    refs.drop.querySelector('.drop-text').textContent = t('Drop to upload to {0}', pathLabel(D.cwd));
    refs.drop.hidden = false;
  }
}
function onDragOver(e) {
  if (!hasFiles(e)) return;
  e.preventDefault();
  e.dataTransfer.dropEffect = dropAllowed() ? 'copy' : 'none';
}
function onDragLeave(e) {
  if (!hasFiles(e)) return;
  dragDepth = Math.max(0, dragDepth - 1);
  if (!dragDepth) refs.drop.hidden = true;
}
function onDrop(e) {
  if (!hasFiles(e)) return;
  e.preventDefault();
  dragDepth = 0;
  refs.drop.hidden = true;
  if (!dropAllowed()) {
    if (!can('w')) toast(t('Your account cannot upload files'), 'err');
    return;
  }
  const dest = [...D.cwd];
  collectDropped(e.dataTransfer).then((items) => {
    if (items.length) refs.uploader.add(items, dest, pathLabel(dest));
  }).catch((err) => toast(err.message, 'err'));
}
