// Общие утилиты: создание DOM, запросы к API, форматирование, типы файлов.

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
/** Русские окончания: plural(5, 'файл', 'файла', 'файлов') -> «5 файлов». */
export function plural(n, one, few, many) {
  const n10 = n % 10;
  const n100 = n % 100;
  const word = n10 === 1 && n100 !== 11 ? one : n10 >= 2 && n10 <= 4 && (n100 < 12 || n100 > 14) ? few : many;
  return `${n} ${word}`;
}

// ---------------------------------------------------------------- API --
export class AuthLost extends Error {}
let lostHandler = null;
export function onAuthLost(fn) { lostHandler = fn; }
export function triggerAuthLost() { if (lostHandler) lostHandler(); }

export async function api(url, { method = 'GET', body } = {}) {
  const headers = { Accept: 'application/json' };
  if (method !== 'GET') headers['X-Vault'] = '1'; // защита от CSRF, сервер её проверяет
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  let res;
  try {
    res = await fetch(url, {
      method, headers, credentials: 'same-origin', cache: 'no-store',
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  } catch {
    throw new Error('Нет связи с сервером');
  }
  let data = {};
  try { data = await res.json(); } catch { /* not json */ }
  if (res.status === 401 && lostHandler && !url.startsWith('/api/login')) {
    lostHandler();
    throw new AuthLost('Сессия истекла');
  }
  return { ok: res.ok, status: res.status, data };
}
export const errText = (r) => (r.data && r.data.error) || `Ошибка сервера (${r.status})`;
export const qs = (segs) => encodeURIComponent(segs.join('/'));
export const dlUrl = (segs, inline = false) => '/dl/' + segs.map(encodeURIComponent).join('/') + (inline ? '?inline=1' : '');

// ------------------------------------------------------------- format --
const pad2 = (n) => String(n).padStart(2, '0');
const DAY_MONTH = new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'short' });
const FULL_DATE = new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'short', year: 'numeric' });
const DATE_TIME = new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' });
const num = (v) => String(v).replace('.', ','); // 3,4 МБ — десятичная запятая

export function humanSize(n) {
  if (n == null) return '—';
  if (n < 1024) return `${n} Б`;
  const units = ['КБ', 'МБ', 'ГБ', 'ТБ', 'ПБ'];
  let v = n / 1024;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return `${num(v < 10 ? v.toFixed(1) : Math.round(v))} ${units[i]}`;
}
/** Сегодня — «14:03», в этом году — «29 нояб.», раньше — «29 нояб. 2024 г.» */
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
  if (s < 1) return '<1 с';
  if (s < 60) return `${Math.round(s)} с`;
  if (s < 3600) return `${Math.floor(s / 60)} мин ${pad2(Math.round(s % 60))} с`;
  return `${Math.floor(s / 3600)} ч ${pad2(Math.floor((s % 3600) / 60))} мин`;
}
/** Когда истекает ссылка: «через 5 мин», «через 3 ч», «через 6 дней», «истекла», «никогда». */
export function fmtIn(ts) {
  if (!ts) return 'никогда';
  const s = ts - Date.now() / 1000;
  if (s <= 0) return 'истекла';
  if (s < 3600) return `через ${Math.max(1, Math.round(s / 60))} мин`;
  const hours = Math.round(s / 3600);
  if (hours < 24) return `через ${hours} ч`;
  return `через ${plural(Math.round(s / 86400), 'день', 'дня', 'дней')}`;
}

// ------------------------------------------------------- типы файлов --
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
export function applyTheme(t) {
  THEMES.forEach((name) => document.body.classList.toggle('theme-' + name, name === t && t !== 'default'));
  try { localStorage.setItem('vault.theme', t); } catch { /* ignore */ }
  const bg = getComputedStyle(document.body).getPropertyValue('--bg').trim();
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta && bg) meta.setAttribute('content', bg);
}
