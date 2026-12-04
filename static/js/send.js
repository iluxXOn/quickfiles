// Страница «передачи» /u/<token>: человек без аккаунта выбирает файлы, отправляет их один раз
// и получает ссылку на скачивание, которую можно переслать кому угодно.
import { h, humanSize, fmtDateTime, fmtDuration, kindOf, copyText, sleep, applyTheme, getTheme } from './util.js';
import { t, tp, lang, setLang, LANGS } from './i18n.js';
import { icon } from './icons.js';
import { collectDropped } from './upload.js';

const CHUNK = 8 * 1024 * 1024;
const token = decodeURIComponent(location.pathname.split('/').filter(Boolean)[1] || '');
const root = document.getElementById('send');
const S = { info: null, files: [], busy: false };

// Секрет этого браузера: по нему сервер узнаёт отправителя (после перезагрузки страницы — тоже).
const KEY = 'vault.send.' + token;
let secret = null;
function senderSecret() {
  if (secret) return secret;
  try { secret = localStorage.getItem(KEY); } catch { /* приватный режим */ }
  if (!secret) {
    const b = crypto.getRandomValues(new Uint8Array(24));
    secret = btoa(String.fromCharCode(...b)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
    try { localStorage.setItem(KEY, secret); } catch { /* только до закрытия вкладки */ }
  }
  return secret;
}
const headers = (extra = {}) => ({ 'X-Vault': '1', 'X-Lang': lang, 'X-Sender': senderSecret(), ...extra });

async function call(method, path, body) {
  let res;
  try {
    res = await fetch(`/api/u/${encodeURIComponent(token)}${path}`, {
      method, cache: 'no-store', credentials: 'same-origin',
      headers: headers(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  } catch {
    return { ok: false, status: 0, data: { error: t('Connection to the server was lost') }, retry: true };
  }
  let data = {};
  try { data = await res.json(); } catch { /* not json */ }
  return { ok: res.ok, status: res.status, data };
}
const errOf = (r) => (r.data && r.data.error) || t('Server error ({0})', r.status);

function putChunk(id, offset, blob, onBytes) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    const fail = (message, extra) => reject(Object.assign(new Error(message), extra));
    xhr.open('PUT', `/api/u/${encodeURIComponent(token)}/up/${encodeURIComponent(id)}?offset=${offset}`);
    for (const [k, v] of Object.entries(headers({ 'Content-Type': 'application/octet-stream' }))) xhr.setRequestHeader(k, v);
    xhr.upload.onprogress = (e) => onBytes(offset + e.loaded);
    xhr.onload = () => {
      let d = {};
      try { d = JSON.parse(xhr.responseText); } catch { /* ignore */ }
      if (xhr.status === 200) resolve(d.offset);
      else fail(d.error || `HTTP ${xhr.status}`, { status: xhr.status, data: d });
    };
    xhr.onerror = () => fail(t('network error'), { retry: true });
    xhr.send(blob);
  });
}

// ------------------------------------------------------------------ экраны --
const fill = (...kids) => root.replaceChildren(...kids.flat(Infinity).filter((k) => k != null && k !== false));

function header() {
  return h('div', { class: 'send-head' },
    h('span', { class: 'brand' }, h('span', { class: 'brand-mark', text: '>_' }), h('span', { class: 'brand-name', text: (S.info && S.info.host) || 'vault' })),
    h('nav', { class: 'lang-switch inline', 'aria-label': 'Language / Язык' },
      LANGS.map(([code, name]) => h('button', {
        type: 'button', class: code === lang ? 'on' : null, title: name, 'aria-pressed': String(code === lang),
        disabled: S.busy, onclick: () => { if (code !== lang) setLang(code); },
      }, code.toUpperCase()))));
}

function errorScreen(message) {
  document.title = t('Link is no longer valid');
  fill(header(), h('div', { class: 'send-body' },
    h('p', { class: 'cmd' }, h('span', { class: 'p', text: '$' }), ' send'),
    h('p', { class: 'c-err', text: message }),
    h('p', { class: 'muted', text: t('Ask the person who sent you this link for a new one.') })));
}

function limitText() {
  const i = S.info;
  return [
    i.max_bytes ? t('Up to {0}', humanSize(i.max_bytes)) : t('No size limit'),
    t('the link works until {0}', fmtDateTime(i.expires)),
  ].join(' · ');
}

function totalSize() { return S.files.reduce((a, f) => a + f.size, 0); }

function pickScreen(note) {
  const i = S.info;
  document.title = t('Send files — {0}', i.host);
  const input = h('input', { type: 'file', multiple: true, hidden: true, onchange: () => { addFiles([...input.files].map((f) => ({ file: f, rel: f.name }))); input.value = ''; } });
  const drop = h('div', { class: 'send-drop', tabindex: '0', role: 'button', onclick: () => input.click(),
    onkeydown: (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); input.click(); } } },
  icon('upload', 'big'), h('b', { text: t('Drag files here') }), h('span', { class: 'muted', text: t('or click to choose') }), input);
  drop.addEventListener('dragover', (e) => { e.preventDefault(); drop.classList.add('over'); });
  drop.addEventListener('dragleave', () => drop.classList.remove('over'));
  drop.addEventListener('drop', async (e) => {
    e.preventDefault();
    drop.classList.remove('over');
    addFiles(await collectDropped(e.dataTransfer));
  });
  const total = totalSize();
  const over = i.max_bytes && total > i.max_bytes;
  const tooMany = S.files.length > i.max_files;
  const list = S.files.length ? h('ul', { class: 'pick-list' }, S.files.map((f, n) => h('li', {},
    icon(kindOf({ name: f.name, type: 'file' }), 'k-' + kindOf({ name: f.name, type: 'file' })),
    h('span', { class: 'nm', text: f.name, title: f.name }),
    h('span', { class: 'sz muted', text: humanSize(f.size) }),
    h('button', { class: 'icon-btn sm', type: 'button', title: t('Remove'), 'aria-label': t('Remove'),
      onclick: () => { S.files.splice(n, 1); pickScreen(); } }, icon('close'))))) : null;
  const meter = i.max_bytes ? h('div', { class: `send-meter${over ? ' over' : ''}` },
    h('div', { class: 'meter-bar' }, h('span', { style: { width: `${Math.min(100, (total / i.max_bytes) * 100)}%` } })),
    h('span', { class: over ? 'c-err' : 'muted', text: t('{0} of {1}', humanSize(total), humanSize(i.max_bytes)) })) : null;
  const send = h('button', { class: 'btn primary send-btn', type: 'button', disabled: !S.files.length || over || tooMany, onclick: start },
    icon('send'), S.files.length ? t('Send {0}', tp(S.files.length, 'file')) : t('Send'));
  fill(header(), h('div', { class: 'send-body' },
    h('h1', { text: t('Send files') }),
    i.label ? h('p', { class: 'send-label', text: i.label }) : null,
    h('p', { class: 'muted', text: limitText() }),
    note ? h('p', { class: 'c-warn', text: note }) : null,
    drop, list, meter,
    over ? h('p', { class: 'c-err', text: t('Too much for this link — remove some files.') }) : null,
    tooMany ? h('p', { class: 'c-err', text: t('Too many files: at most {0}.', i.max_files) }) : null,
    send,
    h('p', { class: 'muted small', text: t('You can send files with this link only once. Afterwards you get a download link to pass on.') })));
}

function addFiles(list) {
  for (const { file } of list) {
    if (!S.files.some((f) => f.name === file.name && f.size === file.size && f.lastModified === file.lastModified)) S.files.push(file);
  }
  pickScreen();
}

function busyScreen() {
  fill(header(), h('div', { class: 'send-body' },
    h('h1', { text: t('Send files') }),
    h('p', { class: 'c-warn', text: t('Files are already being sent with this link from another window. Try again later.') })));
}

async function start() {
  S.busy = true;
  const files = [...S.files];
  const total = totalSize();
  const rows = files.map((f) => {
    const bar = h('span');
    const st = h('span', { class: 'sz muted', text: t('Waiting…') });
    return { f, bar, st, li: h('li', {}, icon(kindOf({ name: f.name, type: 'file' }), 'k-' + kindOf({ name: f.name, type: 'file' })),
      h('span', { class: 'nm', text: f.name, title: f.name }), st, h('div', { class: 'meter-bar thin' }, bar)) };
  });
  const allBar = h('span');
  const status = h('p', { class: 'muted', text: t('Starting…') });
  fill(header(), h('div', { class: 'send-body' },
    h('h1', { text: t('Sending…') }),
    h('div', { class: 'send-meter' }, h('div', { class: 'meter-bar' }, allBar)), status,
    h('ul', { class: 'pick-list sending' }, rows.map((r) => r.li)),
    h('p', { class: 'c-warn small', text: t('Do not close this page until the upload is finished.') })));
  window.onbeforeunload = (e) => { e.preventDefault(); e.returnValue = ''; };
  const fail = (message) => {
    S.busy = false;
    window.onbeforeunload = null;
    pickScreen(t('Sending failed: {0}. Press “Send” to try again.', message));
  };
  const r = await call('POST', '/start', { files: files.map((f) => ({ name: f.name, size: f.size, mtime: f.lastModified ? Math.floor(f.lastModified / 1000) : null })) });
  if (!r.ok) { fail(errOf(r)); return; }
  const t0 = performance.now();
  let doneBytes = 0;
  const show = (cur) => {
    const sent = doneBytes + cur;
    const pct = total ? (sent / total) * 100 : 100;
    allBar.style.setProperty('width', `${pct}%`);
    const secs = (performance.now() - t0) / 1000;
    const speed = secs > 1 ? sent / secs : 0;
    status.textContent = t('{0} of {1}', humanSize(sent), humanSize(total)) +
      (speed ? t(' · {0}/s · {1} left', humanSize(speed), fmtDuration((total - sent) / speed)) : '');
  };
  for (let n = 0; n < rows.length; n++) {
    const row = rows[n];
    const { id } = r.data.uploads[n];
    const size = row.f.size;
    row.st.textContent = t('Uploading…');
    let offset = 0;
    let retries = 0;
    while (offset < size) {
      const end = Math.min(size, offset + Math.min(CHUNK, r.data.chunk || CHUNK));
      try {
        offset = await putChunk(id, offset, row.f.slice(offset, end), (b) => {
          row.bar.style.setProperty('width', `${size ? (b / size) * 100 : 100}%`);
          show(b);
        });
        retries = 0;
      } catch (e) {
        if (e.status === 409 && e.data && typeof e.data.offset === 'number') { offset = e.data.offset; continue; }
        const transient = e.retry || e.status === 429 || (e.status >= 500 && e.status !== 507);
        if (transient && retries < 6) {
          retries++;
          row.st.textContent = t('Connection problem, retry {0}/6…', retries);
          await sleep(1000 * 2 ** (retries - 1));
          continue;
        }
        fail(e.message);
        return;
      }
    }
    let d = await call('POST', `/up/${encodeURIComponent(id)}/done`);
    for (let k = 0; !d.ok && d.retry && k < 6; k++) { await sleep(1000 * 2 ** k); d = await call('POST', `/up/${encodeURIComponent(id)}/done`); }
    if (!d.ok) { fail(errOf(d)); return; }
    doneBytes += size;
    row.bar.style.setProperty('width', '100%');
    row.st.textContent = humanSize(size);
    row.li.classList.add('done');
    show(0);
  }
  let fin = await call('POST', '/finish');
  for (let k = 0; !fin.ok && fin.retry && k < 6; k++) { await sleep(1000 * 2 ** k); fin = await call('POST', '/finish'); }
  window.onbeforeunload = null;
  S.busy = false;
  if (!fin.ok) { fail(errOf(fin)); return; }
  doneScreen({ url: fin.data.url, files: files.length, bytes: total, delete_at: fin.data.delete_at });
}

function doneScreen(d) {
  document.title = t('Files sent — {0}', (S.info && S.info.host) || 'vault');
  const field = h('input', { class: 'field mono', readonly: true, value: d.url, 'aria-label': t('Download link') });
  field.addEventListener('focus', () => field.select());
  const copied = h('span', { class: 'muted small', role: 'status' });
  fill(header(), h('div', { class: 'send-body' },
    h('div', { class: 'send-ok' }, icon('check'), h('h1', { text: t('Files sent') })),
    h('p', { class: 'muted', text: `${tp(d.files, 'file')} · ${humanSize(d.bytes)}` }),
    h('p', { text: t('Download link — send it to anyone:') }),
    h('div', { class: 'link-box' }, field,
      h('button', { class: 'btn primary', type: 'button', onclick: async () => { copied.textContent = await copyText(d.url) ? t('Link copied') : t('Copy failed — select the text and copy it'); } },
        icon('copy'), t('Copy'))),
    copied,
    h('p', { class: 'muted', text: t('Anyone with the link can download the files until {0}. After that they are deleted.', fmtDateTime(d.delete_at)) }),
    h('p', {}, h('a', { class: 'btn', href: d.url, target: '_blank', rel: 'noopener' }, icon('external'), t('Open the download page')))));
}

// ------------------------------------------------------------------ запуск --
(async () => {
  applyTheme(getTheme());
  fill(header(), h('div', { class: 'send-body' }, h('p', { class: 'muted', text: t('Loading…') })));
  const r = await call('GET', '');
  if (!r.ok) { errorScreen(errOf(r)); return; }
  S.info = r.data;
  if (r.data.state === 'done') doneScreen(r.data);
  else if (r.data.state === 'busy') busyScreen();
  else pickScreen();
})();
