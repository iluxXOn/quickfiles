// Общие утилиты: создание DOM, запросы к API, форматирование, типы файлов.
import { t, tp, lang } from './i18n.js';

/** h('div', {class: 'x', onclick: fn}, 'text', child) — короткий способ собрать DOM. */
export function h(tag, props, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') e.className = v;
    else if (k === 'text') e.textContent = v;
    else if (k.startsWith('on') && typeof v === 'function') e.addEventListener(k.slice(2).toLowerCase(), v);
    else if (k === 'style') for (const [sk, sv] of Object.entries(v)) e.style.setProperty(sk, sv);
    else if (typeof v === 'boolean' || (k in e && typeof v !== 'string')) e[k] = v;
    else e.setAttribute(k, v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid == null || kid === false) continue;
    e.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return e;
}

export const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ---------------------------------------------------------------- API --
export class AuthLost extends Error {}
let lostHandler = null;
export function onAuthLost(fn) { lostHandler = fn; }
export function triggerAuthLost(data) { if (lostHandler) lostHandler(data || {}); }

export async function api(url, { method = 'GET', body } = {}) {
  const headers = { Accept: 'application/json', 'X-Lang': lang };
  if (method !== 'GET') headers['X-Vault'] = '1'; // защита от CSRF, сервер её проверяет
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  let res;
  try {
    res = await fetch(url, {
      method, headers, credentials: 'same-origin', cache: 'no-store',
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  } catch {
    throw new Error(t('Connection to the server was lost'));
  }
  let data = {};
  try { data = await res.json(); } catch { /* not json */ }
  if (res.status === 401 && lostHandler && !url.startsWith('/api/login')) {
    lostHandler(data);
    throw new AuthLost(t('Session expired'));
  }
  return { ok: res.ok, status: res.status, data };
}
export const errText = (r) => (r.data && r.data.error) || t('Server error ({0})', r.status);
export const qs = (segs) => encodeURIComponent(segs.join('/'));
export const dlUrl = (segs, inline = false) => '/dl/' + segs.map(encodeURIComponent).join('/') + (inline ? '?inline=1' : '');

// ------------------------------------------------------------- format --
const pad2 = (n) => String(n).padStart(2, '0');
const LOCALE = lang === 'ru' ? 'ru-RU' : 'en-US';
const DAY_MONTH = new Intl.DateTimeFormat(LOCALE, { day: 'numeric', month: 'short' });
const FULL_DATE = new Intl.DateTimeFormat(LOCALE, { day: 'numeric', month: 'short', year: 'numeric' });
const DATE_TIME = new Intl.DateTimeFormat(LOCALE, { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
const UNITS = lang === 'ru' ? ['Б', 'КБ', 'МБ', 'ГБ', 'ТБ', 'ПБ'] : ['B', 'KB', 'MB', 'GB', 'TB', 'PB'];
const num = (v) => (lang === 'ru' ? String(v).replace('.', ',') : String(v)); // по-русски 3,4 МБ

export function humanSize(n) {
  if (n == null) return '—';
  if (n < 1024) return `${n} ${UNITS[0]}`;
  let v = n / 1024;
  let i = 1;
  while (v >= 1024 && i < UNITS.length - 1) { v /= 1024; i++; }
  return `${num(v < 10 ? v.toFixed(1) : Math.round(v))} ${UNITS[i]}`;
}
/** Сегодня — «14:03», в этом году — «Nov 29», раньше — «Nov 29, 2024». */
export function fmtDate(ts) {
  if (!ts) return '—';
  const d = new Date(ts * 1000);
  const now = new Date();
  if (d.toDateString() === now.toDateString()) return `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  if (d.getFullYear() === now.getFullYear()) return DAY_MONTH.format(d);
  return FULL_DATE.format(d);
}
export function fmtDateTime(ts) {
  return ts ? DATE_TIME.format(new Date(ts * 1000)) : '';
}
export function fmtDuration(s) {
  if (!isFinite(s)) return '…';
  if (s < 1) return t('<1s');
  if (s < 60) return t('{0}s', Math.round(s));
  if (s < 3600) return t('{0}m {1}s', Math.floor(s / 60), pad2(Math.round(s % 60)));
  return t('{0}h {1}m', Math.floor(s / 3600), pad2(Math.floor((s % 3600) / 60)));
}
/** Когда истекает ссылка: «in 5 min», «in 3 h», «in 6 days», «expired», «never». */
export function fmtIn(ts) {
  if (!ts) return t('never');
  const s = ts - Date.now() / 1000;
  if (s <= 0) return t('expired');
  if (s < 3600) return t('in {0} min', Math.max(1, Math.round(s / 60)));
  const hours = Math.round(s / 3600);
  if (hours < 24) return t('in {0} h', hours);
  return t('in {0}', tp(Math.round(s / 86400), 'day'));
}

// ---------------------------------------------------------- file types --
const EXT = {};
const addExt = (kind, list) => list.split(' ').forEach((e) => { EXT[e] = kind; });
addExt('archive', 'zip tar gz tgz bz2 xz zst 7z rar iso img dmg deb rpm apk jar lz lzma cab');
addExt('image', 'jpg jpeg png gif webp bmp svg heic heif tif tiff ico raw psd avif');
addExt('video', 'mp4 mkv avi mov webm m4v wmv flv mpg mpeg ogv');
addExt('audio', 'mp3 flac wav ogg oga m4a aac opus wma weba');
addExt('pdf', 'pdf');
addExt('doc', 'doc docx odt rtf xls xlsx ods csv ppt pptx odp epub txt md');
addExt('code', 'sh py js ts go rs c cpp h java kt rb php sql json yml yaml toml xml html css ini conf log');
addExt('exe', 'exe msi bin run appimage bat cmd ps1');
export function kindOf(entry) {
  if (entry.type === 'dir') return 'folder';
  const m = /\.([^.]+)$/.exec(entry.name);
  return (m && EXT[m[1].toLowerCase()]) || 'file';
}
const PREVIEW = [
  ['image', /\.(png|jpe?g|gif|webp|avif|bmp)$/i],
  ['video', /\.(mp4|webm|ogv|mov|m4v|mkv)$/i],
  ['audio', /\.(mp3|ogg|oga|wav|flac|m4a|aac|opus|weba)$/i],
  ['pdf', /\.pdf$/i],
  ['text', /\.(txt|md|log|json|ya?ml|toml|ini|conf|cfg|csv|tsv|xml|css|js|ts|py|sh|go|rs|c|h|cpp|java|kt|rb|php|sql|srt|vtt|nfo)$/i],
];
export function previewKind(name) {
  for (const [kind, re] of PREVIEW) if (re.test(name)) return kind;
  return null;
}

// ---------------------------------------------------------- clipboard --
export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const prev = document.activeElement; // вернём фокус туда, где он был (например, в диалог)
    const ta = h('textarea', { class: 'clip', readonly: true });
    ta.value = text;
    document.body.append(ta);
    ta.select();
    let ok = false;
    try { ok = document.execCommand('copy'); } catch { /* ignore */ }
    ta.remove();
    if (prev && prev.focus) prev.focus({ preventScroll: true });
    return ok;
  }
}

// ------------------------------------------------------------- themes --
export const THEMES = ['default', 'matrix', 'amber'];
export function getTheme() { try { return localStorage.getItem('vault.theme') || 'default'; } catch { return 'default'; } }
export function applyTheme(theme) {
  THEMES.forEach((name) => document.body.classList.toggle('theme-' + name, name === theme && theme !== 'default'));
  try { localStorage.setItem('vault.theme', theme); } catch { /* ignore */ }
  const bg = getComputedStyle(document.body).getPropertyValue('--bg').trim();
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta && bg) meta.setAttribute('content', bg);
}

// ------------------------------------------------ вход по коду из приложения --
/** QR-код из строк «0101…» (их готовит сервер) — SVG: чёрное на белом, с полем в 4 клетки. */
export function qrSvg(rows, label) {
  const NS = 'http://www.w3.org/2000/svg';
  const n = rows.length;
  const full = n + 8;
  const el = (tag, attrs) => {
    const e = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
    return e;
  };
  let d = '';
  rows.forEach((row, y) => {
    for (let x = 0; x < row.length; x++) {
      if (row[x] !== '1') continue;
      let w = 1;
      while (row[x + w] === '1') w++;
      d += `M${x + 4} ${y + 4}h${w}v1h-${w}z`;
      x += w - 1;
    }
  });
  const svg = el('svg', { viewBox: `0 0 ${full} ${full}`, class: 'qr', role: 'img', 'aria-label': label || 'QR', 'shape-rendering': 'crispEdges' });
  svg.append(el('rect', { width: full, height: full, fill: '#fff' }), el('path', { d, fill: '#000' }));
  return svg;
}

/** Ключ приложения группами по 4 знака — так его проще набрать вручную. */
export const keyGroups = (secret) => secret.replace(/(.{4})(?=.)/g, '$1 ');

/** Текст файла с запасными кодами. */
export function recoveryText(codes, user, host) {
  return [t('vault recovery codes — {0} on {1}', user, host), '',
    t('If you lose your phone, sign in with one of these codes instead of the code from the app.'),
    t('Each code works once.'), '', ...codes, ''].join('\n');
}
