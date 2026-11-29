/* vault — терминал в браузере. Без зависимостей. */
'use strict';
(() => {
  const out = document.getElementById('out');
  const lineEl = document.getElementById('line');
  const promptEl = document.getElementById('prompt');
  const input = document.getElementById('cmd');
  const fakeCursor = document.getElementById('fake-cursor');
  const dropEl = document.getElementById('drop');
  const dropPath = document.getElementById('drop-path');
  const coarse = window.matchMedia('(pointer: coarse)').matches;
  const narrow = () => window.matchMedia('(max-width: 600px)').matches;

  const CHUNK = 8 * 1024 * 1024; // размер куска при загрузке
  const S = {
    mode: 'boot',          // boot | login | shell | lost
    user: '',
    host: 'vault',
    perms: '----',         // rwda
    home: '',
    cwd: [],               // текущая папка: сегменты от корня пользователя (~)
    oldCwd: null,
    history: [],
    hIndex: 0,
    draft: '',
    busy: false,
    fast: false,
    asking: null,          // активный вопрос (пароль, подтверждение)
    abort: null,           // отмена текущей операции (Ctrl+C)
    xhr: null,
    dirCache: new Map(),
  };
  const can = (p) => S.perms.includes(p) || S.perms.includes('a');
  const isAdmin = () => S.perms.includes('a');
  const PERM_WORDS = { r: 'download', w: 'upload', d: 'delete', a: 'admin' };
  const permWords = (p = S.perms) => [...'rwda'].filter((c) => p.includes(c)).map((c) => PERM_WORDS[c]).join(', ');

  const THEMES = ['default', 'matrix', 'amber'];
  const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const DAY = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];

  // ------------------------------------------------------------ storage --
  const store = {
    get(k, area = localStorage) { try { return JSON.parse(area.getItem('vault.' + k)); } catch { return null; } },
    set(k, v, area = localStorage) { try { area.setItem('vault.' + k, JSON.stringify(v)); } catch { /* ignore */ } },
    del(k, area = localStorage) { try { area.removeItem('vault.' + k); } catch { /* ignore */ } },
  };
  const sess = () => { try { return sessionStorage; } catch { return null; } };

  // ---------------------------------------------------------------- DOM --
  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  const sp = (text, cls) => el('span', cls, text);
  function println(...parts) {
    const d = el('div', 'ln');
    for (const p of parts) d.append(typeof p === 'string' ? document.createTextNode(p) : p);
    out.append(d);
    return d;
  }
  const err = (text) => println(sp(text, 'c-err'));
  const dim = (text) => println(sp(text, 'c-dim'));
  const blank = () => println('');
  const sleep = (ms) => new Promise((r) => setTimeout(r, S.fast ? 0 : ms));
  function scrollDown() { window.scrollTo(0, document.documentElement.scrollHeight); }
  function focusInput() { if (S.mode !== 'boot') input.focus({ preventScroll: true }); }
  function cmdButton(label, onClick, cls = 'c-ok') {
    const b = el('button', 'cmdlink ' + cls, label);
    b.type = 'button';
    b.addEventListener('click', onClick);
    return b;
  }
  const yes = (a) => /^(y|yes|д|да)$/i.test((a || '').trim());
  const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;

  // -------------------------------------------------------------- paths --
  const pathLabel = (segs = S.cwd) => '~' + (segs.length ? '/' + segs.join('/') : '');
  function resolvePath(p) {
    if (p == null || p === '') return [...S.cwd];
    let rest = p;
    let segs;
    if (rest.startsWith('~')) { segs = []; rest = rest.slice(1); }
    else if (rest.startsWith('/')) { segs = []; }
    else segs = [...S.cwd];
    for (const part of rest.split('/')) {
      if (!part || part === '.') continue;
      if (part === '..') segs.pop(); else segs.push(part);
    }
    return segs;
  }
  function relLabel(segs) {
    const inCwd = S.cwd.every((s, i) => segs[i] === s) && segs.length > S.cwd.length;
    return inCwd ? segs.slice(S.cwd.length).join('/') : pathLabel(segs);
  }
  const shq = (s) => (/^[\w@%+=:,./~-]+$/.test(s) ? s : `'${s.replace(/'/g, `'\\''`)}'`);
  const qs = (segs) => encodeURIComponent(segs.join('/'));
  const dlUrl = (segs) => '/dl/' + segs.map(encodeURIComponent).join('/');

  // ------------------------------------------------------------- format --
  function humanSize(n) {
    if (n == null) return '-';
    const u = ['', 'K', 'M', 'G', 'T', 'P'];
    let v = n;
    let i = 0;
    while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
    if (i === 0) return String(Math.round(n));
    return (v < 10 ? (Math.ceil(v * 10) / 10).toFixed(1) : String(Math.ceil(v))) + u[i];
  }
  const bytes = (n) => (n < 1024 ? `${n}B` : humanSize(n)); // для загрузки: 21B, а не просто 21
  const pad2 = (n) => String(n).padStart(2, '0');
  function lsDate(ts) {
    const d = new Date(ts * 1000);
    const dd = String(d.getDate()).padStart(2, ' ');
    const recent = Math.abs(Date.now() - d.getTime()) < 182 * 86400e3;
    return `${MON[d.getMonth()]} ${dd} ` + (recent ? `${pad2(d.getHours())}:${pad2(d.getMinutes())}` : ` ${d.getFullYear()}`);
  }
  function longDate(d = new Date()) {
    return `${DAY[d.getDay()]} ${MON[d.getMonth()]} ${String(d.getDate()).padStart(2, ' ')} ` +
      `${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())} ${d.getFullYear()}`;
  }
  const fmtWait = (sec) => (sec < 60 ? `${sec} s` : `${Math.ceil(sec / 60)} min`);
  function fmtDuration(s) {
    if (!isFinite(s)) return '?';
    if (s < 1) return '<1s';
    if (s < 60) return `${Math.round(s)}s`;
    if (s < 3600) return `${Math.floor(s / 60)}m ${pad2(Math.round(s % 60))}s`;
    return `${Math.floor(s / 3600)}h ${pad2(Math.floor((s % 3600) / 60))}m`;
  }

  const EXT = {};
  const addExt = (cls, list) => list.split(' ').forEach((e) => { EXT[e] = cls; });
  addExt('c-archive', 'zip tar gz tgz bz2 xz zst 7z rar iso img dmg deb rpm apk jar war lz lzma cab');
  addExt('c-media', 'jpg jpeg png gif webp bmp svg heic heif tif tiff ico raw psd mp4 mkv avi mov webm m4v wmv flv mpg mpeg');
  addExt('c-audio', 'mp3 flac wav ogg oga m4a aac opus wma');
  addExt('c-exe', 'exe msi sh bin run appimage bat cmd ps1');
  function fileClass(name) {
    const m = /\.([^.]+)$/.exec(name);
    return (m && EXT[m[1].toLowerCase()]) || '';
  }

  // ---------------------------------------------------------------- API --
  class AuthLost extends Error {}
  async function api(url, { method = 'GET', body } = {}) {
    const headers = { Accept: 'application/json' };
    if (method !== 'GET') headers['X-Vault'] = '1';
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    let res;
    try {
      res = await fetch(url, {
        method, headers, credentials: 'same-origin', cache: 'no-store',
        body: body !== undefined ? JSON.stringify(body) : undefined,
      });
    } catch {
      throw new Error('connection to server lost');
    }
    let data = {};
    try { data = await res.json(); } catch { /* not json */ }
    if (res.status === 401 && S.mode === 'shell') {
      S.mode = 'lost';
      throw new AuthLost();
    }
    return { ok: res.ok, status: res.status, data };
  }
  const errText = (r) => r.data.error || `server error ${r.status}`;
  async function listDir(segs) {
    const key = segs.join('/');
    const hit = S.dirCache.get(key);
    if (hit && Date.now() - hit.t < 10000) return hit;
    const r = await api('/api/ls?path=' + qs(segs));
    if (!r.ok) return { error: errText(r) };
    const v = { t: Date.now(), ...r.data };
    S.dirCache.set(key, v);
    return v;
  }
  async function statPath(segs) {
    const r = await api('/api/stat?path=' + qs(segs));
    return r.ok ? r.data : { error: errText(r) };
  }
  async function checkCwd() {
    if (!S.cwd.length) return;
    const st = await statPath(S.cwd);
    if (st.error || st.type !== 'dir') {
      dim(`(current folder is gone, back to ~)`);
      S.cwd = [];
    }
  }

  // ------------------------------------------------- prompt / questions --
  function promptParts() {
    return [sp(`${S.user}@${S.host}`, 'p-user'), sp(':'), sp(pathLabel(), 'p-path'), sp(isAdmin() ? '# ' : '$ ')];
  }
  function renderPrompt() {
    if (S.asking || S.mode !== 'shell') return;
    promptEl.replaceChildren(...promptParts());
    document.title = `${S.user}@${S.host}: ${pathLabel()}`;
  }
  function echo(text) {
    const d = println(...promptParts());
    if (text) d.append(sp(text));
    return d;
  }
  function setSecret(on) {
    input.type = on ? 'password' : 'text';
    input.classList.toggle('secret', on);
    input.setAttribute('aria-label', on ? 'Password' : 'Command input');
    fakeCursor.hidden = !on;
  }
  function setBusy(b) {
    S.busy = b;
    lineEl.classList.toggle('busy', b && !S.asking);
  }
  // Вопрос пользователю прямо в терминале (логин, пароль, подтверждение). null — Ctrl+C.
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
    lineEl.classList.toggle('busy', S.busy);
    a.resolve(value);
  }
  async function askNewPassword(label = 'New password: ') {
    for (let i = 0; i < 3; i++) {
      const a = await ask(label, true);
      if (a === null) return null;
      if (a.length < 8) { err('BAD PASSWORD: it is shorter than 8 characters'); continue; }
      const b = await ask('Retype new password: ', true);
      if (b === null) return null;
      if (a !== b) { err('Sorry, passwords do not match.'); continue; }
      return a;
    }
    err('passwd: have exhausted maximum number of retries');
    return null;
  }

  // ------------------------------------------------------------ parsing --
  // Разбор строки как в bash: кавычки, экранирование, ; && ||
  function parse(line) {
    const cmds = [];
    let argv = [];
    let cur = '';
    let has = false;
    let q = null;
    const pushTok = () => { if (has) argv.push(cur); cur = ''; has = false; };
    const pushCmd = (op) => { pushTok(); if (argv.length) cmds.push({ argv, op }); argv = []; };
    for (let i = 0; i < line.length; i++) {
      const c = line[i];
      if (q) {
        if (c === q) q = null;
        else if (c === '\\' && q === '"' && i + 1 < line.length && '"\\$`'.includes(line[i + 1])) cur += line[++i];
        else cur += c;
        continue;
      }
      if (c === '"' || c === "'") { q = c; has = true; continue; }
      if (c === '\\') { if (i + 1 < line.length) { cur += line[++i]; has = true; } continue; }
      if (c === ' ' || c === '\t') { pushTok(); continue; }
      if (c === '#' && !has) break;
      if (c === ';') { pushCmd(';'); continue; }
      if (c === '&' && line[i + 1] === '&') { i++; pushCmd('&&'); continue; }
      if (c === '|' && line[i + 1] === '|') { i++; pushCmd('||'); continue; }
      if (c === '|') throw new Error('pipes are not supported here');
      if (c === '>' || c === '<') throw new Error('redirection is not supported here');
      cur += c;
      has = true;
    }
    if (q) throw new Error(`unexpected EOF while looking for matching \`${q}'`);
    pushCmd(null);
    return cmds;
  }
  // флаги: -rf, значения: -p rw / -prw (буквы из valued)
  function getopt(args, valued = '') {
    const flags = new Set();
    const vals = {};
    const pos = [];
    let end = false;
    for (let i = 0; i < args.length; i++) {
      const a = args[i];
      if (!end && a === '--') { end = true; continue; }
      if (!end && a.startsWith('--') && a.length > 2) { flags.add(a); continue; }
      if (!end && a.startsWith('-') && a.length > 1) {
        for (let j = 1; j < a.length; j++) {
          if (valued.includes(a[j])) { vals[a[j]] = a.slice(j + 1) || (args[++i] ?? ''); break; }
          flags.add(a[j]);
        }
        continue;
      }
      pos.push(a);
    }
    return { flags, vals, pos };
  }
  const isGlob = (s) => /[*?]/.test(s);
  function globRe(pat) {
    const src = pat.replace(/[.+^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*').replace(/\?/g, '.');
    return new RegExp('^' + src + '$');
  }
  // раскрывает шаблоны вида *.zip или photos/*.jpg в список целей
  async function expand(args, cmdName) {
    const targets = [];
    let ok = true;
    for (const a of args) {
      if (!isGlob(a)) { targets.push({ segs: resolvePath(a), label: a }); continue; }
      const cut = a.lastIndexOf('/');
      const dirPart = cut >= 0 ? a.slice(0, cut) || '/' : '';
      const pat = a.slice(cut + 1);
      if (isGlob(dirPart)) { err(`${cmdName}: ${a}: wildcards are supported in file names only`); ok = false; continue; }
      const base = resolvePath(dirPart);
      const r = await listDir(base);
      const re = globRe(pat);
      const hits = r.error ? [] : r.kind === 'dir' ? r.entries.filter((e) => re.test(e.name)) : [];
      if (!hits.length) { err(`${cmdName}: ${a}: No such file or directory`); ok = false; continue; }
      for (const e of hits) {
        targets.push({ segs: [...base, e.name], label: (cut >= 0 ? a.slice(0, cut + 1) : '') + e.name, entry: e });
      }
    }
    return { targets, ok };
  }

  // -------------------------------------------------------------- names --
  function nameNode(segs, entry, label) {
    const isDir = entry.type === 'dir';
    const text = (label ?? entry.name) + (isDir ? '/' : '');
    const cls = isDir ? 'c-dir' : fileClass(entry.name);
    if (!isDir && !can('r')) return sp(text, cls); // без права скачивания — просто имя
    const a = el('a', 'nm ' + cls, text);
    if (isDir) {
      a.href = '#';
      a.title = 'open folder';
      a.addEventListener('click', (e) => { e.preventDefault(); runCommand(`cd ${shq(relLabel(segs))} && ls -l`, { fromClick: true }); });
    } else {
      a.href = dlUrl(segs);
      a.title = `download ${entry.name}`;
      a.addEventListener('click', (e) => { e.preventDefault(); runCommand(`get ${shq(relLabel(segs))}`, { fromClick: true }); });
    }
    return a;
  }
  function renderLong(items, total) {
    if (total) {
      const sum = items.reduce((acc, { entry }) => acc + (entry.size || 0), 0);
      println(`total ${humanSize(sum)}`);
    }
    if (!items.length) return;
    const g = el('div', 'ls-long');
    for (const { entry, segs, label } of items) {
      const name = sp(null, 'col-name');
      name.append(nameNode(segs, entry, label));
      g.append(
        sp(entry.mode, 'col-mode c-dim'),
        sp(entry.type === 'dir' ? '-' : humanSize(entry.size), 'col-size'),
        sp(lsDate(entry.mtime), 'col-date c-dim'),
        name,
      );
    }
    out.append(g);
  }
  function renderGrid(items) {
    if (!items.length) return;
    const g = el('div', 'ls-grid');
    const w = Math.min(36, Math.max(...items.map(({ entry, label }) => (label ?? entry.name).length + 1)));
    g.style.setProperty('--colw', `${w + 2}ch`);
    for (const { entry, segs, label } of items) {
      const cell = sp(null);
      cell.append(nameNode(segs, entry, label));
      g.append(cell);
    }
    out.append(g);
  }
  function renderTable(head, rows) {
    const g = el('div', 'tbl');
    g.style.setProperty('--cols', String(head.length));
    head.forEach((h) => g.append(sp(h, 'c-dim')));
    rows.forEach((r) => r.forEach((c) => g.append(typeof c === 'string' ? sp(c) : c)));
    out.append(g);
  }

  // ------------------------------------------------------------- upload --
  // Окно выбора файлов. Открывается СРАЗУ (до любых await) — браузер разрешает это
  // только в ответ на действие пользователя (Enter, клик).
  function pickFiles(folder) {
    return new Promise((resolve) => {
      const picker = el('input');
      picker.type = 'file';
      picker.multiple = true;
      if (folder) picker.webkitdirectory = true;
      picker.hidden = true;
      document.body.append(picker);
      let done = false;
      const finish = (files) => {
        if (done) return;
        done = true;
        picker.remove();
        S.abort = null;
        resolve(files);
      };
      picker.addEventListener('change', () => finish([...picker.files].map((f) => ({
        file: f, rel: (folder && f.webkitRelativePath) || f.name,
      }))));
      picker.addEventListener('cancel', () => finish(null));
      S.abort = () => finish(null);
      println(sp(`Choose ${folder ? 'a folder' : 'files'} in the dialog… `, 'c-dim'),
        cmdButton('[browse]', () => picker.click()), sp('  Ctrl+C to cancel', 'c-dim'));
      scrollDown();
      picker.click();
    });
  }
  // Перетаскивание: собираем файлы, включая содержимое папок.
  function collectDropped(dt) {
    const entries = [...dt.items].filter((i) => i.kind === 'file')
      .map((i) => (i.webkitGetAsEntry ? i.webkitGetAsEntry() : null)).filter(Boolean);
    const plain = [...dt.files];
    return (async () => {
      if (!entries.length) return plain.map((f) => ({ file: f, rel: f.name }));
      const list = [];
      const walk = async (entry, prefix) => {
        if (entry.isFile) {
          const f = await new Promise((res, rej) => entry.file(res, rej));
          list.push({ file: f, rel: prefix + f.name });
        } else if (entry.isDirectory) {
          const reader = entry.createReader();
          for (;;) {
            const batch = await new Promise((res, rej) => reader.readEntries(res, rej));
            if (!batch.length) break;
            for (const e of batch) await walk(e, prefix + entry.name + '/');
          }
        }
      };
      for (const e of entries) await walk(e, '');
      return list;
    })();
  }
  function putChunk(id, offset, blob, onProgress) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      const fail = (message, extra) => reject(Object.assign(new Error(message), extra));
      xhr.open('PUT', `/api/upload/${encodeURIComponent(id)}?offset=${offset}`);
      xhr.setRequestHeader('X-Vault', '1');
      xhr.setRequestHeader('Content-Type', 'application/octet-stream');
      xhr.upload.onprogress = (e) => onProgress(e.loaded);
      xhr.onload = () => {
        let d = {};
        try { d = JSON.parse(xhr.responseText); } catch { /* ignore */ }
        if (xhr.status === 200) resolve(d.offset);
        else fail(d.error || `HTTP ${xhr.status}`, { status: xhr.status, data: d });
      };
      xhr.onerror = () => fail('network error', { retry: true });
      xhr.ontimeout = () => fail('timeout', { retry: true });
      xhr.onabort = () => fail('aborted', { aborted: true });
      S.xhr = xhr;
      xhr.send(blob);
    });
  }
  function progressRow(name, size) {
    const d = el('div', 'ln prog');
    const bar = sp('', 'c-ok');
    const pct = sp('');
    const info = sp('', 'c-dim');
    const cancel = cmdButton('[cancel]', () => S.abort && S.abort(), 'c-dim');
    d.append(sp(name, fileClass(name) || 'c-bold'), ' ', bar, ' ', pct, '  ', info, ' ', cancel);
    out.append(d);
    scrollDown();
    const W = narrow() ? 12 : 24;
    let last = 0;
    const draw = (done) => {
      const f = size ? Math.min(1, done / size) : 1;
      const n = Math.round(f * W);
      bar.textContent = `[${'#'.repeat(n)}${'.'.repeat(W - n)}]`;
      pct.textContent = `${String(Math.floor(f * 100)).padStart(3, ' ')}%`;
    };
    draw(0);
    info.textContent = bytes(size);
    return {
      update(done, t0) {
        const now = performance.now();
        if (now - last < 150 && done < size) return;
        last = now;
        draw(done);
        const secs = (now - t0) / 1000;
        const speed = secs > 0.5 ? done / secs : 0;
        info.textContent = `${bytes(done)}/${bytes(size)}` +
          (speed ? `  ${bytes(Math.round(speed))}/s  eta ${fmtDuration((size - done) / speed)}` : '');
      },
      note(text) { info.textContent = text; },
      done(res, t0) {
        draw(size);
        cancel.remove();
        info.textContent = `${bytes(size)}  ${fmtDuration((performance.now() - t0) / 1000)}`;
        if (res.renamed) d.append(sp(`  → saved as '${res.name}' (name was taken)`, 'c-warn'));
        if (res.overwritten) d.append(sp('  (replaced existing file)', 'c-warn'));
      },
      fail(message) {
        cancel.remove();
        bar.className = 'c-err';
        d.append(sp(`  ✗ ${message}`, 'c-err'));
      },
    };
  }
  async function uploadFiles(items, destSegs, overwrite) {
    const hidden = items.filter((it) => it.rel.split('/').some((p) => p.startsWith('.')));
    if (hidden.length) {
      dim(`skipping ${plural(hidden.length, 'hidden file')} (names starting with '.')`);
      items = items.filter((it) => !hidden.includes(it));
    }
    if (!items.length) { err('upload: nothing to upload'); return false; }
    const total = items.reduce((a, it) => a + it.file.size, 0);
    println(`Uploading ${plural(items.length, 'file')} (${bytes(total)}) → `, sp(pathLabel(destSegs), 'p-path'));
    let cancelled = false;
    S.abort = () => { cancelled = true; if (S.xhr) S.xhr.abort(); };
    const t0 = performance.now();
    let okCount = 0;
    let failed = 0;
    for (const it of items) {
      if (cancelled) break;
      const row = progressRow(it.rel, it.file.size);
      const r = await api('/api/upload', {
        method: 'POST',
        body: {
          dir: destSegs.join('/'), name: it.rel, size: it.file.size, overwrite,
          mtime: it.file.lastModified ? Math.floor(it.file.lastModified / 1000) : null,
        },
      });
      if (!r.ok) {
        row.fail(errText(r));
        failed++;
        if (r.status === 507 || r.status === 403 || r.status === 503) break;
        continue;
      }
      const id = r.data.id;
      const fileStart = performance.now();
      let offset = 0;
      let retries = 0;
      let problem = null;
      while (offset < it.file.size && !cancelled) {
        const end = Math.min(it.file.size, offset + CHUNK);
        const base = offset;
        try {
          offset = await putChunk(id, offset, it.file.slice(offset, end), (loaded) => row.update(base + loaded, fileStart));
          retries = 0;
        } catch (e) {
          if (e.aborted || cancelled) break;
          if (e.status === 401) { S.mode = 'lost'; throw new AuthLost(); }
          if (e.status === 409 && e.data && typeof e.data.offset === 'number') { offset = e.data.offset; continue; }
          const transient = e.retry || (e.status >= 500 && e.status !== 507);
          if (transient && retries < 6) {
            retries++;
            row.note(`connection problem, retry ${retries}/6…`);
            await sleep(1000 * 2 ** (retries - 1));
            continue;
          }
          problem = e.message;
          break;
        }
      }
      if (cancelled || problem) {
        api(`/api/upload/${encodeURIComponent(id)}`, { method: 'DELETE' }).catch(() => {});
        row.fail(problem || 'cancelled');
        if (problem) { failed++; continue; }
        break;
      }
      const d = await api(`/api/upload/${encodeURIComponent(id)}/done`, { method: 'POST' });
      if (!d.ok) { row.fail(errText(d)); failed++; continue; }
      row.done(d.data, fileStart);
      okCount++;
    }
    S.abort = null;
    S.xhr = null;
    S.dirCache.clear();
    const secs = (performance.now() - t0) / 1000;
    if (cancelled) { err(`upload cancelled: ${okCount} of ${items.length} uploaded`); return false; }
    println(sp(failed ? '! ' : '✓ ', failed ? 'c-warn' : 'c-ok'),
      `${okCount} of ${plural(items.length, 'file')} uploaded`, sp(` in ${fmtDuration(secs)}`, 'c-dim'));
    return !failed;
  }

  // ----------------------------------------------------------- commands --
  const PERM_NEED = { r: 'download', w: 'upload', d: 'delete', a: 'admin' };
  const COMMANDS = {
    help: {
      desc: 'show this help',
      run() {
        const sections = [
          ['Files', ['ls', 'cd', 'pwd', 'find', 'tree', 'get', 'cat', 'df']],
          ['Upload & edit', ['upload', 'mkdir', 'mv', 'rm']],
          ['Users', ['users', 'useradd', 'usermod', 'userdel']],
          ['Session', ['passwd', 'whoami', 'theme', 'history', 'clear', 'logout']],
        ];
        println(sp('vault shell', 'c-bold'), sp(` — you are ${S.user} (${permWords()})`, 'c-dim'));
        const g = el('div', 'help');
        for (const [title, names] of sections) {
          const allowed = names.filter((n) => !COMMANDS[n].perm || can(COMMANDS[n].perm));
          if (!allowed.length) continue;
          g.append(sp(title + ':', 'help-title c-bold'));
          for (const name of allowed) {
            const c = COMMANDS[name];
            const cell = sp(null);
            cell.append(cmdButton(c.usage || name, () => {
              input.value = name + ' ';
              focusInput();
              input.setSelectionRange(input.value.length, input.value.length);
            }));
            g.append(cell, sp(c.desc + (c.aliases ? `  (${c.aliases.join(', ')})` : ''), 'help-desc c-dim'));
          }
        }
        out.append(g);
        blank();
        dim('Tab completes names · ↑/↓ history · Ctrl+C cancels · Ctrl+L clears');
        if (can('r')) dim('Click a file to download it, click a folder to open it. Wildcards work: get *.mp4');
        if (can('w')) dim('Drag & drop files or folders onto this window to upload them here.');
        if (isAdmin()) dim('Permissions: r = download, w = upload/mkdir, d = delete/rename, a = admin (everything)');
      },
    },
    ls: {
      usage: 'ls [-l] [path]',
      desc: 'list files (-l: sizes and dates)',
      aliases: ['ll', 'dir'],
      async run(args, name) {
        const { flags, pos } = getopt(args);
        const long = flags.has('l') || name === 'll';
        const { targets, ok: globOk } = await expand(pos.length ? pos : [''], 'ls');
        let ok = globOk;
        const files = [];
        const dirs = [];
        for (const t of targets) {
          if (t.entry && t.entry.type === 'file') { files.push({ entry: t.entry, segs: t.segs, label: t.label }); continue; }
          const r = await listDir(t.segs);
          if (r.error) { err(`ls: cannot access '${t.label}': ${r.error}`); ok = false; continue; }
          if (r.kind === 'file') files.push({ entry: r.entry, segs: t.segs, label: t.label || r.entry.name });
          else dirs.push({ t, r });
        }
        if (files.length) (long ? renderLong(files, false) : renderGrid(files));
        dirs.forEach(({ t, r }, i) => {
          if (targets.length > 1) { if (files.length || i) blank(); println(`${t.label || pathLabel(t.segs)}:`); }
          const items = r.entries.map((e) => ({ entry: e, segs: [...t.segs, e.name] }));
          if (long) renderLong(items, true); else renderGrid(items);
          if (!items.length && targets.length === 1 && !t.segs.length && can('w')) dim('(empty — type upload or drop files here)');
        });
        return ok;
      },
    },
    cd: {
      usage: 'cd [dir]',
      desc: 'change folder (cd .. / cd - / cd ~)',
      async run(args) {
        const { pos } = getopt(args);
        const t = pos[0];
        if (t === '-') {
          if (!S.oldCwd) { err('cd: OLDPWD not set'); return false; }
          [S.cwd, S.oldCwd] = [S.oldCwd, S.cwd];
          println(pathLabel());
          return true;
        }
        const segs = t === undefined ? [] : resolvePath(t);
        if (segs.length) {
          const st = await statPath(segs);
          if (st.error) { err(`cd: ${t}: ${st.error}`); return false; }
          if (st.type !== 'dir') { err(`cd: ${t}: Not a directory`); return false; }
        }
        S.oldCwd = S.cwd;
        S.cwd = segs;
        const ss = sess();
        if (ss) store.set('cwd', S.cwd, ss);
        return true;
      },
    },
    pwd: {
      desc: 'print current folder',
      run() { println(`/home/${S.user}` + (S.cwd.length ? '/' + S.cwd.join('/') : '')); },
    },
    find: {
      usage: 'find [dir] <pattern>',
      desc: 'search by name in all subfolders',
      async run(args) {
        let pattern = '';
        let baseLabel = '.';
        const ni = args.indexOf('-name') >= 0 ? args.indexOf('-name') : args.indexOf('-iname');
        if (ni >= 0) { pattern = args[ni + 1] || ''; if (ni > 0) baseLabel = args[0]; }
        else if (args.length >= 2) { baseLabel = args[0]; pattern = args[1]; }
        else pattern = args[0] || '';
        const base = resolvePath(baseLabel === '.' ? '' : baseLabel);
        const r = await api(`/api/walk?path=${qs(base)}&q=${encodeURIComponent(pattern)}`);
        if (!r.ok) { err(`find: '${baseLabel}': ${errText(r)}`); return false; }
        const prefix = baseLabel === '.' ? './' : baseLabel.replace(/\/?$/, '/');
        const items = r.data.entries.map((e) => ({ entry: e, segs: [...base, ...e.path.split('/')], label: prefix + e.path }));
        if (!items.length) { dim(pattern ? `no matches for '${pattern}'` : 'nothing here'); return true; }
        renderLong(items, false);
        if (r.data.truncated) dim('… too many results, refine the pattern');
        return true;
      },
    },
    tree: {
      usage: 'tree [-L n] [dir]',
      desc: 'show folder tree',
      async run(args) {
        const { vals, pos } = getopt(args, 'L');
        const depth = parseInt(vals.L, 10) || 32;
        const label = pos[0] || '.';
        const base = resolvePath(pos[0]);
        const r = await api(`/api/walk?path=${qs(base)}&depth=${depth}`);
        if (!r.ok) { err(`tree: ${label}: ${errText(r)}`); return false; }
        const items = r.data.entries;
        const last = new Array(items.length);
        const seen = [];
        for (let i = items.length - 1; i >= 0; i--) {
          const d = items[i].depth;
          last[i] = !seen[d];
          seen[d] = true;
          seen.length = d + 1;
        }
        println(sp(label, 'c-dir'));
        const anc = [];
        let nd = 0;
        let nf = 0;
        items.forEach((e, i) => {
          anc[e.depth] = last[i];
          let pre = '';
          for (let k = 0; k < e.depth; k++) pre += anc[k] ? '    ' : '│   ';
          pre += last[i] ? '└── ' : '├── ';
          println(sp(pre, 'c-dim'), nameNode([...base, ...e.path.split('/')], e));
          if (e.type === 'dir') nd++; else nf++;
        });
        blank();
        println(`${nd} director${nd === 1 ? 'y' : 'ies'}, ${plural(nf, 'file')}`);
        if (r.data.truncated) dim('… output truncated');
        return true;
      },
    },
    get: {
      usage: 'get <file|dir>...',
      desc: 'download; a folder downloads as .zip',
      aliases: ['download', 'wget', 'curl'],
      perm: 'r',
      async run(args, name) {
        const { pos } = getopt(args);
        if (!pos.length) {
          err(`${name}: missing file operand`);
          dim(`Usage: ${name} <file|dir>...   e.g. ${name} backup.tar.gz`);
          return false;
        }
        const { targets, ok: globOk } = await expand(pos, name);
        let ok = globOk;
        let n = 0;
        for (const t of targets) {
          const e = t.entry || await statPath(t.segs);
          if (e.error) { err(`${name}: ${t.label}: ${e.error}`); ok = false; continue; }
          if (n++) await sleep(400); // браузеры не любят пачку скачиваний одновременно
          const a = el('a');
          a.href = dlUrl(t.segs);
          a.download = '';
          document.body.append(a);
          a.click();
          a.remove();
          const fname = e.type === 'dir' ? `${e.name}.zip` : e.name;
          println(
            sp('⇣ ', 'c-ok'),
            sp(fname, e.type === 'dir' ? 'c-archive' : fileClass(fname) || 'c-bold'),
            sp(e.type === 'dir' ? '  folder → zip stream · download started' : `  ${humanSize(e.size)} · download started`, 'c-dim'),
          );
        }
        return ok;
      },
    },
    cat: {
      usage: 'cat <file>',
      desc: 'print a text file',
      perm: 'r',
      async run(args) {
        const { pos } = getopt(args);
        if (!pos.length) { err('cat: missing file operand'); return false; }
        const { targets, ok: globOk } = await expand(pos, 'cat');
        let ok = globOk;
        for (const t of targets) {
          const r = await api('/api/cat?path=' + qs(t.segs));
          if (!r.ok) { err(`cat: ${t.label}: ${errText(r)}`); ok = false; continue; }
          out.append(el('div', 'cat', r.data.text.replace(/\n$/, '')));
        }
        return ok;
      },
    },
    df: {
      desc: 'free space on the server',
      async run() {
        const r = await api('/api/df');
        if (!r.ok) { err(`df: ${errText(r)}`); return false; }
        const { total, used, free } = r.data;
        renderTable(['Size', 'Used', 'Avail', 'Use%'],
          [[humanSize(total), humanSize(used), humanSize(free), `${Math.round((used / total) * 100)}%`]]);
        return true;
      },
    },
    upload: {
      usage: 'upload [-r] [-f] [dir]',
      desc: 'upload from your device (-r: whole folder, -f: replace existing)',
      aliases: ['put'],
      perm: 'w',
      async run(args) {
        const { flags, pos } = getopt(args);
        if (flags.has('f') && !can('d')) {
          err('upload: -f (replace files) needs delete rights; without -f a copy gets a new name');
          return false;
        }
        const dest = resolvePath(pos[0]);
        const picking = pickFiles(flags.has('r'));
        if (dest.length) {
          const st = await statPath(dest);
          if (st.error || st.type !== 'dir') {
            if (S.abort) S.abort();
            await picking;
            err(`upload: ${pos[0]}: ${st.error || 'Not a directory'}`);
            return false;
          }
        }
        const items = await picking;
        if (!items) { dim('upload: cancelled'); return false; }
        if (!items.length) { err('upload: no files selected'); return false; }
        return uploadFiles(items, dest, flags.has('f'));
      },
    },
    mkdir: {
      usage: 'mkdir [-p] dir...',
      desc: 'create a folder',
      perm: 'w',
      async run(args) {
        const { flags, pos } = getopt(args);
        if (!pos.length) { err('mkdir: missing operand'); return false; }
        let ok = true;
        for (const p of pos) {
          const segs = resolvePath(p);
          const r = segs.length
            ? await api('/api/mkdir', { method: 'POST', body: { path: segs.join('/'), parents: flags.has('p') } })
            : { ok: false, data: { error: 'File exists' } };
          if (!r.ok) { err(`mkdir: cannot create directory '${p}': ${errText(r)}`); ok = false; }
        }
        S.dirCache.clear();
        return ok;
      },
    },
    mv: {
      usage: 'mv <source>... <target>',
      desc: 'move or rename',
      perm: 'd',
      async run(args) {
        const { pos } = getopt(args);
        if (pos.length < 2) { err('mv: missing file operand'); dim('Usage: mv old-name new-name   ·   mv file.zip folder/'); return false; }
        const dst = resolvePath(pos[pos.length - 1]).join('/');
        const { targets, ok: globOk } = await expand(pos.slice(0, -1), 'mv');
        let ok = globOk;
        for (const t of targets) {
          const r = await api('/api/mv', { method: 'POST', body: { src: t.segs.join('/'), dst } });
          if (!r.ok) { err(`mv: cannot move '${t.label}': ${errText(r)}`); ok = false; }
        }
        S.dirCache.clear();
        await checkCwd();
        return ok;
      },
    },
    rm: {
      usage: 'rm [-r] [-f] path...',
      desc: 'delete files (-r: folders too)',
      perm: 'd',
      async run(args) {
        const { flags, pos } = getopt(args);
        if (!pos.length) { err('rm: missing operand'); return false; }
        const recursive = flags.has('r') || flags.has('R');
        const force = flags.has('f');
        const { targets, ok: globOk } = await expand(pos, 'rm');
        let ok = globOk;
        for (const t of targets) {
          if (!t.segs.length) { err('rm: refusing to remove your home folder'); ok = false; continue; }
          const e = t.entry || await statPath(t.segs);
          if (e.error) { if (!force) { err(`rm: cannot remove '${t.label}': ${e.error}`); ok = false; } continue; }
          if (e.type === 'dir') {
            if (!recursive) { err(`rm: cannot remove '${t.label}': Is a directory (use rm -r)`); ok = false; continue; }
            if (!force && !yes(await ask(`rm: remove folder '${t.label}' and everything in it? [y/N] `))) continue;
          }
          const r = await api('/api/rm', { method: 'POST', body: { path: t.segs.join('/'), recursive } });
          if (!r.ok) { err(`rm: cannot remove '${t.label}': ${errText(r)}`); ok = false; }
        }
        S.dirCache.clear();
        await checkCwd();
        return ok;
      },
    },
    users: {
      desc: 'list users',
      perm: 'a',
      async run() {
        const r = await api('/api/users');
        if (!r.ok) { err(`users: ${errText(r)}`); return false; }
        renderTable(['USER', 'PERMS', 'FOLDER', 'LAST LOGIN'], r.data.users.map((u) => [
          sp(u.name, u.name === S.user ? 'c-ok' : 'c-bold'),
          u.perms,
          '/' + u.home,
          u.last_login ? `${lsDate(u.last_login)}${u.last_ip ? ' from ' + u.last_ip : ''}` : 'never',
        ]));
        dim('PERMS: r download · w upload · d delete/rename · a admin   FOLDER: what the user can see');
        return true;
      },
    },
    useradd: {
      usage: 'useradd [-p rwda] [-d folder] name',
      desc: 'create a user (default: -p r)',
      perm: 'a',
      async run(args) {
        const { vals, pos } = getopt(args, 'pd');
        if (pos.length !== 1) {
          err('useradd: specify one user name');
          dim('Examples:  useradd -p r anna          (download only)');
          dim('           useradd -p rw bob          (download + upload)');
          dim('           useradd -p w -d inbox ivan (upload only, sees just /inbox)');
          return false;
        }
        const name = pos[0].toLowerCase();
        if (!/^[a-z_][a-z0-9_.-]{0,31}$/.test(name)) { err(`useradd: invalid user name '${pos[0]}'`); return false; }
        const list = await api('/api/users');
        if (list.ok && list.data.users.some((u) => u.name === name)) { err(`useradd: user '${name}' already exists`); return false; }
        const pw = await askNewPassword();
        if (pw === null) return false;
        const r = await api('/api/users', { method: 'POST', body: { name, password: pw, perms: vals.p ?? 'r', home: vals.d ?? '' } });
        if (!r.ok) { err(`useradd: ${errText(r)}`); return false; }
        const u = r.data.user;
        println(sp('✓ ', 'c-ok'), `user ${u.name} created · perms ${u.perms} (${permWords(u.perms)}) · folder /${u.home}`);
        return true;
      },
    },
    usermod: {
      usage: 'usermod [-p rwda] [-d folder] name',
      desc: 'change permissions or folder',
      perm: 'a',
      async run(args) {
        const { vals, pos } = getopt(args, 'pd');
        if (pos.length !== 1 || (vals.p === undefined && vals.d === undefined)) {
          err('usermod: nothing to change');
          dim('Examples:  usermod -p rwd bob      ·   usermod -d / bob   (access to all files)');
          return false;
        }
        const body = {};
        if (vals.p !== undefined) body.perms = vals.p;
        if (vals.d !== undefined) body.home = vals.d;
        const r = await api(`/api/users/${encodeURIComponent(pos[0].toLowerCase())}`, { method: 'PATCH', body });
        if (!r.ok) { err(`usermod: ${errText(r)}`); return false; }
        const u = r.data.user;
        println(sp('✓ ', 'c-ok'), `${u.name}: perms ${u.perms} (${permWords(u.perms)}) · folder /${u.home}`);
        if (u.name === S.user) { S.perms = u.perms; S.home = u.home; S.cwd = []; S.dirCache.clear(); }
        return true;
      },
    },
    userdel: {
      usage: 'userdel name',
      desc: 'delete a user (their files stay)',
      perm: 'a',
      async run(args) {
        const { flags, pos } = getopt(args);
        if (pos.length !== 1) { err('userdel: specify one user name'); return false; }
        const name = pos[0].toLowerCase();
        if (!flags.has('f') && !yes(await ask(`userdel: delete user '${name}'? [y/N] `))) { dim('cancelled'); return false; }
        const r = await api(`/api/users/${encodeURIComponent(name)}`, { method: 'DELETE' });
        if (!r.ok) { err(`userdel: ${errText(r)}`); return false; }
        println(sp('✓ ', 'c-ok'), `user ${name} deleted`);
        return true;
      },
    },
    passwd: {
      usage: 'passwd [user]',
      desc: 'change password',
      async run(args) {
        const { pos } = getopt(args);
        const target = (pos[0] || S.user).toLowerCase();
        const other = target !== S.user;
        if (other && !isAdmin()) { err(`passwd: You may not modify password information for ${target}.`); return false; }
        println(`Changing password for ${target}.`);
        const body = {};
        if (other) body.user = target;
        else {
          const cur = await ask('Current password: ', true);
          if (cur === null) return false;
          body.current = cur;
        }
        const pw = await askNewPassword();
        if (pw === null) return false;
        body.new = pw;
        const r = await api('/api/passwd', { method: 'POST', body });
        if (!r.ok) { err(`passwd: ${errText(r)}`); return false; }
        println('passwd: password updated successfully');
        if (other) dim(`(${target} was logged out everywhere)`);
        return true;
      },
    },
    whoami: { desc: 'print user name', hidden: true, run() { println(S.user); } },
    id: {
      hidden: true,
      run() { println(`uid(${S.user}) perms=${S.perms} groups=${permWords() || 'none'}` + (S.home ? ` home=/${S.home}` : '')); },
    },
    theme: {
      usage: 'theme [name]',
      desc: `color theme: ${THEMES.join(' | ')}`,
      run(args) {
        const t = args[0];
        if (!t) {
          const cur = store.get('theme') || 'default';
          THEMES.forEach((name) => println(name === cur ? sp('* ' + name, 'c-ok') : '  ' + name));
          return true;
        }
        if (!THEMES.includes(t)) { err(`theme: unknown theme '${t}'`); return false; }
        applyTheme(t);
        store.set('theme', t);
        return true;
      },
    },
    history: {
      desc: 'command history',
      run(args) {
        if (args[0] === '-c') { S.history = []; S.hIndex = 0; saveHistory(); return; }
        S.history.forEach((h, i) => println(sp(String(i + 1).padStart(5, ' ') + '  ', 'c-dim'), h));
      },
    },
    clear: { desc: 'clear the screen (Ctrl+L)', aliases: ['cls'], run() { out.replaceChildren(); } },
    logout: {
      desc: 'end session',
      aliases: ['exit'],
      async run() {
        try { await api('/api/logout', { method: 'POST' }); } catch { /* ignore */ }
        println('logout');
        S.history = [];
        saveHistory();
        S.mode = 'login';
        return true;
      },
    },
    hostname: { hidden: true, run() { println(S.host); } },
    date: { hidden: true, run() { println(longDate()); } },
    echo: { hidden: true, run(args) { println(args.join(' ')); } },
    uname: { hidden: true, run(args) { println(args.includes('-a') ? `Linux ${S.host} 6.12.0-vault #1 SMP x86_64 GNU/Linux` : 'Linux'); } },
    sudo: {
      hidden: true,
      run() {
        if (isAdmin()) { println("You're already an admin here. Just type the command."); return true; }
        err(`${S.user} is not in the sudoers file.  This incident will be reported.`);
        return false;
      },
    },
    man: { hidden: true, run(args) { println(`No manual entry for ${args[0] || 'nothing'}. Try 'help'.`); return false; } },
  };
  const ALIASES = {
    ll: 'ls', dir: 'ls', download: 'get', wget: 'get', curl: 'get', put: 'upload',
    cls: 'clear', exit: 'logout',
  };
  const UNSUPPORTED = new Set(['cp', 'touch', 'chmod', 'chown', 'ln', 'nano', 'vi', 'vim', 'tee', 'dd', 'shred', 'rmdir']);

  async function exec(argv) {
    const [name, ...args] = argv;
    const cmd = COMMANDS[name] || COMMANDS[ALIASES[name]];
    if (!cmd) {
      if (name === 'cd..') return exec(['cd', '..']);
      if (name === 'rmdir') return exec(['rm', '-r', ...args]);
      if (UNSUPPORTED.has(name)) err(`${name}: not available in this shell, see 'help'`);
      else err(`${name}: command not found`);
      return false;
    }
    if (cmd.perm && !can(cmd.perm)) {
      err(`${name}: permission denied (needs ${PERM_NEED[cmd.perm]} rights)`);
      return false;
    }
    if (args.includes('--help')) { println(`usage: ${cmd.usage || name}`); dim(cmd.desc || ''); return true; }
    return (await cmd.run(args, name)) !== false;
  }

  async function runLine(line) {
    let cmds;
    try { cmds = parse(line); } catch (e) { err(`bash: ${e.message}`); return; }
    let ok = true;
    let prevOp = null;
    for (const c of cmds) {
      const skip = (prevOp === '&&' && !ok) || (prevOp === '||' && ok);
      if (!skip) ok = await exec(c.argv);
      prevOp = c.op;
      if (S.mode !== 'shell') break;
    }
  }

  function saveHistory() { const ss = sess(); if (ss) store.set('history', S.history.slice(-200), ss); }

  // Выполнить строку (или task) как команду: эхо, блокировка ввода, обработка ошибок.
  async function runCommand(text, { fromClick = false, task = null } = {}) {
    if (S.busy || S.mode !== 'shell') return;
    if (fromClick && input.value) input.value = '';
    echo(text);
    if (!task && text.trim() && S.history[S.history.length - 1] !== text) {
      S.history.push(text);
      if (S.history.length > 500) S.history.shift();
      saveHistory();
    }
    S.hIndex = S.history.length;
    S.draft = '';
    setBusy(true);
    try {
      if (task) await task(); else await runLine(text);
    } catch (e) {
      if (!(e instanceof AuthLost)) err(`vault: ${e.message || e}`);
    } finally {
      S.abort = null;
      S.xhr = null;
      setBusy(false);
      afterCommand(fromClick);
    }
  }
  function afterCommand(fromClick = false) {
    if (S.mode === 'lost') {
      blank();
      println(sp('Session expired or was ended. Please log in again.', 'c-warn'));
      blank();
      loginLoop();
    } else if (S.mode === 'login') {
      out.replaceChildren(); // как getty: следующий пользователь не видит чужой вывод
      println(sp('vaultOS 2.0 ', 'c-bold'), sp(`${S.host} tty1`, 'c-dim'));
      blank();
      loginLoop();
    } else {
      renderPrompt();
      scrollDown();
      if (!(fromClick && coarse)) focusInput();
    }
  }

  // --------------------------------------------------------- completion --
  function commonPrefix(list) {
    if (!list.length) return '';
    let p = list[0];
    for (const s of list) while (!s.startsWith(p)) p = p.slice(0, -1);
    return p;
  }
  const escWord = (s) => s.replace(/([\s'"\\;&|<>()$`*?#!])/g, '\\$1');
  const visibleCommands = () => [
    ...Object.keys(COMMANDS).filter((k) => !COMMANDS[k].hidden && (!COMMANDS[k].perm || can(COMMANDS[k].perm))),
    ...Object.keys(ALIASES).filter((k) => { const c = COMMANDS[ALIASES[k]]; return !c.perm || can(c.perm); }),
  ];
  async function complete() {
    const value = input.value;
    const pos = input.selectionStart;
    if (pos !== input.selectionEnd) return;
    const before = value.slice(0, pos);
    let start = pos;
    while (start > 0 && !(/[\s;&|]/.test(before[start - 1]) && before[start - 2] !== '\\')) start--;
    const word = before.slice(start);
    const head = before.slice(0, start);
    const first = /^\s*$/.test(head) || /(;|&&|\|\|)\s*$/.test(head);
    let raw = word.replace(/\\(.)/g, '$1');
    if (/^['"]/.test(raw)) raw = raw.slice(1);

    let names;
    let finish;
    let base = raw;
    let dirPart = '';
    if (first) {
      names = visibleCommands().filter((n) => n.startsWith(raw)).sort();
      finish = (n) => n + ' ';
    } else {
      const cut = raw.lastIndexOf('/');
      dirPart = cut >= 0 ? raw.slice(0, cut + 1) : '';
      base = raw.slice(cut + 1);
      const r = await listDir(resolvePath(dirPart));
      if (input.value !== value || r.error || r.kind !== 'dir') return;
      const dirsOnly = /^\s*(cd|mkdir|tree)\s/.test(head.split(/;|&&|\|\|/).pop());
      const ents = r.entries.filter((e) => (!dirsOnly || e.type === 'dir'));
      let hits = ents.filter((e) => e.name.startsWith(base));
      if (!hits.length) hits = ents.filter((e) => e.name.toLowerCase().startsWith(base.toLowerCase()));
      const types = new Map(hits.map((e) => [e.name, e.type]));
      names = hits.map((e) => e.name);
      finish = (n) => n + (types.get(n) === 'dir' ? '/' : ' ');
    }
    if (!names.length) return;
    let replacement;
    if (names.length === 1) {
      replacement = finish(names[0]);
    } else {
      const cp = commonPrefix(names);
      if (cp.length > base.length) replacement = cp;
      else {
        echo(value); // как двойной Tab в bash: показать варианты
        const g = el('div', 'ls-grid');
        const w = Math.min(36, Math.max(...names.map((n) => n.length + 1)));
        g.style.setProperty('--colw', `${w + 2}ch`);
        for (const n of names.slice(0, 300)) g.append(sp(finish(n).trimEnd(), first ? 'c-ok' : ''));
        out.append(g);
        scrollDown();
        return;
      }
    }
    let escaped = replacement;
    if (!first) {
      const suffix = /[ /]$/.test(replacement) ? replacement.slice(-1) : '';
      escaped = escWord(dirPart + replacement.slice(0, replacement.length - suffix.length)) + suffix;
    }
    input.value = head + escaped + value.slice(pos);
    const caret = (head + escaped).length;
    input.setSelectionRange(caret, caret);
  }

  // -------------------------------------------------------------- input --
  function setInput(v) {
    input.value = v;
    requestAnimationFrame(() => input.setSelectionRange(v.length, v.length));
  }
  input.addEventListener('keydown', (e) => {
    if (e.isComposing) return;
    const ctrl = e.ctrlKey && !e.altKey && !e.metaKey;
    const k = e.key.toLowerCase();
    if (e.key === 'Enter') {
      e.preventDefault();
      if (S.asking) { answer(input.value); return; }
      if (S.mode === 'shell' && !S.busy) {
        const v = input.value;
        input.value = '';
        runCommand(v);
      }
      return;
    }
    if (ctrl && k === 'c' && !window.getSelection().toString() && input.selectionStart === input.selectionEnd) {
      e.preventDefault();
      if (S.asking) { answer(null); return; }
      if (S.busy) { if (S.abort) S.abort(); return; }
      if (S.mode === 'shell') {
        echo(input.value + '^C');
        input.value = '';
        S.hIndex = S.history.length;
        scrollDown();
      }
      return;
    }
    if (ctrl && k === 'l') { e.preventDefault(); out.replaceChildren(); return; }
    if (ctrl && k === 'u') { e.preventDefault(); const p = input.selectionStart; input.value = input.value.slice(p); input.setSelectionRange(0, 0); return; }
    if (ctrl && k === 'w') {
      e.preventDefault();
      const p = input.selectionStart;
      const left = input.value.slice(0, p).replace(/\S+\s*$/, '');
      input.value = left + input.value.slice(p);
      input.setSelectionRange(left.length, left.length);
      return;
    }
    if (S.mode !== 'shell' || S.asking || S.busy) return;
    if (e.key === 'Tab') {
      e.preventDefault();
      complete().catch((ex) => { if (ex instanceof AuthLost) afterCommand(); });
      return;
    }
    if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (S.hIndex === S.history.length) S.draft = input.value;
      if (S.hIndex > 0) setInput(S.history[--S.hIndex]);
      return;
    }
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (S.hIndex < S.history.length) {
        S.hIndex++;
        setInput(S.hIndex === S.history.length ? S.draft : S.history[S.hIndex]);
      }
    }
  });
  // клик по пустому месту — фокус в строку ввода (если не выделяли текст)
  document.addEventListener('click', (e) => {
    if (e.target.closest('a, button, input')) return;
    if (window.getSelection().toString()) return;
    focusInput();
  });
  document.addEventListener('keydown', (e) => {
    if (S.mode === 'boot') { S.fast = true; return; }
    if (document.activeElement !== input && !e.ctrlKey && !e.metaKey && !e.altKey && e.key.length === 1) focusInput();
  });
  input.addEventListener('focus', () => setTimeout(scrollDown, 50));
  if (window.visualViewport) window.visualViewport.addEventListener('resize', () => { if (document.activeElement === input) scrollDown(); });

  // ------------------------------------------------------- drag & drop --
  let dragDepth = 0;
  const hasFiles = (e) => e.dataTransfer && [...e.dataTransfer.types].includes('Files');
  const dropAllowed = () => S.mode === 'shell' && !S.busy && !S.asking && can('w');
  window.addEventListener('dragenter', (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    dragDepth++;
    if (dropAllowed()) { dropPath.textContent = pathLabel(); dropEl.hidden = false; }
  });
  window.addEventListener('dragover', (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = dropAllowed() ? 'copy' : 'none';
  });
  window.addEventListener('dragleave', (e) => {
    if (!hasFiles(e)) return;
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) dropEl.hidden = true;
  });
  window.addEventListener('drop', (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    dragDepth = 0;
    dropEl.hidden = true;
    if (!dropAllowed()) {
      if (S.mode === 'shell' && !S.busy && !can('w')) {
        runCommand('upload  # dropped files', { task: async () => { err('upload: permission denied (your account can only download)'); } });
      }
      return;
    }
    const n = e.dataTransfer.items.length || e.dataTransfer.files.length;
    const collecting = collectDropped(e.dataTransfer); // DataTransfer доступен только внутри события
    const dest = [...S.cwd];
    runCommand(`upload  # ${plural(n, 'dropped item')}`, { task: async () => uploadFiles(await collecting, dest, false) });
  });

  // ------------------------------------------------------- login & boot --
  function applyTheme(t) {
    THEMES.forEach((name) => document.body.classList.toggle('theme-' + name, name === t && t !== 'default'));
    const bg = getComputedStyle(document.body).getPropertyValue('--bg').trim();
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta && bg) meta.setAttribute('content', bg);
  }
  function resetShellState() {
    S.cwd = [];
    S.oldCwd = null;
    S.dirCache.clear();
    const ss = sess();
    if (ss) store.del('cwd', ss);
  }

  async function loginLoop() {
    S.mode = 'login';
    S.perms = '----';
    resetShellState();
    document.title = `${S.host} login`;
    lineEl.hidden = false;
    for (;;) {
      const name = await ask(`${S.host} login: `);
      if (name === null || !name.trim()) continue;
      const pw = await ask('Password: ', true);
      if (pw === null) continue;
      setBusy(true);
      const t0 = performance.now();
      let r = null;
      try {
        r = pw ? await api('/api/login', { method: 'POST', body: { username: name.trim(), password: pw } }) : { status: 401, data: {} };
      } catch (e) {
        err(`login: ${e.message}`);
      }
      if (r && r.ok) { setBusy(false); break; }
      if (r && r.status === 401) {
        await sleep(Math.max(0, 900 - (performance.now() - t0)));
        blank();
        println('Login incorrect');
        const left = r.data.attempts_left;
        if (left != null && left <= 2) {
          dim(left === 0 ? 'No attempts left — login from your address is locked for a while.'
            : `${plural(left, 'attempt')} left before a temporary lock.`);
        }
      } else if (r && r.status === 429) {
        blank();
        err(`Too many failed login attempts. Try again in ${fmtWait(r.data.retry_after || 60)}.`);
      } else if (r) {
        err(`login: server error ${r.status}`);
      }
      setBusy(false);
    }
    await enterShell(true);
  }

  async function enterShell(fresh) {
    const r = await api('/api/me').catch(() => null);
    const d = (r && r.data) || {};
    if (!d.authed) { loginLoop(); return; }
    S.user = d.user;
    S.host = d.host || S.host;
    S.perms = d.perms || '----';
    S.home = d.home || '';
    const ss = sess();
    if (!fresh && ss) {
      const cwd = store.get('cwd', ss);
      if (Array.isArray(cwd)) S.cwd = cwd.filter((x) => typeof x === 'string');
    }
    if (ss) {
      const h = store.get('history', ss);
      S.history = Array.isArray(h) ? h.filter((x) => typeof x === 'string') : [];
      S.hIndex = S.history.length;
    }
    S.mode = 'shell';

    blank();
    println(sp(`Welcome to ${S.host}, ${S.user}!`, 'c-bold'), sp(`  ${longDate()}`, 'c-dim'));
    blank();
    if (d.home_error) println(sp(' * WARNING:    ', 'c-warn'), sp(d.home_error, 'c-warn'));
    if (d.files != null) {
      println(sp(' * Storage:    ', 'c-dim'),
        `${plural(d.files, 'file')} in ${plural(d.dirs + 1, 'folder')}, ${bytes(d.total)} total` +
        (d.stats_truncated ? '+' : '') + (d.free != null ? ` · ${humanSize(d.free)} free` : ''));
    }
    println(sp(' * Access:     ', 'c-dim'), isAdmin() ? 'full (admin)' : permWords(),
      S.home ? sp(`  · folder /${S.home}`, 'c-dim') : '');
    if (Array.isArray(d.prev_login) && d.prev_login[0]) {
      println(sp(' * Last login: ', 'c-dim'), longDate(new Date(d.prev_login[0] * 1000)) + (d.prev_login[1] ? ` from ${d.prev_login[1]}` : ''));
    }
    if (location.protocol !== 'https:' && !/^(localhost|127\.)/.test(location.hostname)) {
      println(sp(' * WARNING:    connection is not encrypted (HTTP)', 'c-warn'));
    }
    blank();
    println(sp('Type ', 'c-dim'), cmdButton('help', () => runCommand('help', { fromClick: true })),
      sp(' for commands.' + (can('r') ? ' Click a file to download it.' : ''), 'c-dim'));
    if (can('w')) {
      println(sp('To upload: ', 'c-dim'), cmdButton('upload', () => runCommand('upload', { fromClick: true })),
        sp(' or drag & drop files onto this window.', 'c-dim'));
    }
    blank();

    setSecret(false);
    lineEl.hidden = false;
    if (S.cwd.length) await checkCwd().catch(() => { S.cwd = []; });
    renderPrompt();
    focusInput();
    scrollDown();
    await runCommand('ls -l');
  }

  async function boot() {
    applyTheme(store.get('theme') || 'default');
    lineEl.hidden = true;
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) S.fast = true;
    const meP = api('/api/me').catch(() => null);
    const secure = location.protocol === 'https:';
    const okTag = () => [sp('[  '), sp('OK', 'c-ok'), sp('  ] ')];
    const steps = [
      [...okTag(), 'Reached target ', sp('Network', 'c-bold'), '.'],
      secure
        ? [...okTag(), 'Established ', sp('TLS', 'c-bold'), ` connection to ${location.host}.`]
        : [sp('[ '), sp('WARN', 'c-warn'), sp(' ] '), 'Connection is ', sp('not encrypted', 'c-warn'), ' (plain HTTP).'],
      [...okTag(), 'Mounted ', sp('file storage', 'c-bold'), '.'],
      [...okTag(), 'Started ', sp('vault file service', 'c-bold'), '.'],
    ];
    for (const s of steps) { println(...s); await sleep(110); }
    const me = await meP;
    await sleep(160);
    blank();
    if (!me || !me.ok) {
      err('[FAILED] Cannot reach the vault server. Reload the page to retry.');
      return;
    }
    S.host = me.data.host || S.host;
    println(sp('vaultOS 2.0 ', 'c-bold'), sp(`${S.host} tty1`, 'c-dim'));
    blank();
    S.fast = false;
    if (me.data.authed) {
      await enterShell(false);
    } else {
      println(sp('Authorized access only.', 'c-dim'));
      blank();
      loginLoop();
    }
  }

  boot();
})();
