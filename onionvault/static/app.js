(() => {
  'use strict';

  const state = { status: null, settings: null, adapters: [] };
  const MULTILINE = new Set(['ytdlp_cookies']);
  const el = (id) => document.getElementById(id);

  async function api(path, options = {}) {
    const response = await fetch(path, {
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      ...options,
    });
    if (response.status === 401) {
      location.href = '/login';
      throw new Error('unauthenticated');
    }
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      throw new Error(data.detail || `HTTP ${response.status}`);
    }
    return response.json();
  }

  const bytes = (n) => {
    const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
    let value = Number(n) || 0;
    let unit = 0;
    while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit += 1; }
    return `${value.toFixed(unit ? 1 : 0)} ${units[unit]}`;
  };
  const when = (iso) => (iso ? new Date(iso).toLocaleString() : '—');

  function card(label, value, sub = '') {
    return `<div class="card"><div class="label">${label}</div><div class="value">${value}</div>` +
      (sub ? `<div class="sub">${sub}</div>` : '') + '</div>';
  }

  // A missing ffmpeg looks exactly like a broken site until the card says so.
  function toolsCard(tools) {
    const entries = Object.entries(tools);
    const missing = entries.filter(([, path]) => !path).map(([name]) => name);
    const value = entries.length ? `${entries.length - missing.length} / ${entries.length}` : '—';
    const sub = entries.length
      ? (missing.length ? `missing ${missing.join(', ')}` : 'all present')
      : 'unknown';
    return `<div class="card"><div class="label">Tools</div><div class="value">${value}</div>` +
      `<div class="sub"><span class="badge ${missing.length ? 'warn' : 'ok'}">${sub}</span></div></div>`;
  }

  function renderStatus(status) {
    state.status = status;
    const pipeline = status.pipeline || {};
    const storage = pipeline.storage || {};
    const media = status.media || {};
    const remote = status.remote || {};
    const workers = Object.entries(pipeline.workers || {})
      .map(([kind, n]) => `${kind} ${n}`).join(' · ') || 'none';
    el('status-cards').innerHTML = [
      card('Pipeline', pipeline.running ? 'running' : 'stopped', workers),
      card('Storage', storage.used_human || '—', `${storage.budget_human || '—'} budget · ${storage.free_human || '—'} free`),
      card('Catalogue', Number(remote.total || 0).toLocaleString(), `HD1 ${remote.hd1 || 0} · HD2 ${remote.hd2 || 0} · HD3 ${remote.hd3 || 0} · HD4 ${remote.hd4 || 0}`),
      card('Queue', `${(status.queues?.download?.queued || 0).toLocaleString()} dl`, `${(status.queues?.upload?.queued || 0).toLocaleString()} up queued`),
      card('Pending media', Number(media.pending || 0).toLocaleString(), `${Number(media.failed || 0).toLocaleString()} failed`),
      card('Hosters', Object.values(status.targets || {}).filter(Boolean).length + ' / 4', pipeline.upload_blocked || 'configured'),
      toolsCard(status.tools || {}),
    ].join('');

    const tbody = el('queue-table').querySelector('tbody');
    tbody.innerHTML = Object.entries(status.queues || {})
      .map(([kind, row]) => `<tr><td>${kind}</td><td>${row.queued}</td><td>${row.running}</td><td>${row.done}</td><td>${row.failed}</td></tr>`)
      .join('');
    el('pipeline-toggle').textContent = pipeline.running ? 'stop pipeline' : 'start pipeline';
  }

  async function loadEvents() {
    const data = await api('/api/events?limit=40');
    el('events').innerHTML = (data.events || []).map((event) => `
      <li><time>${when(event.ts)}</time>
      <span class="level-${event.level}">${event.kind}: ${event.message}</span></li>`).join('');
  }

  async function loadRunning() {
    const data = await api('/api/queue');
    el('running-table').querySelector('tbody').innerHTML = (data.running || []).map((job) => `
      <tr><td>${job.id}</td><td>${job.kind}</td><td>${job.media_id ?? ''}</td>
      <td>${job.node || ''}</td><td>${job.phase || ''}</td><td>${job.attempts}</td></tr>`).join('');
  }

  async function loadMedia() {
    const params = new URLSearchParams({
      q: el('media-search').value.trim(),
      status: el('media-status').value,
      limit: '50',
    });
    const data = await api('/api/media?' + params.toString());
    el('media-table').querySelector('tbody').innerHTML = (data.media || []).map((row) => {
      const mirrors = Object.entries(row.mirrors || {})
        .map(([host, ok]) => `<span class="badge ${ok ? 'ok' : ''}">${host.slice(0, 2).toUpperCase()}</span>`).join(' ');
      const title = (row.title || row.page_url || '').slice(0, 80);
      return `<tr><td><a href="${row.page_url}" target="_blank" rel="noreferrer">${row.id}</a></td>
        <td>${title}</td><td><span class="badge ${row.status === 'failed' ? 'bad' : ''}">${row.status}</span></td>
        <td>${bytes(row.size)}</td><td>${mirrors}</td>
        <td><button class="ghost" data-retry="${row.id}">retry</button>
            <button class="ghost" data-mirror="${row.id}">mirror</button>
            <button class="ghost" data-purge="${row.id}">purge</button></td></tr>`;
    }).join('');
    el('media-table').querySelectorAll('[data-retry]').forEach((button) => button.addEventListener('click', async () => {
      await api(`/api/media/${button.dataset.retry}/retry`, { method: 'POST', body: '{}' });
      loadMedia();
    }));
    el('media-table').querySelectorAll('[data-mirror]').forEach((button) => button.addEventListener('click', async () => {
      await api(`/api/media/${button.dataset.mirror}/mirror`, { method: 'POST', body: '{}' });
      loadMedia();
    }));
    el('media-table').querySelectorAll('[data-purge]').forEach((button) => button.addEventListener('click', async () => {
      await api(`/api/media/${button.dataset.purge}/purge`, { method: 'POST', body: '{}' });
      loadMedia();
    }));
  }

  async function loadSites() {
    const data = await api('/api/sites');
    state.adapters = data.adapters || [];
    el('site-adapter').innerHTML = state.adapters
      .map((adapter) => `<option value="${adapter.key}">${adapter.label}</option>`).join('');
    el('sites-table').querySelector('tbody').innerHTML = (data.sites || []).map((site) => `
      <tr><td>${site.id}</td><td><a href="${site.url}" target="_blank" rel="noreferrer">${site.url}</a></td>
      <td>${site.adapter}</td><td>${site.media_count}</td><td>${when(site.last_crawl_at)}</td>
      <td><button class="ghost" data-crawl="${site.id}">crawl</button>
          <button class="ghost" data-toggle="${site.id}" data-enabled="${site.enabled}">${site.enabled ? 'pause' : 'resume'}</button></td></tr>`).join('');
    el('sites-table').querySelectorAll('[data-crawl]').forEach((button) => button.addEventListener('click', async () => {
      await api(`/api/sites/${button.dataset.crawl}/crawl`, { method: 'POST', body: '{}' });
      loadEvents();
    }));
    el('sites-table').querySelectorAll('[data-toggle]').forEach((button) => button.addEventListener('click', async () => {
      await api(`/api/sites/${button.dataset.toggle}`, {
        method: 'PATCH',
        body: JSON.stringify({ enabled: button.dataset.enabled !== '1' }),
      });
      loadSites();
    }));
  }

  async function loadHosts(audit = null) {
    const data = audit || { audit: {} };
    if (!audit) {
      const meta = await api('/api/hosts');
      el('hosts-table').querySelector('tbody').innerHTML = Object.entries(meta.hosts || {}).map(([key, spec]) => `
        <tr><td>${spec.label}</td><td>${spec.slot}</td>
        <td><span class="badge ${(meta.active || []).includes(key) ? 'ok' : (meta.configured || []).includes(key) ? 'warn' : 'bad'}">${
          (meta.active || []).includes(key) ? 'active' : (meta.configured || []).includes(key) ? 'idle' : 'no key'
        }</span></td>
        <td colspan="3">${(meta.down || {})[key] ? `<span class="badge warn">down until ${meta.down[key].replace('T', ' ').slice(0, 16)}</span>` : ''}</td>
        <td><button class="ghost" data-resume="${key}">resume</button></td></tr>`).join('');
      return;
    }
    el('hosts-table').querySelector('tbody').innerHTML = Object.entries(data.audit || {}).map(([key, row]) => `
      <tr><td>${row.label}</td><td>${row.slot}</td>
      <td><span class="badge ${row.configured ? 'ok' : 'bad'}">${row.configured ? 'yes' : 'no'}</span></td>
      <td>${row.ok ? '<span class="badge ok">reachable</span>' : `<span class="badge warn">${(row.detail || 'unknown').slice(0, 40)}</span>`}</td>
      <td>${row.db_rows}</td><td>${row.missing_rows}</td>
      <td>${row.paused_until ? `<span class="badge warn">paused ${row.paused_until}</span>` : ''}</td>
      <td><button class="ghost" data-resume="${key}">resume</button></td></tr>`).join('');
    document.querySelectorAll('[data-resume]').forEach((button) => button.addEventListener('click', async () => {
      await api(`/api/hosts/${button.dataset.resume}/resume`, { method: 'POST', body: '{}' });
      loadHosts();
    }));
  }

  async function loadNodes() {
    const data = await api('/api/nodes');
    const rows = data.nodes || [];
    const badge = { online: 'ok', stale: 'warn', offline: 'bad' };
    el('nodes-table').querySelector('tbody').innerHTML = rows.length
      ? rows.map((row) => {
        const status = row.state || (row.online ? 'online' : 'stale');
        const forget = status === 'offline'
          ? `<button class="ghost small" data-forget="${row.name}">forget</button>` : '';
        return `<tr><td>${row.name}</td><td>${row.kind}</td>
          <td><span class="badge ${badge[status] || 'warn'}">${status}</span></td>
          <td>${row.running}</td><td>${(row.last_seen || '—').replace('T', ' ').replace('Z', '')}</td>
          <td>${forget}</td></tr>`;
      }).join('')
      : '<tr><td colspan="6" class="muted">no worker has claimed a job yet</td></tr>';
    document.querySelectorAll('[data-forget]').forEach((button) => {
      button.addEventListener('click', () => forgetNode(button.dataset.forget).catch((err) => alert(err.message)));
    });
    const local = data.local_workers ? 'local workers on' : 'local workers off (sandbox paused)';
    el('nodes-summary').textContent = `${rows.length} known node(s), ${local}`;
    const link = el('novnc-link');
    if (data.vps && data.vps.novnc) {
      link.href = data.vps.novnc;
      link.textContent = data.vps.label ? `Open ${data.vps.label} console` : 'Open VPS console';
      link.hidden = false;
    } else {
      link.hidden = true;
    }
  }

  async function forgetNode(name) {
    await api(`/api/nodes/${encodeURIComponent(name)}`, { method: 'DELETE' });
    await loadNodes();
  }

  function checkRow(label, probe) {
    if (!probe) return `<tr><td>${label}</td><td><span class="badge warn">not set</span></td><td class="muted">—</td></tr>`;
    const detail = probe.ok
      ? `${probe.status || ''} ${probe.ms != null ? `${probe.ms} ms` : ''}`.trim()
      : (probe.error || 'failed');
    return `<tr><td>${label}</td><td><span class="badge ${probe.ok ? 'ok' : 'bad'}">${probe.ok ? 'up' : 'down'}</span></td>
      <td>${detail}</td></tr>`;
  }

  async function loadVps() {
    let data;
    try {
      data = await api('/api/vps/status');
    } catch (err) {
      el('vps-summary').textContent = `probe failed: ${err.message}`;
      return;
    }
    const remote = data.remote || [];
    const alive = remote.filter((node) => node.alive).length;
    el('vps-summary').textContent = data.configured || remote.length
      ? `${data.label}: ${data.ok ? 'answering' : 'not answering'}; ${alive} of ${remote.length} worker node(s) reporting`
      : 'no worker node has checked in yet';
    el('vps-table').querySelector('tbody').innerHTML = [
      checkRow('control API', data.control),
      checkRow('console page', data.page),
      checkRow('noVNC websocket', data.websocket),
    ].concat(remote.map((node) => {
      const age = node.age_seconds == null ? 'never' : `${node.age_seconds}s ago`;
      return `<tr><td>${node.name}</td>
        <td><span class="badge ${node.alive ? 'ok' : 'bad'}">${node.alive ? 'reporting' : 'silent'}</span></td>
        <td>${age}</td></tr>`;
    })).join('');
  }

  async function loadBackupStatus() {
    const data = await api('/api/backup/status');
    const last = data.last_at ? data.last_at.replace('T', ' ').replace('Z', '') : 'never';
    const when = data.due ? 'due now' : `next in ${data.interval_minutes}m`;
    el('backup-status').textContent = `last ${last} · ${when} · branch ${data.branch}`;
  }

  async function runBackup() {
    el('backup-status').textContent = 'building backup…';
    const data = await api('/api/backup/run', { method: 'POST', body: '{}' });
    const info = data.result || {};
    el('backup-status').textContent = info.error
      ? `failed: ${info.error}`
      : `${Math.round((info.bytes || 0) / 1024)} KiB, ${info.media_count || 0} rows${info.pushed ? ' pushed' : ''}`;
  }

  async function loadSettings() {
    const data = await api('/api/settings');
    state.settings = data.settings;
    const secrets = new Set(data.secrets || []);
    el('settings-form').innerHTML = Object.entries(data.settings)
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([key, value]) => {
        const isSecret = secrets.has(key);
        const type = typeof value === 'boolean' ? 'checkbox' : (typeof value === 'number' ? 'number' : 'text');
        if (MULTILINE.has(key)) {
          // A cookie file is one row per site; a single-line input would eat the newlines.
          return `<label class="${isSecret ? 'secret' : ''}">${key}
            <textarea name="${key}" rows="3" placeholder="${isSecret ? 'paste the Netscape cookie file' : ''}"></textarea></label>`;
        }
        if (type === 'checkbox') {
          return `<label>${key}<input type="checkbox" name="${key}" ${value ? 'checked' : ''}></label>`;
        }
        return `<label class="${isSecret ? 'secret' : ''}">${key}
          <input type="${isSecret ? 'password' : type}" name="${key}" value="${isSecret ? '' : String(value)}"
          placeholder="${isSecret ? '***' : ''}"></label>`;
      }).join('');
    const cloud = await api('/api/cloud/status');
    el('cloud-status').textContent = JSON.stringify(cloud, null, 2);
  }

  async function saveSettings() {
    const form = el('settings-form');
    const payload = {};
    form.querySelectorAll('textarea').forEach((area) => {
      if (area.value.trim() !== '') payload[area.name] = area.value;
    });
    form.querySelectorAll('input').forEach((input) => {
      if (input.type === 'checkbox') { payload[input.name] = input.checked; return; }
      if (input.value === '') return;
      payload[input.name] = input.type === 'number' ? Number(input.value) : input.value;
    });
    const result = await api('/api/settings', { method: 'PUT', body: JSON.stringify({ settings: payload }) });
    el('settings-status').textContent = `saved ${result.updated.length} keys`;
    loadSettings();
  }

  function bind() {
    document.querySelectorAll('[data-tab]').forEach((button) => button.addEventListener('click', () => {
      document.querySelectorAll('.tab').forEach((tab) => { tab.hidden = true; });
      document.querySelectorAll('[data-tab]').forEach((other) => other.classList.remove('active'));
      el('tab-' + button.dataset.tab).hidden = false;
      button.classList.add('active');
      if (button.dataset.tab === 'queue') loadRunning();
      if (button.dataset.tab === 'media') loadMedia();
      if (button.dataset.tab === 'sites') loadSites();
      if (button.dataset.tab === 'hosts') loadHosts();
      if (button.dataset.tab === 'nodes') { loadNodes(); loadVps(); }
      if (button.dataset.tab === 'settings') loadSettings();
    }));

    el('backup-run').addEventListener('click', runBackup);
    el('nodes-refresh').addEventListener('click', () => { loadNodes(); loadVps(); });
    el('vps-refresh').addEventListener('click', loadVps);

    el('logout').addEventListener('click', async () => {
      await api('/api/logout', { method: 'POST', body: '{}' });
      location.href = '/login';
    });

    el('pipeline-toggle').addEventListener('click', async () => {
      const action = state.status?.pipeline?.running ? 'stop' : 'start';
      await api('/api/pipeline/' + action, { method: 'POST', body: '{}' });
      refresh();
    });

    el('clear-queue').addEventListener('click', async () => {
      await api('/api/queue/clear', { method: 'POST', body: JSON.stringify({ kind: 'download' }) });
      loadRunning();
    });

    el('refill').addEventListener('click', async () => {
      await api('/api/pipeline/restart', { method: 'POST', body: '{}' });
      loadEvents();
    });

    el('media-load').addEventListener('click', loadMedia);
    el('media-search').addEventListener('keydown', (event) => { if (event.key === 'Enter') loadMedia(); });

    el('site-form').addEventListener('submit', async (event) => {
      event.preventDefault();
      const form = new FormData(event.target);
      const body = {
        url: form.get('url'),
        adapter: form.get('adapter'),
      };
      const config = String(form.get('config') || '').trim();
      if (config) {
        try { body.config = JSON.parse(config); } catch (error) { alert('config must be JSON'); return; }
      }
      await api('/api/sites', { method: 'POST', body: JSON.stringify(body) });
      event.target.reset();
      loadSites();
    });

    el('host-audit').addEventListener('click', async () => {
      el('hosts-table').querySelector('tbody').innerHTML = '<tr><td colspan="8" class="muted">probing hosters…</td></tr>';
      loadHosts(await api('/api/hosts/audit', { method: 'POST', body: '{}' }));
    });
    el('host-repair').addEventListener('click', async () => {
      const result = await api('/api/hosts/repair', { method: 'POST', body: '{}' });
      alert(JSON.stringify(result.queued));
      loadHosts();
    });

    el('settings-save').addEventListener('click', saveSettings);

    el('cloud-bootstrap-supabase').addEventListener('click', async () => {
      el('cloud-status').textContent = 'bootstrapping from Supabase…';
      try {
        const result = await api('/api/cloud/bootstrap', { method: 'POST', body: JSON.stringify({ source: 'supabase' }) });
        el('cloud-status').textContent = JSON.stringify(result, null, 2);
      } catch (error) { el('cloud-status').textContent = String(error); }
      refresh();
    });
    el('cloud-bootstrap-turso').addEventListener('click', async () => {
      el('cloud-status').textContent = 'bootstrapping from Turso…';
      try {
        const result = await api('/api/cloud/bootstrap', { method: 'POST', body: JSON.stringify({ source: 'turso' }) });
        el('cloud-status').textContent = JSON.stringify(result, null, 2);
      } catch (error) { el('cloud-status').textContent = String(error); }
      refresh();
    });
    el('cloud-sync').addEventListener('click', async () => {
      try {
        const result = await api('/api/cloud/sync', { method: 'POST', body: '{}' });
        el('cloud-status').textContent = JSON.stringify(result, null, 2);
      } catch (error) { el('cloud-status').textContent = String(error); }
    });
  }

  async function refresh() {
    try {
      renderStatus(await api('/api/status'));
      await loadBackupStatus();
      await loadEvents();
    } catch (error) {
      if (String(error) !== 'Error: unauthenticated') console.warn(error);
    }
  }

  document.addEventListener('DOMContentLoaded', () => {
    bind();
    refresh();
    setInterval(refresh, 15000);
  });
})();
