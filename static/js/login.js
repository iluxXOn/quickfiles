// Экран входа в стиле терминала Linux: загрузка «системы», затем login: / Password:.
import { h, api, sleep, fmtDateTime } from './util.js';
import { t, tp, lang, setLang, LANGS } from './i18n.js';

const term = document.getElementById('term');
const out = document.getElementById('out');
const lineEl = document.getElementById('line');
const promptEl = document.getElementById('prompt');
const input = document.getElementById('cmd');
const fakeCursor = document.getElementById('fake-cursor');

const S = { asking: null, fast: false, active: true };
const sp = (text, cls) => h('span', { class: cls, text });
/** 'Mounted *file storage*.' -> текст, где *…* выделено классом cls. */
const rich = (s, cls = 'c-bold') => s.split('*').map((part, i) => (i % 2 ? sp(part, cls) : part));
function println(...parts) {
  const d = h('div', { class: 'ln' }, ...parts);
  out.append(d);
  return d;
}
const blank = () => println('');
const pause = (ms) => sleep(S.fast ? 0 : ms);
function scrollDown() { window.scrollTo(0, document.documentElement.scrollHeight); }
function focusInput() { if (S.active && !lineEl.hidden) input.focus({ preventScroll: true }); }

function setSecret(on) {
  input.type = on ? 'password' : 'text';
  input.classList.toggle('secret', on);
  input.setAttribute('aria-label', on ? t('Password') : t('Login'));
  fakeCursor.hidden = !on;
}
function ask(label, secret = false) {
  return new Promise((resolve) => {
    S.asking = { label, secret, resolve };
    promptEl.replaceChildren(sp(label));
    setSecret(secret);
    input.value = '';
    lineEl.hidden = false;
    lineEl.classList.remove('busy');
    focusInput();
    scrollDown();
  });
}
function answer(value) {
  const a = S.asking;
  if (!a) return;
  S.asking = null;
  const d = println(sp(a.label));
  if (value === null) d.append(sp('^C'));
  else if (!a.secret) d.append(sp(value));
  input.value = '';
  setSecret(false);
  lineEl.classList.add('busy');
  a.resolve(value);
}

input.addEventListener('keydown', (e) => {
  if (e.isComposing) return;
  if (e.key === 'Enter') { e.preventDefault(); answer(input.value); return; }
  if (e.ctrlKey && !e.altKey && !e.metaKey) {
    const k = e.key.toLowerCase();
    if (k === 'c' && !window.getSelection().toString()) { e.preventDefault(); answer(null); }
    if (k === 'u') { e.preventDefault(); input.value = ''; }
  }
});
term.addEventListener('click', () => { if (!window.getSelection().toString()) focusInput(); });

// Переключатель языка в углу экрана входа: EN | RU.
const langSwitch = h('nav', { class: 'lang-switch', 'aria-label': 'Language / Язык' },
  LANGS.map(([code, name]) => h('button', {
    type: 'button', class: code === lang ? 'on' : null, title: name, 'aria-pressed': String(code === lang),
    onclick: (e) => { e.stopPropagation(); if (code !== lang) setLang(code); },
  }, code.toUpperCase())));
term.append(langSwitch);
term.setAttribute('aria-label', t('Login'));
input.setAttribute('aria-label', t('Login'));
document.addEventListener('keydown', () => { if (S.active && !S.asking) S.fast = true; });
input.addEventListener('focus', () => setTimeout(scrollDown, 50));

export function show() {
  S.active = true;
  term.hidden = false;
  document.body.classList.add('in-term');
}
export function hide() {
  S.active = false;
  term.hidden = true;
  lineEl.hidden = true;
  document.body.classList.remove('in-term');
}
/** Новый «экран входа»: как getty после logout — прежний вывод не виден. */
export function reset(host, message) {
  out.replaceChildren();
  if (message) { println(sp(message, 'c-warn')); blank(); }
  println(sp('vaultOS 2.0 ', 'c-bold'), sp(`${host} tty1`, 'c-dim'));
  blank();
}

/** Анимация загрузки. Возвращает ответ /api/me или null, если сервер недоступен. */
export async function boot() {
  show();
  if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) S.fast = true;
  const meP = api('/api/me').catch(() => null);
  const secure = location.protocol === 'https:';
  const ok = () => [sp('[  '), sp('OK', 'c-ok'), sp('  ] ')];
  const steps = [
    [...ok(), ...rich(t('Reached target *Network*.'))],
    secure
      ? [...ok(), ...rich(t('Established *TLS* connection to {0}.', location.host))]
      : [sp('[ '), sp('WARN', 'c-warn'), sp(' ] '), ...rich(t('Connection is *not encrypted* (plain HTTP).'), 'c-warn')],
    [...ok(), ...rich(t('Mounted *file storage*.'))],
    [...ok(), ...rich(t('Started *vault file manager*.'))],
  ];
  for (const s of steps) { println(...s); await pause(110); }
  const me = await meP;
  await pause(160);
  blank();
  if (!me || !me.ok) {
    println(sp(t('[FAILED] Cannot reach the vault server. Reload the page to retry.'), 'c-err'));
    return null;
  }
  if (!me.data.authed) {
    println(sp('vaultOS 2.0 ', 'c-bold'), sp(`${me.data.host} tty1`, 'c-dim'));
    blank();
    println(sp(t('Authorized access only.'), 'c-dim'));
    blank();
  }
  S.fast = false;
  return me.data;
}

/** login: / Password: до успешного входа. */
export async function loginLoop(host) {
  show();
  document.title = t('{0} login', host);
  for (;;) {
    const name = await ask(t('{0} login: ', host));
    if (name === null || !name.trim()) continue;
    const pw = await ask(t('Password: '), true);
    if (pw === null) continue;
    const t0 = performance.now();
    let r = null;
    try {
      r = pw ? await api('/api/login', { method: 'POST', body: { username: name.trim(), password: pw } }) : { status: 401, data: {} };
    } catch (e) {
      println(sp(t('login: {0}', e.message), 'c-err'));
    }
    if (r && r.ok) return;
    if (r && r.status === 401) {
      await sleep(Math.max(0, 900 - (performance.now() - t0)));
      blank();
      println(t('Login incorrect'));
      const left = r.data.attempts_left;
      if (left != null && left <= 2) {
        println(sp(left === 0 ? t('No attempts left — login from your address is locked for a while.')
          : t('{0} left before a temporary lock.', tp(left, 'attempt')), 'c-dim'));
      }
    } else if (r && r.status === 429) {
      blank();
      const sec = r.data.retry_after || 60;
      const wait = sec < 60 ? t('{0} s', sec) : t('{0} min', Math.ceil(sec / 60));
      println(sp(r.data.error === 'account_locked'
        ? t('Too many failed attempts for this account. Try again in {0}.', wait)
        : t('Too many failed login attempts. Try again in {0}.', wait), 'c-err'));
    } else if (r) {
      println(sp(t('login: server error {0}', r.status), 'c-err'));
    }
  }
}

/** Короткое приветствие перед переходом в файловый менеджер. */
export async function welcome(me) {
  blank();
  const last = Array.isArray(me.prev_login) && me.prev_login[0]
    ? (me.prev_login[1] ? t('Last login: {0} from {1}', fmtDateTime(me.prev_login[0]), me.prev_login[1]) : t('Last login: {0}', fmtDateTime(me.prev_login[0])))
    : t('First login — welcome!');
  println(sp(last, 'c-dim'));
  println(sp(`${me.user}@${me.host}`, 'p-user'), ':', sp('~', 'p-path'), '$ ', sp('startx', ''));
  scrollDown();
  await sleep(450);
}
