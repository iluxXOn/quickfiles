// Файловый менеджер в духе Google Drive: папки, загрузка, ссылки, пользователи.
import {
  h, api, errText, qs, dlUrl, humanSize, fmtDate, fmtDateTime, fmtIn, kindOf, previewKind,
  copyText, plural, THEMES, applyTheme, getTheme, AuthLost,
} from './util.js';
import { icon } from './icons.js';
import { createUploader, collectDropped } from './upload.js';

const coarse = window.matchMedia('(pointer: coarse)').matches;
const PERMS = [
  ['r', 'Скачивание', 'смотреть и скачивать файлы'],
  ['w', 'Загрузка', 'загружать файлы и создавать папки'],
  ['d', 'Удаление', 'удалять, переименовывать, перемещать'],
  ['s', 'Ссылки', 'создавать публичные ссылки на скачивание'],
  ['a', 'Админ', 'всё + управление пользователями'],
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
  const on = (t, ev, fn, o = {}) => t.addEventListener(ev, fn, { ...o, signal: ctl.signal });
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
    type: 'search', placeholder: 'Поиск файлов', 'aria-label': 'Поиск файлов', autocomplete: 'off', spellcheck: 'false',
    oninput: onSearchInput,
    onkeydown: (e) => { if (e.key === 'Escape') { search.value = ''; onSearchInput(); search.blur(); } },
  });
  const top = h('header', { class: 'top' },
    h('button', { class: 'icon-btn only-mobile', type: 'button', 'aria-label': 'Меню', onclick: () => refs.app.classList.toggle('drawer-open') }, icon('menu')),
    h('a', { class: 'brand', href: '#/f/' }, h('span', { class: 'brand-mark', text: '>_' }), h('span', { class: 'brand-name', text: D.host }), h('span', { class: 'brand-cursor' })),
    h('label', { class: 'search' }, icon('search'), search),
    h('button', { class: 'user-btn', type: 'button', onclick: (e) => openAccountMenu(e.currentTarget) },
      h('span', { class: 'avatar', text: D.user.slice(0, 1).toUpperCase() }),
      h('span', { class: 'user-name', text: D.user }), icon('chevron-down')));

  const navItem = (view, ic, text, href) => h('a', { class: 'nav-item', href, 'data-view': view }, icon(ic), h('span', { text }));
  const nav = h('nav', { class: 'nav' },
    navItem('files', 'drive', 'Мои файлы', '#/f/'),
    can('s') ? navItem('links', 'link', 'Ссылки', '#/links') : null,
    isAdmin() ? navItem('users', 'users', 'Пользователи', '#/users') : null);
  const storage = h('div', { class: 'storage' });
  const side = h('aside', { class: 'side' },
    can('w') ? h('button', { class: 'new-btn', type: 'button', onclick: (e) => openNewMenu(e.currentTarget) }, icon('plus'), h('span', { text: 'Создать' })) : null,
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
  const main = h('main', { class: 'main' }, bar, content);
  const toasts = h('div', { class: 'toasts', 'aria-live': 'polite' });
  refs.toasts = toasts;
  const uploader = createUploader({ toast, onFileDone: onUploadDone });
  const drop = h('div', { class: 'drop', hidden: true }, h('div', { class: 'drop-box' }, icon('upload'), h('div', { class: 'drop-text' })));
  const fab = can('w') ? h('button', { class: 'fab only-mobile', type: 'button', 'aria-label': 'Создать', onclick: (e) => openNewMenu(e.currentTarget, true) }, icon('plus')) : null;
  const scrim = h('div', { class: 'scrim', onclick: () => refs.app.classList.remove('drawer-open') });

  const app = document.getElementById('app');
  fill(app, top, side, main, scrim, uploader.el, fab, drop);
  document.body.append(toasts); // поверх диалогов
  refs = { app, top, side, nav, storage, bar, content, search, uploader, drop, toasts };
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
      h('div', { class: 'storage-label' }, icon('drive'), h('span', { text: 'Хранилище' })),
      h('div', { class: 'meter' + (pct > 90 ? ' full' : '') }, h('div', { class: 'meter-fill', style: { width: `${pct.toFixed(1)}%` } })),
      h('div', { class: 'storage-text', text: `Занято ${humanSize(used)} из ${humanSize(total)}` }));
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
    fill(refs.content, empty('folder', 'Не удалось открыть файлы', errText(r)));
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
  if (!r.ok) { fill(refs.content, empty('search', 'Поиск не удался', errText(r))); return; }
  D.entries = r.data.entries.map((e) => ({ ...e, segs: e.path.split('/') }));
  D.truncated = r.data.truncated;
  document.title = `Поиск: ${D.query} — ${D.host}`;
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
const loading = () => h('div', { class: 'loading' }, h('span', { class: 'spinner' }), 'Загрузка…');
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
      fill(c, empty('search', `По запросу «${D.query}» ничего не найдено`, 'Попробуйте другую часть имени.'));
    } else {
      fill(c, empty('folder', 'Папка пуста',
        can('w') ? (coarse ? 'Нажмите +, чтобы загрузить файлы.' : 'Перетащите файлы сюда или нажмите «Загрузить».') : 'Здесь пока нет файлов.',
        can('w') ? h('button', { class: 'btn primary', type: 'button', onclick: () => pickFiles(false) }, icon('upload'), 'Загрузить файлы') : null));
    }
    return;
  }
  const view = D.layout === 'grid' ? gridView(list) : listView(list);
  fill(c, view, D.truncated && D.view === 'search' ? h('div', { class: 'note', text: 'Слишком много результатов — уточните запрос.' }) : null);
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
      type: 'checkbox', checked: all, 'aria-label': 'Выбрать все',
      onclick: () => { if (all) clearSelection(); else { D.selected = new Set(list.map(keyOf)); updateSelection(); } },
    })),
    sortHead('Имя', 'name', 'c-name'), sortHead('Размер', 'size', 'c-size'), sortHead('Изменён', 'mtime', 'c-date'),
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
      h('span', { class: 'meta-m', text: `${e.type === 'dir' ? 'Папка' : humanSize(e.size)} · ${fmtDate(e.mtime)}` })),
    D.sharedPaths.has(keyOf(e)) ? h('span', { class: 'shared-mark', title: 'Есть публичная ссылка' }, icon('link')) : null);
}

function rowView(e) {
  const key = keyOf(e);
  const sel = D.selected.has(key);
  const quick = [];
  if (!coarse) {
    if (can('r')) quick.push(h('button', { class: 'icon-btn sm', type: 'button', title: e.type === 'dir' ? 'Скачать .zip' : 'Скачать', onclick: () => downloadEntries([e]) }, icon('download')));
    if (can('s') && can('r')) quick.push(h('button', { class: 'icon-btn sm', type: 'button', title: 'Поделиться ссылкой', onclick: () => safe(shareDialog)(e) }, icon('link')));
  }
  quick.push(h('button', {
    class: 'icon-btn sm', type: 'button', title: 'Ещё',
    onclick: (ev) => { ev.stopPropagation(); if (!D.selected.has(key)) selectOnly(key); openMenu(actionItems(selectedEntries()), ev.currentTarget); },
  }, icon('more')));
  const row = h('div', { class: `row${sel ? ' sel' : ''}`, 'data-key': key, role: 'row' },
    h('span', { class: 'c-check' }, h('input', {
      type: 'checkbox', checked: sel, 'aria-label': `Выбрать ${e.name}`,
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
      h('div', { class: 'card-meta', text: e.type === 'dir' ? 'Папка' : `${humanSize(e.size)} · ${fmtDate(e.mtime)}` }),
      h('button', {
        class: 'icon-btn sm card-more', type: 'button', title: 'Ещё',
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
      iconBtn('close', 'Снять выделение', clearSelection),
      h('span', { class: 'sel-count', text: `Выбрано: ${sel.length}` }),
      h('div', { class: 'bar-actions' },
        can('r') ? btn('download', 'Скачать', () => downloadEntries(sel)) : null,
        one && can('s') && can('r') ? btn('link', 'Ссылка', () => safe(shareDialog)(one)) : null,
        one && can('d') ? btn('edit', 'Переименовать', () => safe(renameEntry)(one)) : null,
        can('d') ? btn('move', 'Переместить', () => safe(moveEntries)(sel)) : null,
        can('d') ? btn('trash', 'Удалить', () => safe(deleteEntries)(sel), 'danger') : null));
    return;
  }
  bar.className = 'bar';
  const layoutBtn = iconBtn(D.layout === 'grid' ? 'list' : 'grid', D.layout === 'grid' ? 'Списком' : 'Плиткой', () => {
    D.layout = D.layout === 'grid' ? 'list' : 'grid';
    store.set('layout', D.layout);
    renderBar();
    renderEntries();
  });
  if (D.view === 'search') {
    fill(bar, 
      h('div', { class: 'bar-title' }, icon('search'), h('span', { text: `Результаты по «${D.query}»` })),
      h('div', { class: 'bar-actions' }, layoutBtn));
    return;
  }
  const crumb = h('div', { class: 'crumb', title: pathLabel(D.cwd) },
    h('span', { class: 'p-user', text: `${D.user}@${D.host}` }), h('span', { text: ':' }),
    h('a', { class: 'p-path', href: '#/f/', text: '~' }),
    D.cwd.map((s, i) => [h('span', { class: 'p-path', text: '/' }), h('a', { class: 'p-path', href: folderHash(D.cwd.slice(0, i + 1)), text: s })]),
    h('span', { class: 'p-sign', text: isAdmin() ? '#' : '$' }), h('span', { class: 'cursor' }));
  fill(bar, 
    D.cwd.length ? iconBtn('arrow-up', 'На уровень выше', () => go(folderHash(D.cwd.slice(0, -1)))) : null,
    crumb,
    h('div', { class: 'bar-actions' },
      can('w') ? btn('folder-plus', 'Новая папка', () => safe(newFolder)(), 'hide-sm') : null,
      can('w') ? btn('upload', 'Загрузить', (e) => openMenu(uploadItems(), e.currentTarget), 'primary hide-sm') : null,
      layoutBtn,
      iconBtn('refresh', 'Обновить', refresh, 'hide-sm')));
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
    { icon: 'upload', label: 'Загрузить файлы', run: () => pickFiles(false) },
    { icon: 'folder-up', label: 'Загрузить папку', run: () => pickFiles(true) },
  ];
}
function newItems() {
  return [
    { icon: 'folder-plus', label: 'Новая папка', run: safe(newFolder) },
    '-',
    ...uploadItems(),
  ];
}
function openNewMenu(anchor, above = false) {
  openMenu(newItems(), above ? { x: anchor.getBoundingClientRect().right - 220, y: anchor.getBoundingClientRect().top - 150 } : anchor);
}

function actionItems(sel) {
  if (!sel.length) return [];
  const one = sel.length === 1 ? sel[0] : null;
  const pk = one && one.type !== 'dir' ? previewKind(one.name) : null;
  return [
    one && one.type === 'dir' ? { icon: 'folder', label: 'Открыть', run: () => openEntry(one) } : null,
    pk && can('r') ? { icon: 'eye', label: 'Просмотр', run: () => openPreview(one) } : null,
    can('r') ? { icon: 'download', label: one && one.type !== 'dir' ? 'Скачать' : 'Скачать .zip', run: () => downloadEntries(sel) } : null,
    one && can('s') && can('r') ? { icon: 'link', label: 'Поделиться ссылкой…', run: safe(() => shareDialog(one)) } : null,
    D.view === 'search' && one ? { icon: 'folder', label: 'Показать в папке', run: () => go(folderHash(one.segs.slice(0, -1))) } : null,
    can('d') ? '-' : null,
    one && can('d') ? { icon: 'edit', label: 'Переименовать…', hint: coarse ? '' : 'F2', run: safe(() => renameEntry(one)) } : null,
    can('d') ? { icon: 'move', label: 'Переместить…', run: safe(() => moveEntries(sel)) } : null,
    can('d') ? { icon: 'trash', label: 'Удалить', hint: coarse ? '' : 'Del', danger: true, run: safe(() => deleteEntries(sel)) } : null,
  ];
}

function openAccountMenu(anchor) {
  const theme = getTheme();
  openMenu([
    { header: [h('b', { text: D.user }), h('span', { class: 'muted', text: isAdmin() ? 'администратор' : permWords(D.perms) }), D.home ? h('span', { class: 'muted', text: `папка /${D.home}` }) : null] },
    '-',
    { icon: 'key', label: 'Сменить пароль', run: safe(changeOwnPassword) },
    { icon: 'send', label: 'Telegram-бот', run: safe(telegramDialog) },
    ...THEMES.map((t) => ({ icon: t === theme ? 'check' : 'palette', checked: t === theme, label: `Тема: ${THEME_NAMES[t] || t}`, run: () => applyTheme(t) })),
    '-',
    { icon: 'logout', label: 'Выйти', run: safe(logout) },
  ], anchor);
}

const THEME_NAMES = { default: 'обычная', matrix: 'матрица', amber: 'янтарь' };
const permWords = (p) => PERMS.filter(([c]) => p.includes(c) && c !== 'a').map(([, n]) => n.toLowerCase()).join(', ') || 'нет доступа';

// =============================================================== toasts
function toast(text, kind = '') {
  const t = h('div', { class: `toast ${kind}`.trim(), role: kind === 'err' ? 'alert' : 'status' }, icon(kind === 'err' ? 'close' : 'check'), h('span', { text }));
  refs.toasts.append(t);
  setTimeout(() => t.classList.add('out'), kind === 'err' ? 5000 : 2800);
  setTimeout(() => t.remove(), kind === 'err' ? 5400 : 3200);
}

// ============================================================== dialogs
function dialog({ title, body, actions = [], wide = false, onClose }) {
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
  h('div', { class: 'modal-head' }, h('h2', { text: title }), h('button', { class: 'icon-btn sm', type: 'button', 'aria-label': 'Закрыть', onclick: () => close(null) }, icon('close'))),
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
      actions: [{ label: 'Отмена', value: null }, {
        label: ok, primary: true, submit: true,
        run: async (close) => {
          if (busy) return;
          const v = inp.value.trim();
          if (!v) { err.textContent = 'Поле не может быть пустым'; return; }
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
      actions: [{ label: 'Отмена', value: false }, { label: ok, primary: !danger, danger, value: true }],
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
  if (!can('r')) { toast('Ваш аккаунт может загружать файлы, но не скачивать', 'err'); return; }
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
    toast(list[0].type === 'dir' ? `Готовлю ${list[0].name}.zip…` : `Скачивание: ${list[0].name}`);
    return;
  }
  const name = D.cwd.length ? D.cwd[D.cwd.length - 1] : D.host;
  triggerDownload('/zip?' + list.map((e) => 'p=' + encodeURIComponent(keyOf(e))).join('&') + '&name=' + encodeURIComponent(name));
  toast(`Скачиваю ${plural(list.length, 'элемент', 'элемента', 'элементов')} архивом ${name}.zip`);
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
    title: 'Новая папка', label: 'Название папки', value: 'Новая папка', ok: 'Создать',
    onSubmit: async (v) => {
      if (v.includes('/')) return 'Имя не может содержать «/»';
      const r = await api('/api/mkdir', { method: 'POST', body: { path: [...base, v].join('/') } });
      return r.ok ? null : errText(r);
    },
  });
  if (name) { toast(`Папка «${name}» создана`); refresh(); }
}

async function renameEntry(e) {
  const name = await promptDialog({
    title: 'Переименовать', label: 'Новое имя', value: e.name, ok: 'Переименовать', selectStem: e.type !== 'dir',
    onSubmit: async (v) => {
      if (v === e.name) return null;
      if (v.includes('/')) return 'Имя не может содержать «/»';
      if (v.startsWith('.')) return 'Имя не может начинаться с точки';
      const r = await api('/api/mv', { method: 'POST', body: { src: keyOf(e), dst: [...e.segs.slice(0, -1), v].join('/'), rename: true } });
      return r.ok ? null : errText(r);
    },
  });
  if (name && name !== e.name) { toast(`Переименовано в «${name}»`); refresh(); }
}

async function deleteEntries(list) {
  const dirs = list.filter((e) => e.type === 'dir').length;
  const what = list.length === 1 ? `«${list[0].name}»` : plural(list.length, 'элемент', 'элемента', 'элементов');
  const ok = await confirmDialog({
    title: `Удалить ${what}?`,
    text: (dirs ? 'Папки удаляются вместе со всем содержимым. ' : '') + 'Это нельзя отменить. Публичные ссылки на эти файлы перестанут работать.',
    ok: 'Удалить', danger: true,
  });
  if (!ok) return;
  let done = 0;
  for (const e of list) {
    const r = await api('/api/rm', { method: 'POST', body: { path: keyOf(e), recursive: true } });
    if (r.ok) done++; else toast(`${e.name}: ${errText(r)}`, 'err');
  }
  if (done) toast(`Удалено: ${done === 1 && list.length === 1 ? what : plural(done, 'элемент', 'элемента', 'элементов')}`);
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
        : h('div', { class: 'muted pick-empty', text: 'Здесь нет вложенных папок' }));
    if (moveBtn) moveBtn.disabled = parents.size === 1 && parents.has(at.join('/'));
  }

  const d = dialog({
    title: `Переместить ${list.length === 1 ? `«${list[0].name}»` : plural(list.length, 'элемент', 'элемента', 'элементов')}`,
    body: [crumb, body],
    actions: [{ label: 'Отмена', value: null }, {
      label: 'Переместить сюда', primary: true, submit: true,
      run: async (close) => {
        let done = 0;
        for (const e of list) {
          const r = await api('/api/mv', { method: 'POST', body: { src: keyOf(e), dst: at.join('/') } });
          if (r.ok) done++; else toast(`${e.name}: ${errText(r)}`, 'err');
        }
        close(true);
        if (done) toast(`Перемещено в ${pathLabel(at)}: ${plural(done, 'элемент', 'элемента', 'элементов')}`);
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
    h('button', { class: 'btn primary', type: 'button', onclick: async () => toast(await copyText(url) ? 'Ссылка скопирована' : 'Не удалось скопировать — выделите текст и скопируйте вручную') }, icon('copy'), 'Копировать'));
}

function shareMeta(s) {
  const dl = s.max_downloads ? `скачиваний: ${s.downloads} из ${s.max_downloads}` : `скачиваний: ${s.downloads}`;
  const exhausted = s.max_downloads && s.downloads >= s.max_downloads;
  const expired = s.expires && s.expires * 1000 < Date.now();
  return { text: `${dl} · ${s.expires ? 'истекает ' + fmtIn(s.expires) : 'бессрочная'}`, dead: exhausted || expired };
}

async function shareDialog(entry) {
  const expSel = selectField([['3600', '1 час'], ['86400', '1 день'], ['604800', '7 дней'], ['2592000', '30 дней'], ['', 'Бессрочно']], store.get('shareExp', '604800'));
  const maxSel = selectField([['', 'Без ограничений'], ['1', '1 — одноразовая ссылка'], ['5', '5'], ['10', '10'], ['100', '100']], '');
  const created = h('div', { class: 'share-new' });
  const listEl = h('div', { class: 'share-list' });
  const createBtn = h('button', { class: 'btn primary', type: 'button', onclick: safe(create) }, icon('link'), 'Создать ссылку');

  dialog({
    title: `Поделиться «${entry.name}»`,
    wide: true,
    body: [
      h('p', { class: 'muted', text: entry.type === 'dir'
        ? 'Любой, у кого есть ссылка, скачает эту папку архивом .zip — без аккаунта и пароля.'
        : 'Любой, у кого есть ссылка, скачает этот файл — без аккаунта и пароля.' }),
      h('div', { class: 'share-form' },
        h('label', { class: 'lbl' }, h('span', { text: 'Срок действия' }), expSel),
        h('label', { class: 'lbl' }, h('span', { text: 'Лимит скачиваний' }), maxSel),
        createBtn),
      created,
      h('div', { class: 'sub-title', text: 'Ссылки на этот элемент' }),
      listEl,
    ],
    actions: [{ label: 'Готово', primary: true, value: true }],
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
    fill(created, h('div', { class: 'sub-title ok', text: 'Новая ссылка — отправьте её кому угодно:' }), linkBox(url));
    toast(await copyText(url) ? 'Ссылка создана и скопирована' : 'Ссылка создана');
    await refreshList();
  }

  async function refreshList() {
    const r = await api('/api/shares?path=' + qs(entry.segs));
    if (!r.ok) { fill(listEl, h('div', { class: 'field-err', text: errText(r) })); return; }
    if (!r.data.shares.length) { fill(listEl, h('div', { class: 'muted', text: 'Ссылок пока нет.' })); return; }
    fill(listEl, ...r.data.shares.map((s) => {
      const url = `${location.origin}/s/${s.token}`;
      const meta = shareMeta(s);
      return h('div', { class: `share-item${meta.dead ? ' dead' : ''}` },
        h('div', { class: 'share-info' }, h('span', { class: 'mono share-url', text: url }), h('span', { class: 'muted small', text: meta.text })),
        iconBtn('copy', 'Копировать ссылку', async () => toast(await copyText(url) ? 'Ссылка скопирована' : 'Не удалось скопировать')),
        iconBtn('trash', 'Отключить ссылку', safe(async () => {
          const rr = await api(`/api/shares/${encodeURIComponent(s.token)}`, { method: 'DELETE' });
          if (!rr.ok) { toast(errText(rr), 'err'); return; }
          toast('Ссылка отключена');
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
  const prev = iconBtn('chevron-left', 'Предыдущий', () => show(i - 1), 'pv-nav pv-prev');
  const next = iconBtn('chevron', 'Следующий', () => show(i + 1), 'pv-nav pv-next');
  const close = () => { wrap.remove(); D.preview = null; document.removeEventListener('keydown', onKeyPv, true); };

  const wrap = h('div', { class: 'pv', role: 'dialog', 'aria-modal': 'true' },
    h('div', { class: 'pv-top' }, kindEl, nameEl, h('span', { class: 'pv-fill' }),
      iconBtn('download', 'Скачать', () => downloadEntries([files[i]])),
      can('s') ? iconBtn('link', 'Поделиться ссылкой', () => { close(); safe(shareDialog)(files[i]); }) : null,
      iconBtn('external', 'Открыть в новой вкладке', () => window.open(dlUrl(files[i].segs, true), '_blank', 'noopener')),
      iconBtn('close', 'Закрыть', close)),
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
      node = h('pre', { class: 'pv-text', text: 'Загрузка…' });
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
  fill(refs.bar, h('div', { class: 'bar-title' }, icon('link'), h('span', { text: 'Ссылки' })),
    h('div', { class: 'bar-actions' }, iconBtn('refresh', 'Обновить', () => safe(renderLinks)())));
  refs.content.dataset.view = 'links';
  fill(refs.content, loading());
  document.title = `Ссылки — ${D.host}`;
  const r = await api('/api/shares');
  if (!r.ok) { fill(refs.content, empty('link', 'Не удалось загрузить ссылки', errText(r))); return; }
  const shares = r.data.shares;
  const intro = h('p', { class: 'page-intro muted', text: 'По любой из этих ссылок файл скачивается без входа на сайт. Отключите ссылку, чтобы закрыть доступ.' });
  if (!shares.length) {
    fill(refs.content, intro, empty('link', 'Ссылок пока нет', 'Выберите файл и нажмите «Поделиться ссылкой».'));
    return;
  }
  const head = h('div', { class: 'tbl-row tbl-head' }, h('span', { text: 'Файл' }), h('span', { text: 'Ссылка' }), h('span', { text: 'Скачивания' }),
    h('span', { text: 'Срок' }), isAdmin() ? h('span', { text: 'Автор' }) : null, h('span'));
  const rows = shares.map((s) => {
    const url = `${location.origin}/s/${s.token}`;
    const kind = kindOf({ name: s.name, type: s.type });
    const meta = shareMeta(s);
    const folder = s.path != null ? s.path.split('/').filter(Boolean).slice(0, -1) : null;
    return h('div', { class: `tbl-row${meta.dead ? ' dead' : ''}${isAdmin() ? '' : ' no-owner'}` },
      h('span', { class: 'cell-file' }, icon(kind, 'k-' + kind),
        h('span', { class: 'nm-wrap' }, h('span', { class: 'nm', text: s.name }),
          folder ? h('a', { class: 'in-path', href: folderHash(folder), text: pathLabel(folder) }) : h('span', { class: 'in-path', text: 'вне вашей папки' }))),
      h('span', { class: 'mono small share-url', text: `/s/${s.token}` }),
      h('span', { text: s.max_downloads ? `${s.downloads} из ${s.max_downloads}` : String(s.downloads) }),
      h('span', { class: meta.dead ? 'c-err' : '', text: s.expires ? `истекает ${fmtIn(s.expires)}` : 'бессрочная', title: s.expires ? fmtDateTime(s.expires) : '' }),
      isAdmin() ? h('span', { class: 'muted', text: s.owner || '?' }) : null,
      h('span', { class: 'row-actions' },
        iconBtn('copy', 'Копировать ссылку', async () => toast(await copyText(url) ? 'Ссылка скопирована' : 'Не удалось скопировать')),
        iconBtn('trash', 'Отключить ссылку', safe(async () => {
          const ok = await confirmDialog({ title: 'Отключить ссылку?', text: `По ней больше нельзя будет скачать «${s.name}».`, ok: 'Отключить', danger: true });
          if (!ok) return;
          const rr = await api(`/api/shares/${encodeURIComponent(s.token)}`, { method: 'DELETE' });
          if (!rr.ok) { toast(errText(rr), 'err'); return; }
          toast('Ссылка отключена');
          renderLinks();
        }), 'danger')));
  });
  fill(refs.content, intro, h('div', { class: `tbl links${isAdmin() ? '' : ' no-owner'}` }, head, rows));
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
  fill(refs.bar, h('div', { class: 'bar-title' }, icon('users'), h('span', { text: 'Пользователи' })),
    h('div', { class: 'bar-actions' }, btn('plus', 'Добавить', safe(addUserDialog), 'primary')));
  refs.content.dataset.view = 'users';
  fill(refs.content, loading());
  document.title = `Пользователи — ${D.host}`;
  const r = await api('/api/users');
  if (!r.ok) { fill(refs.content, empty('users', 'Не удалось загрузить пользователей', errText(r))); return; }
  const head = h('div', { class: 'tbl-row tbl-head' }, h('span', { text: 'Пользователь' }), h('span', { text: 'Права' }),
    h('span', { text: 'Папка' }), h('span', { text: 'Последний вход' }), h('span'));
  const rows = r.data.users.map((u) => {
    const me = u.name === D.user;
    return h('div', { class: 'tbl-row' },
      h('span', { class: 'cell-user' }, h('span', { class: 'avatar', text: u.name.slice(0, 1).toUpperCase() }),
        h('span', { class: 'nm-wrap' }, h('span', { class: 'nm', text: u.name }),
          me || u.telegram ? h('span', { class: 'in-path' }, me ? 'это вы' : null, me && u.telegram ? ' · ' : null,
            u.telegram ? h('span', { class: 'tg-mark', title: 'Telegram привязан' }, icon('send'), u.telegram) : null) : null)),
      permChips(u.perms, safe(async (c, on) => {
        const perms = nextPerms(u.perms, c, on);
        const rr = await api(`/api/users/${encodeURIComponent(u.name)}`, { method: 'PATCH', body: { perms } });
        if (!rr.ok) { toast(errText(rr), 'err'); return; }
        toast(`${u.name}: ${rr.data.user.perms.includes('a') ? 'администратор' : permWords(rr.data.user.perms)}`);
        if (me) { D.perms = rr.data.user.perms; }
        renderUsers();
      })),
      h('button', { class: 'linkish folder-btn', type: 'button', title: 'Сменить папку', onclick: safe(() => folderDialog(u)) },
        icon('folder', 'k-folder'), h('span', { text: '/' + u.home })),
      h('span', { class: 'muted small', text: u.last_login ? `${fmtDateTime(u.last_login)}${u.last_ip ? ' · ' + u.last_ip : ''}` : 'никогда' }),
      h('span', { class: 'row-actions' },
        iconBtn('key', 'Задать пароль', safe(() => setPasswordDialog(u))),
        me ? null : iconBtn('trash', 'Удалить пользователя', safe(async () => {
          const ok = await confirmDialog({ title: `Удалить пользователя «${u.name}»?`, text: 'Его файлы останутся. Его публичные ссылки перестанут работать.', ok: 'Удалить', danger: true });
          if (!ok) return;
          const rr = await api(`/api/users/${encodeURIComponent(u.name)}`, { method: 'DELETE' });
          if (!rr.ok) { toast(errText(rr), 'err'); return; }
          toast(`Пользователь ${u.name} удалён`);
          renderUsers();
        }), 'danger')));
  });
  fill(refs.content, 
    h('p', { class: 'page-intro muted', text: 'Нажмите на право, чтобы включить или выключить его, — изменения применяются сразу. «Папка» ограничивает, что видит пользователь.' }),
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
  return { inp, el: h('div', { class: 'with-btn' }, inp, h('button', { class: 'btn', type: 'button', title: 'Придумать пароль', onclick: () => { inp.value = randomPassword(); inp.focus(); } }, icon('dice'), 'Придумать')) };
}

async function addUserDialog() {
  const name = h('input', { class: 'field', type: 'text', autocomplete: 'off', spellcheck: 'false', placeholder: 'например, anna' });
  const pw = passwordField();
  const folder = h('input', { class: 'field', type: 'text', autocomplete: 'off', spellcheck: 'false', placeholder: '/  (все файлы)' });
  let perms = 'r';
  const chipsSlot = h('div');
  const drawChips = () => fill(chipsSlot, permChips(perms, (c, on) => { perms = nextPerms(perms, c, on); drawChips(); }));
  drawChips();
  const err = h('div', { class: 'field-err', role: 'alert' });
  dialog({
    title: 'Новый пользователь',
    wide: true,
    body: [
      h('div', { class: 'form-grid' },
        h('label', { class: 'lbl' }, h('span', { text: 'Логин' }), name),
        h('label', { class: 'lbl' }, h('span', { text: 'Пароль' }), pw.el)),
      h('div', { class: 'lbl' }, h('span', { text: 'Права' }), chipsSlot),
      h('div', { class: 'perm-help muted small' }, PERMS.map(([, l, d]) => h('div', {}, h('b', { text: l }), ` — ${d}`))),
      h('label', { class: 'lbl' }, h('span', { text: 'Папка (необязательно)' }), folder,
        h('span', { class: 'hint', text: 'Пользователь будет видеть только эту папку, например «inbox» или «shared/anna». Если её нет — она будет создана.' })),
      err,
    ],
    actions: [{ label: 'Отмена', value: null }, {
      label: 'Создать', primary: true, submit: true,
      run: async (close) => {
        err.textContent = '';
        const body = { name: name.value.trim().toLowerCase(), password: pw.inp.value, perms, home: folder.value.trim() };
        if (!body.name) { err.textContent = 'Введите логин'; return; }
        if (body.password.length < 8) { err.textContent = 'Пароль должен быть не короче 8 символов'; return; }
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
  const text = `${location.origin}\nлогин: ${user}\nпароль: ${password}`;
  dialog({
    title: `Пользователь ${user} создан`,
    body: [h('p', { class: 'muted', text: 'Отправьте эти данные человеку (пароль больше не будет показан):' }),
      h('pre', { class: 'creds', text })],
    actions: [{ label: 'Копировать', run: async () => toast(await copyText(text) ? 'Скопировано' : 'Не удалось скопировать') }, { label: 'Готово', primary: true, value: true }],
  });
}

async function setPasswordDialog(u) {
  const pw = passwordField();
  const err = h('div', { class: 'field-err', role: 'alert' });
  dialog({
    title: `Новый пароль для ${u.name}`,
    body: [h('label', { class: 'lbl' }, h('span', { text: 'Новый пароль' }), pw.el),
      h('p', { class: 'hint', text: u.name === D.user ? '' : 'Пользователь будет разлогинен на всех устройствах.' }), err],
    actions: [{ label: 'Отмена', value: null }, {
      label: 'Задать пароль', primary: true, submit: true,
      run: async (close) => {
        if (pw.inp.value.length < 8) { err.textContent = 'Не короче 8 символов'; return; }
        const r = await api(`/api/users/${encodeURIComponent(u.name)}`, { method: 'PATCH', body: { password: pw.inp.value } });
        if (!r.ok) { err.textContent = errText(r); return; }
        close(true);
        if (u.name !== D.user) credentialsDialog(u.name, pw.inp.value); else toast('Пароль изменён');
      },
    }],
  });
}

async function folderDialog(u) {
  const v = await promptDialog({
    title: `Папка для ${u.name}`, label: 'Папка (пусто или «/» — все файлы)', value: '/' + u.home, ok: 'Сохранить',
    hint: 'Пользователь будет видеть только эту папку. Если её нет — она будет создана.',
    onSubmit: async (val) => {
      const r = await api(`/api/users/${encodeURIComponent(u.name)}`, { method: 'PATCH', body: { home: val } });
      return r.ok ? null : errText(r);
    },
  });
  if (v != null) { toast(`${u.name}: папка изменена`); renderUsers(); }
}

async function changeOwnPassword() {
  const cur = h('input', { class: 'field', type: 'password', autocomplete: 'current-password' });
  const n1 = h('input', { class: 'field', type: 'password', autocomplete: 'new-password' });
  const n2 = h('input', { class: 'field', type: 'password', autocomplete: 'new-password' });
  const err = h('div', { class: 'field-err', role: 'alert' });
  dialog({
    title: 'Смена пароля',
    body: [h('label', { class: 'lbl' }, h('span', { text: 'Текущий пароль' }), cur),
      h('label', { class: 'lbl' }, h('span', { text: 'Новый пароль' }), n1),
      h('label', { class: 'lbl' }, h('span', { text: 'Повторите новый пароль' }), n2), err],
    actions: [{ label: 'Отмена', value: null }, {
      label: 'Сменить', primary: true, submit: true,
      run: async (close) => {
        if (n1.value.length < 8) { err.textContent = 'Не короче 8 символов'; return; }
        if (n1.value !== n2.value) { err.textContent = 'Пароли не совпадают'; return; }
        const r = await api('/api/passwd', { method: 'POST', body: { current: cur.value, new: n1.value } });
        if (!r.ok) { err.textContent = errText(r); return; }
        close(true);
        toast('Пароль изменён');
      },
    }],
  });
}

// ========================================================= Telegram bot
async function telegramDialog() {
  const first = await api('/api/telegram');
  if (!first.ok) { toast(errText(first), 'err'); return; }
  const body = h('div', { class: 'tg-body' });
  let timer = null;
  dialog({ title: 'Telegram-бот', body, actions: [{ label: 'Закрыть', value: null }], onClose: () => clearInterval(timer) });

  async function render(t) {
    clearInterval(timer);
    if (!t.bot) {
      fill(body, h('p', { class: 'muted', text: 'Telegram-бот на этом сервере ещё не настроен. Администратор может включить его, запустив ./install.sh на сервере.' }));
      return;
    }
    const botLink = `https://t.me/${t.bot}`;
    if (t.linked) {
      fill(body,
        h('div', { class: 'tg-ok' }, icon('check'), h('span', {}, 'Подключено', t.tg_name ? ` как @${t.tg_name}` : '', ' к ', h('b', { text: `@${t.bot}` }))),
        h('ul', { class: 'tg-help muted' },
          h('li', {}, 'Отправьте боту любой файл, фото или видео — оно сохранится в ', h('code', { text: `~/${t.upload_dir}` }), '.'),
          h('li', { text: '/files в боте — папки, скачивание файлов, ссылки для друзей.' }),
          h('li', { text: 'Напишите часть имени файла, чтобы найти его.' })),
        h('div', { class: 'tg-actions' },
          h('a', { class: 'btn primary', href: botLink, target: '_blank', rel: 'noopener' }, icon('send'), 'Открыть бота'),
          h('button', {
            class: 'btn danger', type: 'button',
            onclick: safe(async () => {
              const r = await api('/api/telegram/link', { method: 'DELETE' });
              if (!r.ok) { toast(errText(r), 'err'); return; }
              toast('Telegram отвязан');
              render({ ...t, linked: false, tg_name: null });
            }),
          }, 'Отвязать')));
      return;
    }
    const r = await api('/api/telegram/link', { method: 'POST' });
    if (!r.ok) { fill(body, h('p', { class: 'field-err', text: errText(r) })); return; }
    const cmd = `/start ${r.data.code}`;
    fill(body,
      h('p', { class: 'muted', text: 'Загружайте файлы, просто отправляя их боту, а смотрите и скачивайте — прямо в Telegram.' }),
      h('ol', { class: 'tg-steps' },
        h('li', {}, 'Нажмите ', h('b', { text: 'Открыть Telegram' }), ' (на телефоне или компьютере).'),
        h('li', {}, 'В боте нажмите ', h('b', { text: 'Запустить' }), ' (Start) — аккаунт привяжется.')),
      h('a', { class: 'btn primary tg-open', href: r.data.url, target: '_blank', rel: 'noopener' }, icon('send'), 'Открыть Telegram'),
      h('div', { class: 'hint' }, 'Или отправьте боту ', h('b', { text: `@${t.bot}` }), ' сообщение:'),
      linkBox(cmd),
      h('div', { class: 'hint', text: 'Ссылка одноразовая и действует 10 минут. Это окно обновится само, когда бот будет привязан.' }));
    timer = setInterval(async () => {
      try {
        const s = await api('/api/telegram');
        if (s.ok && s.data.linked) { toast('Telegram привязан'); render(s.data); }
      } catch { clearInterval(timer); }
    }, 3000);
  }
  render(first.data);
}

async function logout() {
  if (refs.uploader.busy() && !confirm('Идёт загрузка файлов. Отменить её и выйти?')) return;
  refs.uploader.cancelAll();
  await api('/api/logout', { method: 'POST' }).catch(() => {});
  history.replaceState(null, '', '#');
  callbacks.onLogout();
}

// ============================================================ keyboard
function onKey(e) {
  if (D.dialogs || D.preview) return;
  const t = e.target;
  const typing = t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT');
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
    refs.drop.querySelector('.drop-text').textContent = `Отпустите, чтобы загрузить в ${pathLabel(D.cwd)}`;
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
    if (!can('w')) toast('Ваш аккаунт не может загружать файлы', 'err');
    return;
  }
  const dest = [...D.cwd];
  collectDropped(e.dataTransfer).then((items) => {
    if (items.length) refs.uploader.add(items, dest, pathLabel(dest));
  }).catch((err) => toast(err.message, 'err'));
}
