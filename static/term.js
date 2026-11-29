/* vault — терминал в браузере. Без зависимостей. */
'use strict';
(() => {
  const out = document.getElementById('out');
  const lineEl = document.getElementById('line');
  const promptEl = document.getElementById('prompt');
  const input = document.getElementById('cmd');
  const fakeCursor = document.getElementById('fake-cursor');
  const coarse = window.matchMedia('(pointer: coarse)').matches;

  const S = {
    mode: 'boot',          // boot | login | shell
    user: 'guest',
    host: 'vault',
    cwd: [],               // текущая папка: массив сегментов от корня (~)
    oldCwd: null,
    history: [],
    hIndex: 0,
    draft: '',
    busy: false,
    fast: false,
    dirCache: new Map(),
  };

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
  // как показать путь пользователю: относительно cwd, если возможно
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
    if (i === 0) return String(n);
    return (v < 10 ? (Math.ceil(v * 10) / 10).toFixed(1) : String(Math.ceil(v))) + u[i];
  }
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
  function fmtWait(sec) {
    if (sec < 60) return `${sec} s`;
    return `${Math.ceil(sec / 60)} min`;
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
      await sessionLost();
      throw new AuthLost();
    }
    return { ok: res.ok, status: res.status, data };
  }
  async function listDir(segs) {
    const key = segs.join('/');
    const hit = S.dirCache.get(key);
    if (hit && Date.now() - hit.t < 10000) return hit;
    const r = await api('/api/ls?path=' + qs(segs));
    if (!r.ok) return { error: r.data.error || `server error ${r.status}` };
    const v = { t: Date.now(), ...r.data };
    S.dirCache.set(key, v);
    return v;
  }
  async function statPath(segs) {
    const r = await api('/api/stat?path=' + qs(segs));
    return r.ok ? r.data : { error: r.data.error || `server error ${r.status}` };
  }

  // ------------------------------------------------------------- prompt --
  function promptParts() {
    return [sp(`${S.user}@${S.host}`, 'p-user'), sp(':'), sp(pathLabel(), 'p-path'), sp('$ ')];
  }
  function renderPrompt() {
    promptEl.replaceChildren(...(S.mode === 'login' ? [sp('Password: ')] : promptParts()));
    document.title = S.mode === 'shell' ? `${S.user}@${S.host}: ${pathLabel()}` : `${S.host} login`;
  }
  function echo(text) {
    const d = println(...(S.mode === 'login' ? [sp('Password: ')] : promptParts()));
    if (text) d.append(sp(text));
    return d;
  }
  function setMode(m) {
    S.mode = m;
    const secret = m === 'login';
    input.type = secret ? 'password' : 'text';
    input.classList.toggle('secret', secret);
    input.setAttribute('aria-label', secret ? 'Password' : 'Command input');
    fakeCursor.hidden = !secret;
    lineEl.hidden = m === 'boot';
    input.value = '';
    renderPrompt();
    focusInput();
    scrollDown();
  }
  function setBusy(b) {
    S.busy = b;
    lineEl.classList.toggle('busy', b);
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
      if (c === '>' || c === '<') throw new Error('redirection is not supported (read-only file system)');
      cur += c;
      has = true;
    }
    if (q) throw new Error(`unexpected EOF while looking for matching \`${q}'`);
    pushCmd(null);
    return cmds;
  }
  function opts(args) {
    const flags = new Set();
    const pos = [];
    let end = false;
    for (const a of args) {
      if (!end && a === '--') { end = true; continue; }
      if (!end && a.startsWith('--')) { flags.add(a); continue; }
      if (!end && a.startsWith('-') && a.length > 1) { for (const ch of a.slice(1)) flags.add(ch); continue; }
      pos.push(a);
    }
    return { flags, pos };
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
    const a = el('a', 'nm ' + (isDir ? 'c-dir' : fileClass(entry.name)), text);
    if (isDir) {
      a.href = '#';
      a.title = 'open folder';
      a.addEventListener('click', (e) => { e.preventDefault(); runCommand(`cd ${shq(relLabel(segs))} && ls -l`, true); });
    } else {
      a.href = dlUrl(segs);
      a.title = `download ${entry.name}`;
      a.addEventListener('click', (e) => { e.preventDefault(); runCommand(`get ${shq(relLabel(segs))}`, true); });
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

  // ----------------------------------------------------------- commands --
  const COMMANDS = {
    help: {
      desc: 'show this help',
      run() {
        println(sp('vault shell', 'c-bold'), sp(' — commands:', 'c-dim'));
        const g = el('div', 'help');
        for (const [name, c] of Object.entries(COMMANDS)) {
          if (c.hidden) continue;
          const b = el('button', 'cmdlink c-ok', c.usage || name);
          b.type = 'button';
          b.title = 'insert into prompt';
          b.addEventListener('click', () => {
            input.value = name + ' ';
            focusInput();
            input.setSelectionRange(input.value.length, input.value.length);
          });
          const cell = sp(null);
          cell.append(b);
          g.append(cell, sp(c.desc + (c.aliases ? `  (${c.aliases.join(', ')})` : ''), 'help-desc c-dim'));
        }
        out.append(g);
        blank();
        dim('Tips: Tab completes names, ↑/↓ browse history, Ctrl+L clears the screen.');
        dim('      Click a file to download it, click a folder to open it.');
        dim('      Wildcards work: get *.mp4   ·   chain commands: cd docs && ls');
      },
    },
    ls: {
      usage: 'ls [-l] [path]',
      desc: 'list files (-l: sizes and dates)',
      aliases: ['ll', 'dir'],
      async run(args, name) {
        const { flags, pos } = opts(args);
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
        });
        return ok;
      },
    },
    cd: {
      usage: 'cd [dir]',
      desc: 'change directory (cd .. / cd - / cd ~)',
      async run(args) {
        const { pos } = opts(args);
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
      desc: 'print current directory',
      run() { println(`/home/${S.user}` + (S.cwd.length ? '/' + S.cwd.join('/') : '')); },
    },
    get: {
      usage: 'get <file|dir>...',
      desc: 'download files; a folder downloads as .zip',
      aliases: ['download', 'wget', 'curl'],
      async run(args, name) {
        const { pos } = opts(args);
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
          const fname = e.type === 'dir' ? `${t.segs.length ? e.name : S.host}.zip` : e.name;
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
      async run(args) {
        const { pos } = opts(args);
        if (!pos.length) { err('cat: missing file operand'); return false; }
        const { targets, ok: globOk } = await expand(pos, 'cat');
        let ok = globOk;
        for (const t of targets) {
          const r = await api('/api/cat?path=' + qs(t.segs));
          if (!r.ok) { err(`cat: ${t.label}: ${r.data.error || 'error ' + r.status}`); ok = false; continue; }
          out.append(el('div', 'cat', r.data.text.replace(/\n$/, '')));
        }
        return ok;
      },
    },
    find: {
      usage: 'find [dir] [-name] <pattern>',
      desc: 'search files by name in all subfolders',
      async run(args) {
        let base = [];
        let pattern = '';
        let baseLabel = '.';
        const ni = args.indexOf('-name') >= 0 ? args.indexOf('-name') : args.indexOf('-iname');
        if (ni >= 0) { pattern = args[ni + 1] || ''; if (ni > 0) { baseLabel = args[0]; } }
        else if (args.length >= 2) { baseLabel = args[0]; pattern = args[1]; }
        else pattern = args[0] || '';
        base = resolvePath(baseLabel === '.' ? '' : baseLabel);
        const r = await api(`/api/walk?path=${qs(base)}&q=${encodeURIComponent(pattern)}`);
        if (!r.ok) { err(`find: '${baseLabel}': ${r.data.error || 'error ' + r.status}`); return false; }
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
        let depth = 32;
        const rest = [];
        for (let i = 0; i < args.length; i++) {
          if (args[i] === '-L') depth = parseInt(args[++i], 10) || 1;
          else rest.push(args[i]);
        }
        const label = rest[0] || '.';
        const base = resolvePath(rest[0]);
        const r = await api(`/api/walk?path=${qs(base)}&depth=${depth}`);
        if (!r.ok) { err(`tree: ${label}: ${r.data.error || 'error ' + r.status}`); return false; }
        const items = r.data.entries;
        // для каждого элемента — последний ли он среди «братьев»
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
        println(`${nd} director${nd === 1 ? 'y' : 'ies'}, ${nf} file${nf === 1 ? '' : 's'}`);
        if (r.data.truncated) dim('… output truncated');
        return true;
      },
    },
    clear: { desc: 'clear the screen (Ctrl+L)', aliases: ['cls'], run() { out.replaceChildren(); } },
    history: {
      desc: 'show command history',
      run(args) {
        if (args[0] === '-c') { S.history = []; S.hIndex = 0; saveHistory(); return; }
        S.history.forEach((h, i) => println(sp(String(i + 1).padStart(5, ' ') + '  ', 'c-dim'), h));
      },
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
    whoami: { desc: 'print user name', hidden: true, run() { println(S.user); } },
    hostname: { hidden: true, run() { println(S.host); } },
    date: { hidden: true, run() { println(longDate()); } },
    echo: { hidden: true, run(args) { println(args.join(' ')); } },
    uname: {
      hidden: true,
      run(args) { println(args.includes('-a') ? `Linux ${S.host} 6.1.0-vault #1 SMP x86_64 GNU/Linux` : 'Linux'); },
    },
    id: { hidden: true, run() { println(`uid=1000(${S.user}) gid=1000(${S.user}) groups=1000(${S.user})`); } },
    sudo: {
      hidden: true,
      run() { err(`${S.user} is not in the sudoers file.  This incident will be reported.`); return false; },
    },
    man: { hidden: true, run(args) { println(`No manual entry for ${args[0] || 'nothing'}. Try 'help'.`); return false; } },
    logout: {
      desc: 'end session',
      aliases: ['exit'],
      async run() {
        try { await api('/api/logout', { method: 'POST' }); } catch { /* ignore */ }
        println('logout');
        resetShellState();
        blank();
        showLoginPrompt();
        return true;
      },
    },
  };
  const ALIASES = { ll: 'ls', dir: 'ls', download: 'get', wget: 'get', curl: 'get', cls: 'clear', exit: 'logout' };
  const READONLY = new Set(['rm', 'rmdir', 'mv', 'cp', 'mkdir', 'touch', 'chmod', 'chown', 'ln', 'nano', 'vi', 'vim', 'tee', 'dd', 'shred']);

  async function exec(argv) {
    const [name, ...args] = argv;
    const cmd = COMMANDS[name] || COMMANDS[ALIASES[name]];
    if (!cmd) {
      if (READONLY.has(name)) err(`${name}: cannot modify files: Read-only file system`);
      else if (name === 'cd..') return exec(['cd', '..']);
      else err(`${name}: command not found`);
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

  async function runCommand(text, fromClick = false) {
    if (S.busy || S.mode !== 'shell') return;
    if (fromClick && input.value) input.value = '';
    echo(text);
    if (text.trim() && S.history[S.history.length - 1] !== text) {
      S.history.push(text);
      if (S.history.length > 500) S.history.shift();
      saveHistory();
    }
    S.hIndex = S.history.length;
    S.draft = '';
    setBusy(true);
    try {
      await runLine(text);
    } catch (e) {
      if (!(e instanceof AuthLost)) err(`vault: ${e.message || e}`);
    } finally {
      setBusy(false);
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
    let base = '';
    let dirPart = '';
    if (first) {
      names = [...Object.keys(COMMANDS).filter((k) => !COMMANDS[k].hidden), ...Object.keys(ALIASES)]
        .filter((n) => n.startsWith(raw)).sort();
      base = raw;
      finish = (n) => n + ' ';
    } else {
      const cut = raw.lastIndexOf('/');
      dirPart = cut >= 0 ? raw.slice(0, cut + 1) : '';
      base = raw.slice(cut + 1);
      const r = await listDir(resolvePath(dirPart));
      if (input.value !== value || r.error || r.kind !== 'dir') return;
      const dirsOnly = /^\s*cd\s/.test(head.split(/;|&&|\|\|/).pop());
      let ents = r.entries.filter((e) => (!dirsOnly || e.type === 'dir'));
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
        // как двойной Tab в bash: показать варианты
        echo(value);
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
    const sel = window.getSelection().toString();
    if (e.key === 'Enter') {
      e.preventDefault();
      if (S.busy) return;
      const v = input.value;
      input.value = '';
      if (S.mode === 'login') doLogin(v); else runCommand(v);
      return;
    }
    if (e.ctrlKey && !e.altKey && !e.metaKey) {
      const k = e.key.toLowerCase();
      if (k === 'c' && !sel && !(input.selectionStart !== input.selectionEnd && S.mode === 'shell')) {
        e.preventDefault();
        if (S.mode === 'login') { println(sp('Password: '), sp('^C')); input.value = ''; showLoginPrompt(); return; }
        echo(input.value + '^C');
        input.value = '';
        S.hIndex = S.history.length;
        scrollDown();
        return;
      }
      if (k === 'l') { e.preventDefault(); out.replaceChildren(); return; }
      if (k === 'u') { e.preventDefault(); const p = input.selectionStart; input.value = input.value.slice(p); input.setSelectionRange(0, 0); return; }
      if (k === 'w') {
        e.preventDefault();
        const p = input.selectionStart;
        const left = input.value.slice(0, p).replace(/\S+\s*$/, '');
        input.value = left + input.value.slice(p);
        input.setSelectionRange(left.length, left.length);
        return;
      }
    }
    if (S.mode !== 'shell') return;
    if (e.key === 'Tab') { e.preventDefault(); if (!S.busy) complete().catch(() => {}); return; }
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
  function showLoginPrompt() {
    println(`${S.host} login: ${S.user}`);
    setMode('login');
  }
  async function sessionLost() {
    blank();
    println(sp('Session expired or ended. Please log in again.', 'c-warn'));
    resetShellState();
    blank();
    showLoginPrompt();
  }

  async function doLogin(pw) {
    echo('');
    if (!pw) { showLoginPrompt(); return; }
    setBusy(true);
    const t0 = performance.now();
    let r;
    try {
      r = await api('/api/login', { method: 'POST', body: { password: pw } });
    } catch (e) {
      err(`login: ${e.message}`);
      setBusy(false);
      showLoginPrompt();
      return;
    }
    if (r.ok) {
      setBusy(false);
      S.user = r.data.user;
      S.host = r.data.host;
      resetShellState();
      await enterShell(true);
      return;
    }
    if (r.status === 401) {
      await sleep(Math.max(0, 900 - (performance.now() - t0)));
      blank();
      println('Login incorrect');
      if (r.data.attempts_left != null && r.data.attempts_left <= 2) {
        dim(r.data.attempts_left === 0 ? 'No attempts left — login is locked for a while.'
          : `${r.data.attempts_left} attempt${r.data.attempts_left === 1 ? '' : 's'} left before a temporary lock.`);
      }
    } else if (r.status === 429) {
      blank();
      err(`Too many failed login attempts. Try again in ${fmtWait(r.data.retry_after || 60)}.`);
    } else {
      err(`login: server error ${r.status}`);
    }
    setBusy(false);
    showLoginPrompt();
  }

  async function enterShell(fresh) {
    const me = await api('/api/me').catch(() => null);
    const d = (me && me.data) || {};
    const ss = sess();
    if (!fresh && ss) {
      const cwd = store.get('cwd', ss);
      if (Array.isArray(cwd)) S.cwd = cwd.filter((x) => typeof x === 'string');
    }
    if (ss) {
      const h = store.get('history', ss);
      if (Array.isArray(h)) { S.history = h.filter((x) => typeof x === 'string'); S.hIndex = S.history.length; }
    }
    S.mode = 'shell';
    blank();
    println(sp(`Welcome to ${S.host}!`, 'c-bold'), sp(`  ${longDate()}`, 'c-dim'));
    blank();
    if (d.files != null) {
      println(sp(' * Storage:  ', 'c-dim'),
        `${d.files} file${d.files === 1 ? '' : 's'} in ${d.dirs + 1} folder${d.dirs ? 's' : ''}, ${humanSize(d.total) || 0} total`
        + (d.stats_truncated ? '+' : ''));
      println(sp(' * Session:  ', 'c-dim'), `valid for ${d.session_hours} h`);
      if (location.protocol !== 'https:' && !/^(localhost|127\.)/.test(location.hostname)) {
        println(sp(' * WARNING:  connection is not encrypted (HTTP)', 'c-warn'));
      }
      blank();
    }
    println(sp('Type ', 'c-dim'), sp('help', 'c-ok'), sp(' for commands. Click a file name to download it.', 'c-dim'));
    blank();
    setMode('shell');
    if (S.cwd.length) {
      const st = await statPath(S.cwd).catch(() => ({ error: 1 }));
      if (st.error || st.type !== 'dir') S.cwd = [];
      renderPrompt();
    }
    await runCommand('ls -l');
  }

  async function boot() {
    applyTheme(store.get('theme') || 'default');
    setMode('boot');
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) S.fast = true;
    const meP = api('/api/me').catch(() => null);
    const secure = location.protocol === 'https:';
    const okTag = () => [sp('[  '), sp('OK', 'c-ok'), sp('  ] ')];
    const steps = [
      [...okTag(), 'Reached target ', sp('Network', 'c-bold'), '.'],
      secure
        ? [...okTag(), 'Established ', sp('TLS', 'c-bold'), ` connection to ${location.host}.`]
        : [sp('[ '), sp('WARN', 'c-warn'), sp(' ] '), 'Connection is ', sp('not encrypted', 'c-warn'), ' (plain HTTP).'],
      [...okTag(), 'Mounted ', sp('read-only file storage', 'c-bold'), '.'],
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
    S.user = me.data.user || S.user;
    S.host = me.data.host || S.host;
    println(sp('vaultOS 1.0 ', 'c-bold'), sp(`${S.host} tty1`, 'c-dim'));
    blank();
    if (me.data.authed) {
      await enterShell(false);
    } else {
      println(sp('Authorized access only.', 'c-dim'));
      blank();
      showLoginPrompt();
    }
    S.fast = false;
  }

  boot();
})();
