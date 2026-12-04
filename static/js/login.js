// Экран входа в стиле терминала Linux: загрузка «системы», затем login: / Password:.
import { h, api, sleep, fmtDateTime, qrSvg, keyGroups, recoveryText, copyText } from './util.js';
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

function setSecret(on, opts = {}) {
  input.type = on ? 'password' : 'text';
  input.classList.toggle('secret', on);
  input.setAttribute('aria-label', opts.aria || (on ? t('Password') : t('Login')));
  input.setAttribute('inputmode', opts.inputmode || 'text');
  input.setAttribute('autocomplete', opts.autocomplete || 'off');
  fakeCursor.hidden = !on;
}
/** opts: aria (подпись для экранного диктора), inputmode, autocomplete — для поля кода. */
function ask(label, secret = false, opts = {}) {
  return new Promise((resolve) => {
    S.asking = { label, secret, resolve };
    promptEl.replaceChildren(sp(label));
    setSecret(secret, opts);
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
    if (me.data.reason === '2fa_required') {
      println(sp(t('Administrators now sign in with a code from an authenticator app. Log in to set it up.'), 'c-warn'));
      blank();
    }
    println(sp(t('Authorized access only.'), 'c-dim'));
    blank();
  }
  S.fast = false;
  return me.data;
}

const lockWait = (sec) => (sec < 60 ? t('{0} s', sec) : t('{0} min', Math.ceil(sec / 60)));

/** login: / Password: до успешного входа (и код из приложения, если он включён). */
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
    if (r && r.ok && r.data.need) {
      if (await secondStep(host, name.trim(), r.data)) return;
      continue;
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
      const wait = lockWait(r.data.retry_after || 60);
      println(sp(r.data.error === 'account_locked'
        ? t('Too many failed attempts for this account. Try again in {0}.', wait)
        : t('Too many failed login attempts. Try again in {0}.', wait), 'c-err'));
    } else if (r) {
      println(sp(t('login: server error {0}', r.status), 'c-err'));
    }
  }
}

// ------------------------------------------------ код из приложения --
// Как PAM google-authenticator: после пароля — «Verification code:». Администратор без кода
// сначала настраивает приложение: QR-код, ключ для ручного ввода, проверочный код, запасные коды.

/** Второй шаг входа. true — вход выполнен, false — вернуться к login:. */
async function secondStep(host, user, data) {
  const setup = data.need === 'setup';
  blank();
  if (setup) showSetup(data);
  else println(sp(t('Enter the 6-digit code from your authenticator app, or one of your recovery codes.'), 'c-dim'));
  for (;;) {
    const code = await ask(t('Verification code: '), false, {
      aria: t('Verification code'), inputmode: setup ? 'numeric' : 'text', autocomplete: 'one-time-code',
    });
    if (code === null) { blank(); return false; }
    if (!code.trim()) continue;
    let r;
    try {
      r = await api('/api/login/code', { method: 'POST', body: { code: code.trim() } });
    } catch (e) {
      println(sp(t('login: {0}', e.message), 'c-err'));
      continue;
    }
    if (r.ok) {
      if (r.data.recovery_codes) await showRecoveryCodes(r.data.recovery_codes, user, host);
      if (r.data.recovery_left != null) {
        blank();
        println(sp(t('You signed in with a recovery code. Recovery codes left: {0}.', r.data.recovery_left), 'c-warn'));
        println(sp(t('Lost your phone? Set up the app on a new one: account menu → Two-factor authentication.'), 'c-dim'));
      }
      return true;
    }
    if (r.status === 401 && r.data.error === 'bad_code') {
      await sleep(400);
      println(t('Invalid code'));
      if (setup) println(sp(t('Check that the time on your phone is set automatically, then enter the code the app shows now.'), 'c-dim'));
      continue;
    }
    blank();
    if (r.status === 401) {
      println(sp(r.data.too_many ? t('Too many wrong codes. Log in again.') : t('Too much time has passed. Log in again.'), 'c-err'));
    } else if (r.status === 429) {
      const wait = lockWait(r.data.retry_after || 60);
      println(sp(r.data.error === 'account_locked'
        ? t('Too many wrong codes for this account. Try again in {0}.', wait)
        : t('Too many failed login attempts. Try again in {0}.', wait), 'c-err'));
      if (r.data.error === 'account_locked') continue;
    } else {
      println(sp(t('login: server error {0}', r.status), 'c-err'));
      continue;
    }
    blank();
    return false;
  }
}

const touch = window.matchMedia('(pointer: coarse)').matches;
const termBtn = (label, onclick) => h('button', {
  type: 'button', class: 'term-btn', onclick: (e) => { e.stopPropagation(); onclick(e); focusInput(); },
}, label);
async function copied(btn, text) {
  if (!(await copyText(text))) return;
  const old = btn.textContent;
  btn.textContent = t('Copied');
  setTimeout(() => { btn.textContent = old; }, 1500);
}

function showSetup(data) {
  println(sp('[ '), sp('WARN', 'c-warn'), sp(' ] '), sp(t('Administrators sign in with a code from an authenticator app. Set it up now — it takes a minute.'), 'c-warn'));
  blank();
  println(t(' 1. Install an authenticator app on your phone: Google Authenticator, Microsoft Authenticator, Aegis, 2FAS or any other.'));
  println(t(' 2. In the app, add an account and scan this QR code:'));
  if (data.qr) println(h('span', { class: 'qr-box' }, qrSvg(data.qr, t('QR code for the authenticator app'))));
  const key = keyGroups(data.secret);
  println('    ', sp(data.qr ? t('Cannot scan? Enter this key in the app:') : t('Enter this key in the app:'), 'c-dim'), ' ', sp(key, 'c-bold'), ' ',
    termBtn(t('Copy'), (e) => copied(e.currentTarget, data.secret)));
  if (touch) {
    println('    ', sp(t('On this phone?'), 'c-dim'), ' ',
      h('a', { class: 'term-link', href: data.uri, onclick: (e) => e.stopPropagation() }, t('Open in the authenticator app')));
  }
  println(t(' 3. Enter the 6-digit code that the app shows for {0}.', `${data.issuer}: ${data.account}`));
  scrollDown();
}

async function showRecoveryCodes(codes, user, host) {
  blank();
  println(sp('[  '), sp('OK', 'c-ok'), sp('  ] '), t('Two-factor authentication is on.'));
  blank();
  println(t('Recovery codes. If you lose your phone, each of them works once instead of the code from the app:'));
  for (let i = 0; i < codes.length; i += 2) println('    ', sp(codes[i], 'c-bold'), '    ', sp(codes[i + 1] || '', 'c-bold'));
  const text = recoveryText(codes, user, host);
  println('    ', termBtn(t('Copy'), (e) => copied(e.currentTarget, text)), ' ',
    termBtn(t('Download'), () => saveFile(text, `vault-recovery-${user}.txt`)));
  println(sp(t('Save them now in a password manager or on paper: they are shown only once.'), 'c-warn'));
  blank();
  await ask(t('Saved? Press Enter to continue.'));
}

function saveFile(text, name) {
  const url = URL.createObjectURL(new Blob([text], { type: 'text/plain' }));
  const a = h('a', { href: url, download: name, hidden: true });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10000);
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
