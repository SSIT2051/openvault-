(() => {
  'use strict';

  const storedApi = localStorage.getItem('onionvault_api') || '';
  const apiOverride = new URLSearchParams(location.search).get('api') ||
    (/prod-runtime\.all-hands\.dev|\/\/work-\d/.test(storedApi) ? '' : storedApi);
  const API = (apiOverride || 'https://onionvault-api.pns2051gaimer.workers.dev').replace(/\/+$/, '');
  const PAGE_SIZE = 24;
  const JUNK_TAGS = new Set([
    'all tags', 'hd videos', 'videos', 'video', 'porn', 'sex', 'free porn',
    'watch free', 'full video', 'new', 'latest', 'best', 'old'
  ]);

  const state = { q: '', tag: '', sort: 'latest', page: 1, pages: 1, items: [] };
  const visibleTags = (tags) => (tags || []).filter((t) => {
    const tag = String(t || '').trim();
    return tag && tag.length <= 24 && /^[\x20-\x7E]+$/.test(tag);
  });
  const el = (id) => document.getElementById(id);
  const grid = el('grid');
  const empty = el('empty');
  const loadMore = el('load-more');
  const resultLabel = el('result-label');
  const clearFilters = el('clear-filters');
  document.querySelectorAll('.dashboard-link').forEach((node) => { node.href = API + '/dashboard'; });
  const searchInput = el('search-input');
  const searchClear = el('search-clear');
  const sortSelect = el('sort-select');
  const tagList = el('tag-list');
  const player = el('player');
  const video = el('player-video');
  const frame = el('player-frame');
  const playerLoading = el('player-loading');
  const playerMode = el('player-mode');
  const playerError = el('player-error');
  const controls = el('player-controls');
  let requestSeq = 0;
  let activeItem = null;
  let activeSource = '';
  let searchTimer = 0;
  let toastTimer = 0;
  let playerTimer = 0;
  let hls = null;
  let meta = null;

  const esc = (value) => String(value == null ? '' : value);
  const mediaUrl = (path) => !path ? '' : (/^https?:\/\//i.test(path) ? path : API + path);
  const cleanTitle = (title) => esc(title)
    .replace(/\s*[-–—|⋆]\s*(Jav Guru|Cosplaytele|91porna|91porn|Pornhub|XVideos|XNXX).*$/i, '')
    .replace(/\s+/g, ' ')
    .trim();

  function humanDuration(seconds) {
    const n = Number(seconds) || 0;
    if (!n) return '';
    const h = Math.floor(n / 3600);
    const m = Math.floor((n % 3600) / 60);
    const s = Math.floor(n % 60);
    return h ? `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
             : `${m}:${String(s).padStart(2, '0')}`;
  }

  function humanCount(n) {
    n = Number(n) || 0;
    if (n >= 1e6) return (n / 1e6).toFixed(n >= 1e7 ? 0 : 1).replace(/\.0$/, '') + 'm';
    if (n >= 1e3) return (n / 1e3).toFixed(n >= 1e4 ? 0 : 1).replace(/\.0$/, '') + 'k';
    return String(n);
  }

  function timeAgo(iso) {
    if (!iso) return '';
    const t = Date.parse(iso);
    if (!Number.isFinite(t)) return '';
    const diff = Math.max(0, Date.now() - t);
    const days = Math.floor(diff / 86400000);
    if (days < 1) return 'today';
    if (days < 30) return `${days}d ago`;
    const months = Math.floor(days / 30);
    if (months < 12) return `${months}mo ago`;
    return `${Math.floor(months / 12)}y ago`;
  }

  function showToast(message) {
    const toast = el('toast');
    toast.textContent = message;
    toast.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toast.classList.remove('show'), 2200);
  }

  function setHash(extra = {}) {
    const params = new URLSearchParams();
    if (state.q) params.set('q', state.q);
    if (state.tag) params.set('tag', state.tag);
    if (state.sort !== 'latest') params.set('sort', state.sort);
    if (extra.v) params.set('v', extra.v);
    const hash = params.toString();
    history.replaceState(null, '', hash ? '#' + hash : location.pathname + location.search);
  }

  function readHash() {
    const params = new URLSearchParams(location.hash.replace(/^#/, ''));
    state.q = params.get('q') || '';
    state.tag = params.get('tag') || '';
    state.sort = params.get('sort') || 'latest';
    return params.get('v') || '';
  }

  function syncControls() {
    searchInput.value = state.q;
    searchClear.hidden = !state.q;
    sortSelect.value = state.sort;
    [...document.querySelectorAll('.navlink')].forEach((b) => {
      const tag = b.dataset.tag || '';
      const sort = b.dataset.sort || '';
      b.classList.toggle('is-active', tag ? tag === state.tag : (!state.tag && sort === state.sort));
    });
    [...tagList.querySelectorAll('.tag')].forEach((b) => {
      b.classList.toggle('is-active', (b.dataset.tag || '') === state.tag);
    });
    const filtered = Boolean(state.q || state.tag || state.sort !== 'latest');
    clearFilters.hidden = !filtered;
  }

  function skeleton() {
    grid.replaceChildren();
    for (let i = 0; i < 8; i++) {
      const card = document.createElement('div');
      card.className = 'card skeleton';
      const thumb = document.createElement('div');
      thumb.className = 'thumb';
      const line = document.createElement('div');
      line.className = 'line';
      const shortLine = document.createElement('div');
      shortLine.className = 'line short';
      card.append(thumb, line, shortLine);
      grid.append(card);
    }
  }

  function makeBadge(label, kind) {
    const span = document.createElement('span');
    span.className = 'badge ' + kind;
    span.textContent = label;
    return span;
  }

  function cardFor(item) {
    const card = document.createElement('article');
    card.className = 'card';

    const link = document.createElement('a');
    link.className = 'card-link';
    link.href = '#v=' + item.id;
    link.addEventListener('click', (event) => {
      event.preventDefault();
      openPlayer(item);
    });

    const thumb = document.createElement('div');
    thumb.className = 'thumb' + (item.thumb_splash ? ' splash' : '');
    const fallback = document.createElement('div');
    fallback.className = 'thumb-fallback';
    fallback.textContent = 'OV';
    thumb.append(fallback);

    if (item.thumb) {
      const img = document.createElement('img');
      img.loading = item.id > 6 ? 'lazy' : 'eager';
      img.decoding = 'async';
      img.referrerPolicy = 'no-referrer';
      img.alt = '';
      img.src = mediaUrl(item.thumb);
      img.addEventListener('load', () => fallback.remove(), { once: true });
      img.addEventListener('error', () => img.remove(), { once: true });
      thumb.append(img);
    }

    const badges = document.createElement('div');
    badges.className = 'badges';
    if (item.hd1_embed) badges.append(makeBadge('HD 1', 'ds'));
    if (item.hd2_embed || item.hd2_stream) badges.append(makeBadge('HD 2', 'st'));
    if (item.hd3_embed || item.hd3_stream) badges.append(makeBadge('HD 3', 'up'));
    if (item.hd4_embed) badges.append(makeBadge('HD 4', 'by'));
    if (item.hd5_embed || item.backup_embed) badges.append(makeBadge('Backup', 'bk'));
    thumb.append(badges);

    // Hover previews use the direct native Streamtape stream. The host's own
    // video element renders the first frames; no custom player is involved.
    const previewSrc = item.hd2_stream;
    if (previewSrc) {
      let preview = null;
      let previewTimer = 0;
      thumb.addEventListener('pointerenter', () => {
        if (preview) return;
        previewTimer = setTimeout(() => {
          preview = document.createElement('video');
          preview.className = 'card-preview';
          preview.muted = true;
          preview.loop = true;
          preview.playsInline = true;
          preview.preload = 'metadata';
          preview.src = mediaUrl(previewSrc);
          preview.addEventListener('loadeddata', () => {
            if (!preview || !preview.isConnected) return;
            thumb.classList.add('previewing');
            preview.play().catch(() => {});
          });
          thumb.append(preview);
        }, 280);
      });
      thumb.addEventListener('pointerleave', () => {
        clearTimeout(previewTimer);
        thumb.classList.remove('previewing');
        if (preview) {
          preview.pause();
          preview.removeAttribute('src');
          preview.load();
          preview.remove();
          preview = null;
        }
      });
    }

    const duration = humanDuration(item.duration);
    if (duration) {
      const badge = document.createElement('span');
      badge.className = 'duration';
      badge.textContent = duration;
      thumb.append(badge);
    }

    const title = document.createElement('h3');
    title.className = 'card-title';
    title.textContent = cleanTitle(item.title) || 'Untitled video';

    const metaLine = document.createElement('p');
    metaLine.className = 'card-meta';
    const views = document.createElement('span');
    views.textContent = humanCount(item.views) + ' views';
    const dot = document.createElement('span');
    dot.className = 'dot';
    dot.textContent = '·';
    const age = document.createElement('span');
    age.textContent = timeAgo(item.created_at);
    metaLine.append(views, dot, age);

    const tags = document.createElement('p');
    tags.className = 'card-tags';
    tags.textContent = visibleTags(item.tags).slice(0, 4).join(' · ');

    link.append(thumb, title, metaLine, tags);
    card.append(link);
    return card;
  }

  async function fetchJSON(path) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 20000);
    try {
      const response = await fetch(API + path, { signal: controller.signal, headers: { Accept: 'application/json' } });
      if (!response.ok) throw new Error('HTTP ' + response.status);
      return await response.json();
    } finally {
      clearTimeout(timer);
    }
  }

  async function load(reset = true) {
    if (reset) {
      state.page = 1;
      state.items = [];
      skeleton();
    }
    const seq = ++requestSeq;
    const params = new URLSearchParams({ page: state.page, limit: PAGE_SIZE, sort: state.sort });
    if (state.q) params.set('q', state.q);
    if (state.tag) params.set('tag', state.tag);

    try {
      const data = await fetchJSON('/api/public/catalog?' + params.toString());
      if (seq !== requestSeq) return;
      state.pages = data.pages || 1;
      state.items = reset ? data.items : state.items.concat(data.items);
      if (reset) grid.replaceChildren();
      data.items.forEach((item) => grid.append(cardFor(item)));
      const start = (data.page - 1) * data.limit + 1;
      const end = Math.min(data.total, start + data.items.length - 1);
      resultLabel.textContent = data.total
        ? `${data.total.toLocaleString()} videos${state.q ? ` for “${state.q}”` : ''} · showing ${start}–${end}`
        : 'No videos';
      empty.hidden = data.total !== 0;
      loadMore.hidden = data.page >= data.pages || data.total === 0;
    } catch (error) {
      if (seq !== requestSeq) return;
      grid.replaceChildren();
      empty.hidden = false;
      loadMore.hidden = true;
      resultLabel.textContent = 'Could not load the library';
      showToast('Connection failed. Try again.');
    }
  }

  function renderTags(tags) {
    tagList.replaceChildren();
    const chips = [{ tag: 'japanese', count: tags.find((t) => t.tag === 'japanese')?.count || 0 }];
    const seen = new Set(['japanese']);
    for (const item of tags) {
      const tag = String(item.tag || '').trim();
      if (!tag || tag.length > 24 || !/^[\x20-\x7E]+$/.test(tag)) continue;
      if (seen.has(tag.toLowerCase()) || JUNK_TAGS.has(tag.toLowerCase())) continue;
      seen.add(tag.toLowerCase());
      chips.push(item);
      if (chips.length >= 14) break;
    }
    for (const item of chips) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'tag' + (item.tag === 'japanese' ? ' tag-jp' : '');
      button.dataset.tag = item.tag;
      button.textContent = item.tag === 'japanese' ? 'Japanese' : item.tag;
      button.title = `${item.count.toLocaleString()} videos`;
      button.addEventListener('click', () => {
        state.tag = state.tag === item.tag ? '' : item.tag;
        if (state.tag === 'japanese') state.sort = 'latest';
        setHash();
        syncControls();
        load();
      });
      tagList.append(button);
    }
    syncControls();
  }

  function sourceList(item) {
    const out = [];
    if (item.hd1_embed) out.push({
      key: 'hd1', label: 'Doodstream', kind: 'embed',
      embed: mediaUrl(item.hd1_embed), open: mediaUrl(item.hd1_open),
    });
    if (item.hd2_embed) out.push({
      key: 'hd2', label: 'Streamtape', kind: 'embed',
      embed: mediaUrl(item.hd2_embed), open: mediaUrl(item.hd2_open),
    });
    // UpVid direct CDN URLs expire; its frameable /e/ player is stable and
    // still uses the host's own video controls.
    if (item.hd3_embed) out.push({
      key: 'hd3', label: 'UpVid', kind: 'embed',
      embed: mediaUrl(item.hd3_embed), open: mediaUrl(item.hd3_open),
    });
    else if (item.hd3_stream) out.push({
      key: 'hd3', label: 'UpVid', kind: 'stream', stream: mediaUrl(item.hd3_stream),
      type: 'video', native: true, open: mediaUrl(item.hd3_open),
    });
    if (item.hd4_embed) out.push({
      key: 'hd4', label: 'Byse', kind: 'embed',
      embed: mediaUrl(item.hd4_embed), open: mediaUrl(item.hd4_open),
    });
    if (item.hd5_embed || item.backup_embed) out.push({
      key: 'hd5', label: 'Byse backup', kind: 'embed',
      embed: mediaUrl(item.hd5_embed || item.backup_embed),
      open: mediaUrl(item.hd5_open || item.backup_open),
    });
    return out;
  }

  function preferredSource(sources) {
    const saved = localStorage.getItem('ov_source') || '';
    // UpVid is the primary hoster; Streamtape and Doodstream are fallbacks.
    if (saved && saved !== 'hd1') {
      const match = sources.find((s) => s.key === saved);
      if (match) return match;
    }
    return sources.find((s) => s.key === 'hd3')
      || sources.find((s) => s.key === 'hd2')
      || sources.find((s) => s.key === 'hd1')
      || sources.find((s) => s.key === 'hd4')
      || sources.find((s) => s.key === 'hd5')
      || sources[0];
  }

  function setMode(label) {
    if (playerMode) playerMode.textContent = label;
  }

  function resetStage() {
    if (hls) { hls.destroy(); hls = null; }
    video.pause();
    video.removeAttribute('src');
    video.load();
    video.controls = true;
    video.hidden = false;
    frame.hidden = true;
    frame.src = 'about:blank';
    if (playerError) playerError.hidden = true;
    // Native host players and the browser's <video controls> replace the old
    // custom control bar.
    if (controls) controls.hidden = true;
  }

  function failToOtherSource(source) {
    if (source.fallbackTried) return;
    // A stream that 410s usually means only that mirror expired. Go straight to
    // the other mirror before falling back to the same provider's iframe.
    if (source.kind === 'stream') {
      const other = sourceList(activeItem || {}).find((s) => s.key !== source.key);
      if (other) {
        activateSource({ ...other, fallbackTried: true }, false);
        return;
      }
      if (source.embed) {
        activateSource({ ...source, kind: 'embed', fallbackTried: true }, false);
        return;
      }
    }
    const other = sourceList(activeItem || {}).find((s) => s.key !== source.key);
    if (!other) {
      playerLoading.hidden = true;
      if (playerError) {
        playerError.hidden = false;
        playerError.textContent = 'This source did not load. Use “Open source”.';
      }
      return;
    }
    showToast(`${source.label} did not load — trying ${other.label}`);
    activateSource(other, false);
  }

  function activateSource(source, remember = true) {
    if (!activeItem) return;
    activeSource = source.key;
    if (remember) localStorage.setItem('ov_source', source.key);
    clearTimeout(playerTimer);
    resetStage();
    setMode(source.label);
    playerLoading.hidden = false;
    // Do not leave a grey loading layer over the host's own player if its
    // iframe event never reaches us (common with ad-gated hosts).
    playerTimer = setTimeout(() => { playerLoading.hidden = true; }, 2500);
    [...el('player-sources').querySelectorAll('.source-button')].forEach((button) => {
      button.classList.toggle('is-active', button.dataset.source === source.key);
    });
    el('player-open').href = source.open || source.embed || source.stream;

    if (source.kind === 'stream') {
      if (controls) controls.hidden = true;
      video.hidden = false;
      video.controls = true;
      if (source.type === 'hls' && window.Hls && window.Hls.isSupported()) {
        hls = new window.Hls({ maxBufferLength: 30, maxMaxBufferLength: 60, startLevel: -1 });
        hls.loadSource(source.stream);
        hls.attachMedia(video);
        hls.on(window.Hls.Events.MANIFEST_PARSED, () => video.play().catch(() => {}));
        hls.on(window.Hls.Events.ERROR, (_event, data) => {
          if (data.fatal) failToOtherSource(source);
        });
      } else {
        video.src = source.stream;
        video.play().catch(() => {});
      }
      const reveal = () => { clearTimeout(playerTimer); playerLoading.hidden = true; };
      video.onloadedmetadata = reveal;
      video.oncanplay = reveal;
      video.onloadeddata = reveal;
      video.onerror = () => { if (activeSource === source.key) failToOtherSource(source); };
      return;
    }

    frame.hidden = false;
    frame.src = source.embed;
    frame.onload = () => { clearTimeout(playerTimer); playerLoading.hidden = true; };
  }

  function openPlayer(item) {
    activeItem = item;
    el('player-title').textContent = cleanTitle(item.title) || 'Video';
    const sources = sourceList(item);
    const box = el('player-sources');
    box.replaceChildren();
    for (const source of sources) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'source-button';
      button.dataset.source = source.key;
      button.textContent = source.label;
      button.addEventListener('click', () => activateSource(source));
      box.append(button);
    }
    const tags = el('player-tags');
    tags.replaceChildren();
    for (const tag of visibleTags(item.tags).slice(0, 16)) {
      const span = document.createElement('span');
      span.className = 'tag';
      span.textContent = tag;
      tags.append(span);
    }
    player.hidden = false;
    document.body.classList.add('locked');
    const source = preferredSource(sources);
    if (source) activateSource(source, false);
    else {
      playerLoading.hidden = true;
      if (playerError) {
        playerError.hidden = false;
        playerError.textContent = 'No playable source is available yet.';
      }
    }
    setHash({ v: item.id });
    el('player-close').focus();
  }

  function closePlayer() {
    player.hidden = true;
    resetStage();
    activeItem = null;
    activeSource = '';
    document.body.classList.remove('locked');
    document.body.classList.remove('theater');
    setHash();
  }

  function formatTime(seconds) {
    if (!Number.isFinite(seconds)) return '0:00';
    const s = Math.max(0, Math.floor(seconds));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    return h ? `${h}:${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}`
             : `${m}:${String(r).padStart(2, '0')}`;
  }

  function bindPlayerControls() {
    el('pc-play').addEventListener('click', () => {
      if (video.paused) video.play().catch(() => {}); else video.pause();
    });
    video.addEventListener('play', () => { el('pc-play').textContent = '❚❚'; });
    video.addEventListener('pause', () => { el('pc-play').textContent = '▶'; });
    video.addEventListener('timeupdate', () => {
      el('pc-time').textContent = `${formatTime(video.currentTime)} / ${formatTime(video.duration)}`;
      if (Number.isFinite(video.duration) && video.duration > 0) {
        el('pc-seek').value = String(Math.round(video.currentTime / video.duration * 1000));
      }
    });
    el('pc-seek').addEventListener('input', (event) => {
      if (Number.isFinite(video.duration) && video.duration > 0) {
        video.currentTime = Number(event.target.value) / 1000 * video.duration;
      }
    });
    el('pc-mute').addEventListener('click', () => {
      video.muted = !video.muted;
      el('pc-mute').textContent = video.muted ? '🔇' : '🔊';
    });
    el('pc-speed').addEventListener('change', (event) => { video.playbackRate = Number(event.target.value); });
    el('pc-theater').addEventListener('click', () => {
      document.body.classList.toggle('theater');
      el('pc-theater').classList.toggle('is-active', document.body.classList.contains('theater'));
    });
    el('pc-full').addEventListener('click', () => {
      const stage = el('player-stage');
      if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
      else stage.requestFullscreen?.().catch(() => {});
    });
    document.addEventListener('keydown', (event) => {
      if (player.hidden) return;
      if (event.target.matches('input,select,textarea,button')) return;
      if (event.key === ' ') { event.preventDefault(); el('pc-play').click(); }
      if (event.key === 'ArrowRight') video.currentTime += 5;
      if (event.key === 'ArrowLeft') video.currentTime -= 5;
      if (event.key.toLowerCase() === 'm') el('pc-mute').click();
      if (event.key.toLowerCase() === 'f') el('pc-full').click();
    });
  }

  async function openById(id) {
    if (!id) return;
    try {
      const data = await fetchJSON('/api/public/catalog/' + encodeURIComponent(id));
      if (data && data.item) openPlayer(data.item);
    } catch (error) {
      showToast('Video unavailable');
    }
  }

  function resetFilters() {
    state.q = '';
    state.tag = '';
    state.sort = 'latest';
    setHash();
    syncControls();
    load();
  }

  function bind() {
    el('age-enter').addEventListener('click', () => {
      try { localStorage.setItem('ov_age_ok', '1'); } catch (e) {}
      el('age-gate').hidden = true;
      document.body.classList.remove('locked');
    });

    document.querySelectorAll('[data-sort]').forEach((button) => {
      button.addEventListener('click', () => {
        state.sort = button.dataset.sort;
        state.tag = '';
        el('mobile-menu').hidden = true;
        el('menu-button').setAttribute('aria-expanded', 'false');
        setHash();
        syncControls();
        load();
      });
    });
    document.querySelectorAll('[data-tag="japanese"]').forEach((button) => {
      button.addEventListener('click', () => {
        state.tag = 'japanese';
        state.sort = 'latest';
        el('mobile-menu').hidden = true;
        el('menu-button').setAttribute('aria-expanded', 'false');
        setHash();
        syncControls();
        load();
      });
    });

    sortSelect.addEventListener('change', () => {
      state.sort = sortSelect.value;
      setHash();
      syncControls();
      load();
    });

    searchInput.addEventListener('input', () => {
      const value = searchInput.value.trim();
      searchClear.hidden = !value;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => {
        state.q = value;
        setHash();
        syncControls();
        load();
      }, 320);
    });
    el('search-form').addEventListener('submit', (event) => {
      event.preventDefault();
      clearTimeout(searchTimer);
      state.q = searchInput.value.trim();
      setHash();
      syncControls();
      load();
    });
    searchClear.addEventListener('click', () => {
      searchInput.value = '';
      state.q = '';
      searchClear.hidden = true;
      setHash();
      syncControls();
      load();
      searchInput.focus();
    });

    clearFilters.addEventListener('click', resetFilters);
    el('empty-clear').addEventListener('click', resetFilters);
    loadMore.addEventListener('click', () => {
      state.page += 1;
      load(false);
    });

    bindPlayerControls();
    el('player-close').addEventListener('click', closePlayer);
    player.addEventListener('click', (event) => {
      if (event.target === player) closePlayer();
    });
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && !player.hidden) closePlayer();
    });
    el('player-copy').addEventListener('click', async () => {
      if (!activeItem) return;
      const sources = sourceList(activeItem);
      const current = sources.find((s) => s.key === activeSource) || sources[0];
      if (!current) return;
      try {
        await navigator.clipboard.writeText(current.open || current.url);
        showToast('Source link copied');
      } catch (error) {
        showToast('Copy failed');
      }
    });

    el('menu-button').addEventListener('click', () => {
      const menu = el('mobile-menu');
      const open = menu.hidden;
      menu.hidden = !open;
      el('menu-button').setAttribute('aria-expanded', String(open));
    });
  }

  async function boot() {
    bind();
    const ageOk = (() => { try { return localStorage.getItem('ov_age_ok') === '1'; } catch (e) { return false; } })();
    if (!ageOk) {
      el('age-gate').hidden = false;
      document.body.classList.add('locked');
    }

    const deepId = readHash();
    syncControls();
    skeleton();
    try {
      meta = await fetchJSON('/api/public/catalog/meta');
      const statVideos = el('stat-videos');
      const statMirrored = el('stat-mirrored');
      if (statVideos) statVideos.textContent = Number(meta.total || 0).toLocaleString();
      if (statMirrored) statMirrored.textContent = Number(meta.coverage?.both || 0).toLocaleString();
      renderTags(meta.tags || []);
    } catch (error) {
      const statVideos = el('stat-videos');
      const statMirrored = el('stat-mirrored');
      if (statVideos) statVideos.textContent = '—';
      if (statMirrored) statMirrored.textContent = '—';
    }
    await load();
    if (deepId) openById(deepId);
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
