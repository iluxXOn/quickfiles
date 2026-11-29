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
export const plural = (n, word, many = word + 's') => `${n} ${n === 1 ? word : many}`;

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
    throw new Error('Connection to the server was lost');
  }
  let data = {};
  try { data = await res.json(); } catch { /* not json */ }
  if (res.status === 401 && lostHandler && !url.startsWith('/api/login')) {
    lostHandler();
    throw new AuthLost('Session expired');
  }
  return { ok: res.ok, status: res.status, data };
}
export const errText = (r) => (r.data && r.data.error) || `Server error ${r.status}`;
export const qs = (segs) => encodeURIComponent(segs.join('/'));
export const dlUrl = (segs, inline = false) => '/dl/' + segs.map(encodeURIComponent).join('/') + (inline ? '?inline=1' : '');

// ------------------------------------------------------------- format --
const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const pad2 = (n) => String(n).padStart(2, '0');

export function humanSize(n) {
  if (n == null) return '—';
  if (n < 1024) return `${n} B`;
  const units = ['KB', 'MB', 'GB', 'TB', 'PB'];
  let v = n / 1024;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  return `${v < 10 ? v.toFixed(1) : Math.round(v)} ${units[i]}`;
}
export function fmtDate(ts) {
  if (!ts) return '—';
  const d = new Date(ts * 1000);
  const now = new Date();
  if (d.toDateString() === now.toDateString()) return `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  if (d.getFullYear() === now.getFullYear()) return `${MON[d.getMonth()]} ${d.getDate()}`;
  return `${MON[d.getMonth()]} ${d.getDate()}, ${d.getFullYear()}`;
}
export function fmtDateTime(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  return `${MON[d.getMonth()]} ${d.getDate()}, ${d.getFullYear()} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
}
export function fmtDuration(s) {
  if (!isFinite(s)) return '…';
  if (s < 1) return '<1s';
  if (s < 60) return `${Math.round(s)}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${pad2(Math.round(s % 60))}s`;
  return `${Math.floor(s / 3600)}h ${pad2(Math.floor((s % 3600) / 60))}m`;
}
export function fmtIn(ts) {
  if (!ts) return 'never';
  const s = ts - Date.now() / 1000;
  if (s <= 0) return 'expired';
  if (s < 3600) return `in ${Math.max(1, Math.round(s / 60))} min`;
  if (s < 86400) return `in ${Math.round(s / 3600)} h`;
  return `in ${Math.round(s / 86400)} days`;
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
