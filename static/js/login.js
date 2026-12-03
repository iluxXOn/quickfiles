// Экран входа в стиле терминала Linux: загрузка «системы», затем login: / Password:.
import { h, api, sleep, plural } from './util.js';

const term = document.getElementById('term');
const out = document.getElementById('out');
const lineEl = document.getElementById('line');
const promptEl = document.getElementById('prompt');
const input = document.getElementById('cmd');
const fakeCursor = document.getElementById('fake-cursor');

const S = { asking: null, fast: false, active: true };
const sp = (text, cls) => h('span', { class: cls, text });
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
  input.setAttribute('aria-label', on ? 'Пароль' : 'Логин');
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
    [...ok(), 'Подключение к ', sp('сети', 'c-bold'), ' установлено.'],
    secure
      ? [...ok(), 'Защищённое соединение ', sp('TLS', 'c-bold'), ` с ${location.host}.`]
      : [sp('[ '), sp('WARN', 'c-warn'), sp(' ] '), 'Соединение ', sp('не зашифровано', 'c-warn'), ' (обычный HTTP).'],
    [...ok(), 'Подключено ', sp('файловое хранилище', 'c-bold'), '.'],
    [...ok(), 'Запущен ', sp('файловый менеджер', 'c-bold'), '.'],
  ];
  for (const s of steps) { println(...s); await pause(110); }
  const me = await meP;
  await pause(160);
  blank();
  if (!me || !me.ok) {
    println(sp('[FAILED] Сервер хранилища не отвечает. Обновите страницу, чтобы попробовать снова.', 'c-err'));
    return null;
  }
  if (!me.data.authed) {
    println(sp('vaultOS 2.0 ', 'c-bold'), sp(`${me.data.host} tty1`, 'c-dim'));
    blank();
    println(sp('Вход только для своих.', 'c-dim'));
    blank();
  }
  S.fast = false;
  return me.data;
}

/** login: / Password: до успешного входа. */
export async function loginLoop(host) {
  show();
  document.title = `${host} — вход`;
  for (;;) {
    const name = await ask(`${host} логин: `);
    if (name === null || !name.trim()) continue;
    const pw = await ask('Пароль: ', true);
    if (pw === null) continue;
    const t0 = performance.now();
    let r = null;
    try {
      r = pw ? await api('/api/login', { method: 'POST', body: { username: name.trim(), password: pw } }) : { status: 401, data: {} };
    } catch (e) {
      println(sp(`Вход: ${e.message}`, 'c-err'));
    }
    if (r && r.ok) return;
    if (r && r.status === 401) {
      await sleep(Math.max(0, 900 - (performance.now() - t0)));
      blank();
      println('Неверный логин или пароль');
      const left = r.data.attempts_left;
      if (left != null && left <= 2) {
        println(sp(left === 0 ? 'Попыток не осталось — вход с вашего адреса временно заблокирован.'
          : `До временной блокировки: ${plural(left, 'попытка', 'попытки', 'попыток')}.`, 'c-dim'));
      }
    } else if (r && r.status === 429) {
      blank();
      const sec = r.data.retry_after || 60;
      println(sp(`Слишком много неудачных попыток. Попробуйте через ${sec < 60 ? sec + ' с' : Math.ceil(sec / 60) + ' мин'}.`, 'c-err'));
    } else if (r) {
      println(sp(`Вход: ошибка сервера (${r.status})`, 'c-err'));
    }
  }
}

/** Короткое приветствие перед переходом в файловый менеджер. */
export async function welcome(me) {
  blank();
  const last = Array.isArray(me.prev_login) && me.prev_login[0]
    ? `Последний вход: ${new Date(me.prev_login[0] * 1000).toLocaleString('ru-RU')}${me.prev_login[1] ? ' с адреса ' + me.prev_login[1] : ''}`
    : 'Первый вход — добро пожаловать!';
  println(sp(last, 'c-dim'));
  println(sp(`${me.user}@${me.host}`, 'p-user'), ':', sp('~', 'p-path'), '$ ', sp('startx', ''));
  scrollDown();
  await sleep(450);
}
