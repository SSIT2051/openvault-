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
      card('Catalogue', Number(remote.total || 0).toLocaleString(), `HD1 ${remote.hd1 || 0} · HD2 ${remote.hd2 || 0} · HD3 ${remote.hd3 || 0} · HD4 ${remote.hd4 || 0} · HD5 ${remote.hd5 || 0}`),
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

  const MIRRORS = {
    doodstream: 'HD1', streamtape: 'HD2', upvid: 'HD3', hoster3: 'HD3',
    byse: 'HD4', byse_backup: 'HD5',
  };
  const STATUS_BADGE = {
    uploaded: 'ok', downloaded: 'warn', uploading: 'warn', downloading: 'warn',
    failed: 'bad', deferred: 'warn', purged: 'muted', invalid: 'muted', duplicate: 'muted',
  };

  function escapeHtml(text) {
    return String(text).replace(/[&<>"]/g, (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[ch]));
  }

  async function loadMedia() {
    const params = new URLSearchParams({
      q: el('media-search').value.trim(),
      status: el('media-status').value,
      limit: '50',
    });
    const data = await api('/api/media?' + params.toString());
    el('media-table').querySelector('tbody').innerHTML = (data.media || []).map((row) => {
      // UpVid is dead and Hoster3 replaces it, so their empty chips are noise.
      const mirrors = Object.entries(row.mirrors || {})
        .filter(([host, ok]) => ok || !(host === 'upvid' || host === 'hoster3'))
        .map(([host, ok]) => `<span class="badge ${ok ? 'ok' : 'muted'}" title="${host}">${MIRRORS[host] || host.slice(0, 2).toUpperCase()}</span>`).join(' ');
      const title = escapeHtml((row.title || row.page_url || '').slice(0, 80));
      return `<tr><td><a href="${row.page_url}" target="_blank" rel="noreferrer">${row.id}</a></td>
        <td>${title}</td><td><span class="badge ${STATUS_BADGE[row.status] || ''}">${row.status}</span></td>
        <td class="num">${row.size ? bytes(row.size) : '—'}</td><td>${mirrors || '<span class="muted">none</span>'}</td>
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
    if (!audit) {
      const meta = await api('/api/hosts');
      const counts = meta.counts || {};
      const rows = Object.entries(meta.hosts || {})
        .sort((a, b) => (a[1].slot || 99) - (b[1].slot || 99));
      el('hosts-table').querySelector('tbody').innerHTML = rows.map(([key, spec]) => {
        const state = (meta.down || {})[key]
          ? `<span class="badge warn">down until ${meta.down[key].replace('T', ' ').slice(0, 16)}</span>`
          : (meta.paused || {})[key]
            ? `<span class="badge warn">paused until ${meta.paused[key].replace('T', ' ').slice(0, 16)}</span>`
            : (meta.active || []).includes(key)
              ? '<span class="badge ok">active</span>'
              : (meta.configured || []).includes(key)
                ? '<span class="badge warn">idle</span>'
                : '<span class="badge bad">no key</span>';
        const count = counts[key] || {};
        return `<tr><td>${spec.label}</td>
          <td>${spec.slot || '—'}</td>
          <td>${spec.role}</td>
          <td>${state}</td>
          <td>${Number(count.files || 0).toLocaleString()}</td>
          <td>${Number(count.rows || 0).toLocaleString()}</td>
          <td>${Number(count.missing || 0).toLocaleString()}</td>
          <td><button class="ghost" data-resume="${key}">resume</button></td></tr>`;
      }).join('');
      const order = (meta.mirrors || []).map((key) => (meta.hosts[key] || {}).label || key);
      const fallback = (meta.fallback || []).map((key) => (meta.hosts[key] || {}).label || key);
      el('hosts-summary').textContent = order.length
        ? `Upload order: ${order.join(' → ')}${fallback.length ? `, then ${fallback.join(', ')} only when the rest come up short` : ''}`
        : 'No hoster is configured yet.';
    } else {
      el('hosts-table').querySelector('tbody').innerHTML = Object.entries((audit && audit.audit) || {})
        .sort((a, b) => (a[1].slot || 99) - (b[1].slot || 99))
        .map(([key, row]) => `<tr><td>${row.label}</td>
          <td>${row.slot || '—'}</td>
          <td>${row.role}</td>
          <td>${row.ok ? '<span class="badge ok">reachable</span>' : `<span class="badge warn">${(row.detail || 'unknown').slice(0, 40)}</span>`}</td>
          <td>${row.files != null ? Number(row.files).toLocaleString() : '—'}</td>
          <td>${Number(row.db_rows || 0).toLocaleString()}</td>
          <td>${Number(row.missing_rows || 0).toLocaleString()}</td>
          <td><button class="ghost" data-resume="${key}">resume</button></td></tr>`).join('');
      el('hosts-summary').textContent = 'Live probe: every hoster answered just now.';
    }
    document.querySelectorAll('[data-resume]').forEach((button) => button.addEventListener('click', async () => {
      await api(`/api/hosts/${button.dataset.resume}/resume`, { method: 'POST', body: '{}' });
      loadHosts();
    }));
  }

  async function loadNodes() {
    const data = await api('/api/nodes');
    const rank = { online: 0, stale: 1, offline: 2 };
    const rows = (data.nodes || []).slice()
      .sort((a, b) => (rank[a.state] ?? 1) - (rank[b.state] ?? 1) || a.name.localeCompare(b.name));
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
    const live = rows.filter((row) => row.state !== 'offline');
    const gone = rows.filter((row) => row.state === 'offline');
    el('nodes-summary').textContent = `${live.length} live, ${gone.length} gone · ${
      data.local_workers ? 'this box also downloads and uploads' : 'this box is API only (workers paused)'}`;
    if (gone.length) {
      el('nodes-table').querySelector('tbody').insertAdjacentHTML('beforeend',
        `<tr><td colspan="6"><button class="ghost small" data-forget-dead="${gone.length}">Forget the ${gone.length} node(s) that stopped reporting</button></td></tr>`);
      const button = el('nodes-table').querySelector('[data-forget-dead]');
      button.addEventListener('click', () => {
        gone.forEach((row) => api(`/api/nodes/${encodeURIComponent(row.name)}`, { method: 'DELETE' }).catch(() => {}));
        setTimeout(loadNodes, 400);
      });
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
    const consoleUp = Boolean(data.console_live);
    el('vps-summary').textContent = consoleUp
      ? `${alive} of ${remote.length} worker node(s) reporting; the console answers`
      : `${alive} of ${remote.length} worker node(s) reporting; no VNC server on this box, so the console stays off until one runs`;
    const link = el('novnc-link');
    if (consoleUp && data.novnc_url) {
      link.href = data.novnc_url;
      link.textContent = 'Open the console';
      link.hidden = false;
    } else {
      link.hidden = true;
    }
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

  // Settings are grouped and labelled: a flat list of a hundred raw keys is not
  // something anyone can read, and the runtime bookkeeping does not belong in a form.
  const SETTINGS_GROUPS = [
    ['hosters', 'Hosters', true],
    ['pipeline', 'Pipeline', true],
    ['sources', 'Sources and crawling', false],
    ['cloud', 'Cloud, backup and mirrors', false],
    ['site', 'Site and access', false],
    ['advanced', 'Advanced', false],
  ];
  const SETTINGS_HELP = {
    primary_host: 'Unused: the order is fixed at Byse, Streamtape, AnonMP4, UpVid, then Doodstream last.',
    min_mirror_copies: 'How many hosters must hold a video before the local file is deleted.',
    doodstream_key: 'Doodstream: My Account → API key.',
    streamtape_key: 'Streamtape: My Account → API details.',
    streamtape_login: 'Streamtape account login, used with the key.',
    byse_key: 'Byse: Settings → API key. This is the account new copies go to.',
    byse_folder: 'Byse folder for the main copies, by id. Empty means the top level.',
    byse_backup_key: 'Second Byse account for the backup copy. Empty uses the main key.',
    upvid_key: 'UpVid is dead; leave this empty unless it comes back.',
    storage_budget_gb: 'How much disk the pipeline may fill with unfinished work.',
    min_free_gb: 'Downloads stop when the disk is this close to full.',
    max_file_gb: 'Largest single file the pipeline will take on.',
    download_workers: 'Parallel downloads.',
    upload_workers: 'Parallel uploads.',
    delete_after_upload: 'Delete the local file once enough hosters hold it.',
    local_workers_enabled: 'Off turns this box into an API-only node: no crawl, download or upload here.',
    sequential_mode: 'One video at a time, start to finish.',
    validate_downloads: 'Use ffprobe to reject files that are not whole videos.',
    min_duration_ratio: 'Reject a file shorter than this share of the page’s stated length.',
    download_stall_seconds: 'Give up on a transfer that moves no bytes this long.',
    crawl_workers: 'Parallel site crawls.',
    crawl_delay_seconds: 'Pause between crawl requests.',
    clearance_minutes: 'How long a solved Cloudflare check is reused.',
    sniffer_enabled: 'Watch the page in a browser to find the stream when parsing fails.',
    impersonate: 'TLS fingerprint to wear (chrome, firefox, safari). Empty uses plain requests.',
    ytdlp_cookies: 'Netscape cookie file for sites behind a login.',
    proxy: 'Proxy for outbound requests, http:// or socks5://.',
    tor_socks: 'Tor SOCKS address used when a site must be reached over Tor.',
    public_base_url: 'Public address of this control plane; hosters pull files from here.',
    supabase_url: 'Supabase project URL for the catalogue mirror.',
    turso_url: 'Turso database the public site reads.',
    sync_interval_minutes: 'How often the catalogue is pushed to Supabase and Turso.',
    backup_interval_minutes: 'How often a backup is built.',
    site_name: 'Name shown on the public site.',
    session_hours: 'Dashboard session lifetime.',
    auth_username: 'Dashboard user.',
    max_download_queue: 'Queued downloads the maintenance loop tops the queue up to.',
    remote_download_limit: 'Jobs handed to other nodes at once.',
  };
  const SETTINGS_UNITS = { _gb: ' GiB', _mb: ' MiB', _seconds: ' s', _minutes: ' min', _hours: ' h', _ms: ' ms' };
  const HIDDEN_SETTING = /(_down_|_pause_until$|down_until$|down_hits$|down_detail$|^keepalive|_last_at$|^sniff_empty_|_at$)/;
  const SETTING_GROUP_RULES = [
    ['hosters', /^(doodstream|streamtape|byse|upvid|anonmp4|hoster3|buzzheavier)_|^primary_host$|^min_mirror_copies$|^upload_(max|timeout|stale)/],
    ['sources', /^(crawl_|sniffer_|clearance_|impersonate$|user_agent$|proxy$|tor_socks$|clearnet_via_tor$|ytdlp_cookies$|chromium_path$|http_timeout$)/],
    ['cloud', /^(supabase_|turso_|sync_|backup_)/],
    ['site', /^(site_name$|public_base_url$|auth_|session_hours$|bot_|vps_)/],
  ];

  function settingGroup(key) {
    for (const [group, rule] of SETTING_GROUP_RULES) if (rule.test(key)) return group;
    return 'pipeline';
  }
  function settingLabel(key) {
    const text = key.replace(/_/g, ' ').replace(/\bgb\b/i, 'GB').replace(/^./, (c) => c.toUpperCase());
    const unit = Object.keys(SETTINGS_UNITS).find((suffix) => key.endsWith(suffix));
    return unit ? `${text} (${SETTINGS_UNITS[unit].trim()})` : text;
  }

  function settingField(key, value, isSecret) {
    const help = SETTINGS_HELP[key] ? `<small>${SETTINGS_HELP[key]}</small>` : '';
    if (MULTILINE.has(key)) {
      return `<label class="wide ${isSecret ? 'secret' : ''}"><span>${settingLabel(key)}</span>
        <textarea name="${key}" rows="3" placeholder="${isSecret ? 'paste the Netscape cookie file' : ''}"></textarea>${help}</label>`;
    }
    if (value === true || value === false || value === 'true' || value === 'false') {
      const on = value === true || value === 'true';
      return `<label class="check"><input type="checkbox" name="${key}" ${on ? 'checked' : ''}><span>${settingLabel(key)}</span>${help}</label>`;
    }
    const type = typeof value === 'number' ? 'number' : 'text';
    return `<label class="${isSecret ? 'secret' : ''}"><span>${settingLabel(key)}</span>
      <input type="${isSecret ? 'password' : type}" name="${key}" value="${isSecret ? '' : escapeHtml(value)}"
      placeholder="${isSecret ? '***' : ''}" autocomplete="off">${help}</label>`;
  }

  async function loadSettings() {
    const data = await api('/api/settings');
    state.settings = data.settings;
    const secrets = new Set(data.secrets || []);
    const buckets = new Map(SETTINGS_GROUPS.map(([id]) => [id, []]));
    Object.keys(data.settings).sort().forEach((key) => {
      if (HIDDEN_SETTING.test(key)) return;
      buckets.get(settingGroup(key)).push(settingField(key, data.settings[key], secrets.has(key)));
    });
    el('settings-form').innerHTML = SETTINGS_GROUPS.map(([id, title, open]) => {
      const fields = buckets.get(id) || [];
      if (!fields.length) return '';
      return `<details class="setting-group" ${open ? 'open' : ''}>
        <summary>${title} <span class="muted">${fields.length}</span></summary>
        <div class="grid-form">${fields.join('')}</div></details>`;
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
