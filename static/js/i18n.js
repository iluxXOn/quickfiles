// Язык интерфейса: английский по умолчанию, русский — по переключателю.
// Строки в коде пишутся по-английски: t('Folder “{0}” created', name).
// Перевод берётся из lang-ru.js по английскому тексту; нет перевода — показывается английский.
import RU from './lang-ru.js';

export const LANGS = [['en', 'English'], ['ru', 'Русский']];
const KEY = 'vault.lang';

function stored() {
  try { return localStorage.getItem(KEY); } catch { return null; }
}
// Сайт — английский, пока не выбран русский. Страницы для гостей (data-lang-auto) — по языку браузера.
const pref = stored();
const auto = document.documentElement.hasAttribute('data-lang-auto') && /^ru\b/i.test(navigator.language || '');
export const lang = pref === 'ru' || pref === 'en' ? pref : (auto ? 'ru' : 'en');
document.documentElement.lang = lang;

/** Сменить язык: запоминается в браузере, страница перезагружается (вход сохраняется). */
export function setLang(l) {
  try { localStorage.setItem(KEY, l); } catch { /* приватный режим — только до перезагрузки */ }
  location.reload();
}

const fill = (s, args) => s.replace(/\{(\d+)\}/g, (m, i) => (args[i] === undefined ? m : String(args[i])));

/** t('Deleted {0}', what) — перевод с подстановкой. */
export function t(s, ...args) {
  const out = (lang === 'ru' && RU[s]) || s;
  return args.length ? fill(out, args) : out;
}

/** tn('Saved to {0}.', h('code', ...)) — то же, но подставляет DOM-узлы: возвращает массив для h(). */
export function tn(s, ...args) {
  const out = (lang === 'ru' && RU[s]) || s;
  return out.split(/\{(\d+)\}/).map((part, i) => (i % 2 ? args[+part] : part)).filter((p) => p !== '');
}

// Множественное число: tp(5, 'file') -> «5 files» / «5 файлов».
const PLURALS = {
  file: ['file', 'files', 'файл', 'файла', 'файлов'],
  item: ['item', 'items', 'элемент', 'элемента', 'элементов'],
  day: ['day', 'days', 'день', 'дня', 'дней'],
  attempt: ['attempt', 'attempts', 'попытка', 'попытки', 'попыток'],
  download: ['download', 'downloads', 'скачивание', 'скачивания', 'скачиваний'],
  upload: ['upload', 'uploads', 'файл', 'файла', 'файлов'],
  hidden: ['hidden file', 'hidden files', 'скрытый файл', 'скрытых файла', 'скрытых файлов'],
  session: ['session', 'sessions', 'сеанс', 'сеанса', 'сеансов'],
};
export function tp(n, key) {
  const f = PLURALS[key];
  if (lang !== 'ru') return `${n} ${n === 1 ? f[0] : f[1]}`;
  const n10 = n % 10;
  const n100 = n % 100;
  const word = n10 === 1 && n100 !== 11 ? f[2] : n10 >= 2 && n10 <= 4 && (n100 < 12 || n100 > 14) ? f[3] : f[4];
  return `${n} ${word}`;
}

/** Кавычки вокруг имени: “name” / «name». */
export const quote = (s) => (lang === 'ru' ? `«${s}»` : `“${s}”`);
