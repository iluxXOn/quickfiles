// Загрузка файлов кусками с докачкой + панель прогресса (как в Google Drive).
import { h, api, errText, humanSize, fmtDuration, kindOf, sleep, triggerAuthLost } from './util.js';
import { t, tp } from './i18n.js';
import { icon } from './icons.js';

const CHUNK = 8 * 1024 * 1024;

function putChunk(job, offset, blob) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    const fail = (message, extra) => reject(Object.assign(new Error(message), extra));
    xhr.open('PUT', `/api/upload/${encodeURIComponent(job.id)}?offset=${offset}`);
    xhr.setRequestHeader('X-Vault', '1');
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.upload.onprogress = (e) => job.onBytes(offset + e.loaded);
    xhr.onload = () => {
      let d = {};
      try { d = JSON.parse(xhr.responseText); } catch { /* ignore */ }
      if (xhr.status === 200) resolve(d.offset);
      else fail(d.error || `HTTP ${xhr.status}`, { status: xhr.status, data: d });
    };
    xhr.onerror = () => fail(t('network error'), { retry: true });
    xhr.onabort = () => fail(t('cancelled'), { aborted: true });
    job.xhr = xhr;
    xhr.send(blob);
  });
}

/** Папки, брошенные мышкой: собираем все файлы с путями. Вызывать синхронно в обработчике drop. */
export function collectDropped(dt) {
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

export function createUploader({ onFileDone, toast }) {
  const jobs = [];
  let running = false;

  const title = h('span', { class: 'up-title' });
  const list = h('div', { class: 'up-list' });
  const panel = h('section', { class: 'up-panel', hidden: true, 'aria-label': t('Uploads') },
    h('div', { class: 'up-head' }, title,
      h('button', { class: 'icon-btn sm', type: 'button', title: t('Collapse'), onclick: () => panel.classList.toggle('collapsed') }, icon('chevron-down')),
      h('button', { class: 'icon-btn sm', type: 'button', title: t('Close'), onclick: close }, icon('close'))),
    list);

  function close() {
    if (running) {
      if (!confirm(t('Cancel all uploads?'))) return;
      jobs.forEach(cancel);
    }
    jobs.length = 0;
    list.replaceChildren();
    panel.hidden = true;
  }

  function updateTitle() {
    const active = jobs.filter((j) => j.status !== 'cancelled');
    const done = active.filter((j) => j.status === 'done').length;
    const failed = active.filter((j) => j.status === 'error').length;
    if (running) {
      const total = active.reduce((a, j) => a + j.file.size, 0) || 1;
      const sent = active.reduce((a, j) => a + (j.status === 'done' ? j.file.size : j.sent), 0);
      title.textContent = t('Uploading {0} of {1} · {2}%', done + 1, active.length, Math.floor((sent / total) * 100));
    } else if (failed) {
      title.textContent = t('{0} complete, {1} failed', tp(done, 'upload'), failed);
    } else {
      title.textContent = t('{0} complete', tp(done, 'upload'));
    }
  }

  function makeRow(job) {
    const bar = h('div', { class: 'up-bar' }, h('div', { class: 'up-fill' }));
    const status = h('span', { class: 'up-status', text: t('Waiting…') });
    const btn = h('button', { class: 'icon-btn sm', type: 'button', title: t('Cancel'), onclick: () => cancel(job) }, icon('close'));
    const row = h('div', { class: 'up-row' },
      icon(kindOf({ name: job.file.name, type: 'file' }), 'k-' + kindOf({ name: job.file.name, type: 'file' })),
      h('div', { class: 'up-main' },
        h('div', { class: 'up-name', text: job.rel, title: `${job.rel} → ${job.destLabel}` }), bar, status),
      btn);
    job.ui = { row, bar, status, btn };
    return row;
  }

  function setStatus(job, text, cls = '') {
    job.ui.status.textContent = text;
    job.ui.row.className = `up-row ${cls}`.trim();
  }

  function finishButton(job, ok) {
    job.ui.btn.replaceWith(icon(ok ? 'check' : 'close', ok ? 'up-ok' : 'up-err'));
  }

  function cancel(job) {
    if (job.status === 'done' || job.status === 'cancelled' || job.status === 'error') return;
    const wasActive = job.status === 'active';
    job.status = 'cancelled';
    if (job.xhr) job.xhr.abort();
    if (job.id && wasActive) api(`/api/upload/${encodeURIComponent(job.id)}`, { method: 'DELETE' }).catch(() => {});
    setStatus(job, t('Cancelled'), 'muted');
    finishButton(job, false);
    updateTitle();
  }

  async function uploadOne(job) {
    job.status = 'active';
    const t0 = performance.now();
    let last = 0;
    job.onBytes = (sent) => {
      job.sent = sent;
      const now = performance.now();
      if (now - last < 150 && sent < job.file.size) return;
      last = now;
      const f = job.file.size ? sent / job.file.size : 1;
      job.ui.bar.firstChild.style.setProperty('width', `${(f * 100).toFixed(1)}%`);
      const secs = (now - t0) / 1000;
      const speed = secs > 0.5 ? sent / secs : 0;
      setStatus(job, t('{0} of {1}', humanSize(sent), humanSize(job.file.size)) +
        (speed ? t(' · {0}/s · {1} left', humanSize(speed), fmtDuration((job.file.size - sent) / speed)) : ''));
      updateTitle();
    };
    setStatus(job, t('Starting…'));
    const r = await api('/api/upload', {
      method: 'POST',
      body: {
        dir: job.dest.join('/'), name: job.rel, size: job.file.size,
        mtime: job.file.lastModified ? Math.floor(job.file.lastModified / 1000) : null,
      },
    });
    if (job.status === 'cancelled') return;
    if (!r.ok) throw Object.assign(new Error(errText(r)), { fatal: r.status === 507 || r.status === 403 });
    job.id = r.data.id;
    let offset = 0;
    let retries = 0;
    while (offset < job.file.size) {
      if (job.status === 'cancelled') return;
      const end = Math.min(job.file.size, offset + CHUNK);
      try {
        offset = await putChunk(job, offset, job.file.slice(offset, end));
        retries = 0;
      } catch (e) {
        if (e.aborted || job.status === 'cancelled') return;
        if (e.status === 401) { triggerAuthLost(); throw Object.assign(new Error(t('session expired')), { fatal: true }); }
        if (e.status === 409 && e.data && typeof e.data.offset === 'number') { offset = e.data.offset; continue; }
        const transient = e.retry || (e.status >= 500 && e.status !== 507);
        if (transient && retries < 6) {
          retries++;
          setStatus(job, t('Connection problem, retry {0}/6…', retries), 'warn');
          await sleep(1000 * 2 ** (retries - 1));
          continue;
        }
        throw e;
      }
    }
    const d = await api(`/api/upload/${encodeURIComponent(job.id)}/done`, { method: 'POST' });
    if (!d.ok) throw new Error(errText(d));
    job.status = 'done';
    job.ui.bar.firstChild.style.setProperty('width', '100%');
    setStatus(job, `${humanSize(job.file.size)} · ${fmtDuration((performance.now() - t0) / 1000)}` +
      (d.data.renamed ? t(' · saved as “{0}”', d.data.name) : ''), d.data.renamed ? 'done renamed' : 'done');
    finishButton(job, true);
    onFileDone(job);
  }

  async function run() {
    running = true;
    updateTitle();
    for (;;) {
      const job = jobs.find((j) => j.status === 'queued');
      if (!job) break;
      try {
        await uploadOne(job);
      } catch (e) {
        job.status = 'error';
        setStatus(job, e.message, 'error');
        finishButton(job, false);
        if (e.fatal) {
          jobs.filter((j) => j.status === 'queued').forEach((j) => { j.status = 'cancelled'; setStatus(j, t('Skipped'), 'muted'); finishButton(j, false); });
          toast(e.message, 'err');
        }
      }
      updateTitle();
    }
    running = false;
    updateTitle();
    const failed = jobs.filter((j) => j.status === 'error').length;
    if (!failed && jobs.some((j) => j.status === 'done')) toast(t('Upload complete'));
  }

  function add(items, dest, destLabel) {
    const hidden = items.filter((it) => it.rel.split('/').some((p) => p.startsWith('.')));
    if (hidden.length) toast(t('Skipped {0} (name starts with “.”)', tp(hidden.length, 'hidden')));
    const fresh = items.filter((it) => !hidden.includes(it));
    if (!fresh.length) return;
    // убрать из панели завершённые прошлые загрузки
    if (!running) { jobs.length = 0; list.replaceChildren(); }
    for (const it of fresh) {
      const job = { file: it.file, rel: it.rel, dest: [...dest], destLabel, status: 'queued', sent: 0 };
      jobs.push(job);
      list.append(makeRow(job));
    }
    panel.hidden = false;
    panel.classList.remove('collapsed');
    updateTitle();
    if (!running) run();
  }

  window.addEventListener('beforeunload', (e) => {
    if (running) { e.preventDefault(); e.returnValue = ''; }
  });

  return { el: panel, add, busy: () => running, cancelAll: () => jobs.forEach(cancel) };
}
