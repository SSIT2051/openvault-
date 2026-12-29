(function () {
  'use strict';

  const API = 'https://onionvault-api.pns2051gaimer.workers.dev';
  const PAGE = 24;
  const JUNK = new Set(['hd', 'hq', 'full', 'free', 'new', 'latest', 'best', 'porn', 'sex', 'video', 'videos', 'watch', 'update', 'uncensored']);
  const SORTS = { top: 'Trending now', latest: 'Latest videos', best: 'Top picks', old: 'Oldest' };
  const DEFAULT_SORT = 'top';
  const state = { q: '', tag: '', sort: DEFAULT_SORT, page: 1, pages: 1, items: [], home: true };

  const el = (id) => document.getElementById(id);
  const esc = (v) => String(v == null ? '' : v);
  const url = (p) => (!p ? '' : /^https?:/i.test(p) ? p : API + p);

  const grid = el('grid');
  const empty = el('empty');
  const loadMore = el('load-more');
  const label = el('result-label');
  const title = el('result-title');
  const clearFilters = el('clear-filters');
  const searchForm = el('search-form');
  const searchInput = el('search-input');
  const tagList = el('tag-list');
  const slider = el('slider');
  const featured = el('featured');
  const popularSection = el('popular-section');
  const popularGrid = el('popular-grid');
  const freshSection = el('fresh-section');
  const freshGrid = el('fresh-grid');
  const relatedBox = el('player-related');
  const relatedGrid = el('related-grid');
  const miniList = el('mini-list');
  const catList = el('cat-list');
  const toastEl = el('toast');

  let seq = 0;
  let relatedSeq = 0;
  let toastTimer = 0;
  let slideTimer = 0;
  let activeItem = null;
  let activeSource = null;
  let mirrorList = [];
  let mirrorIndex = 0;
  let mirrorTries = 0;
  let frameTimer = 0;

  // ------------------------------------------------------------ formatting

  function duration(seconds) {
    const total = Math.round(Number(seconds) || 0);
    if (!total) return '';
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    return h ? `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}` : `${m}:${String(s).padStart(2, '0')}`;
  }

  function count(n) {
    const value = Number(n) || 0;
    if (value >= 1e6) return (value / 1e6).toFixed(1).replace('.0', '') + 'M';
    if (value >= 1e3) return (value / 1e3).toFixed(1).replace('.0', '') + 'K';
    return String(value);
  }

  function ago(iso) {
    const then = Date.parse(iso || '');
    if (!then) return '';
    const days = Math.floor((Date.now() - then) / 86400000);
    if (days <= 0) return 'today';
    if (days === 1) return 'yesterday';
    if (days < 30) return days + ' days ago';
    if (days < 365) return Math.round(days / 30) + ' months ago';
    return Math.round(days / 365) + ' years ago';
  }

  function clean(text) {
    return esc(text)
      .replace(/\[[^\]]{0,24}\]|\([^)]{0,24}\)\s*$|\b(HD|UHD|4K|1080p|720p|480p)\b/gi, ' ')
      .replace(/\s{2,}/g, ' ')
      .trim();
  }

  function tags(items) {
    return (items || []).filter((t) => {
      const tag = String(t || '').trim();
      return tag && tag.length < 24 && !JUNK.has(tag.toLowerCase());
    });
  }

  // Slot order is the order a viewer should try them: the hoster with the
  // quietest player first, Doodstream last.
  const MIRROR_SLOTS = [
    ['hd1', 'HD 1', 'Streamtape'],
    ['hd2', 'HD 2', 'Byse'],
    ['hd3', 'HD 3', 'UpVid'],
    ['hd4', 'HD 4', 'Doodstream'],
  ];

  function mirrors(item) {
    const out = [];
    MIRROR_SLOTS.forEach(([key, label, host]) => {
      const embed = url(item[key + '_embed']);
      if (!embed) return;
      out.push({
        key,
        label,
        host,
        embed,
        // Straight to the hoster when the catalogue hands out the address: one
        // round trip less between the press and the first frame.
        direct: item[key + '_direct'] || '',
        open: url(item[key + '_open']) || embed,
        type: item[key + '_type'] || 'iframe',
      });
    });
    return out;
  }

  function toast(message) {
    if (!toastEl) return;
    toastEl.textContent = message;
    toastEl.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.classList.remove('show'), 2600);
  }

  // ------------------------------------------------------------ cards

  function thumbFor(item, eager) {
    const box = document.createElement('div');
    box.className = 'thumb';
    const fallback = document.createElement('div');
    fallback.className = 'thumb-fallback';
    const initial = (clean(item.title) || 'OV').replace(/[^\p{L}\p{N}]/gu, '').slice(0, 2) || 'OV';
    fallback.textContent = initial;
    const hue = (Number(item.id) * 47) % 360;
    fallback.style.background =
      `linear-gradient(135deg, hsl(${hue} 28% 22%) 0%, hsl(${(hue + 40) % 360} 30% 13%) 100%)`;
    box.append(fallback);
    if (item.thumb) {
      const img = document.createElement('img');
      img.src = url(item.thumb);
      img.alt = '';
      img.loading = eager ? 'eager' : 'lazy';
      img.decoding = 'async';
      img.referrerPolicy = 'no-referrer';
      img.width = 320;
      img.height = 200;
      if (eager) img.fetchPriority = 'high';
      img.addEventListener('load', () => fallback.remove(), { once: true });
      img.addEventListener('error', () => img.remove(), { once: true });
      box.append(img);
    }
    const time = duration(item.duration);
    if (time) {
      const badge = document.createElement('span');
      badge.className = 'duration';
      badge.textContent = time;
      box.append(badge);
    }
    const list = mirrors(item);
    if (list.length) {
      const hd = document.createElement('span');
      hd.className = 'hd-mark';
      hd.textContent = 'HD';
      box.append(hd);
    }
    return box;
  }

  function open(item) {
    if (item && item.id) location.hash = 'v=' + item.id;
    showPlayer(item);
  }

  function card(item, eager) {
    const wrap = document.createElement('article');
    wrap.className = 'card';
    const link = document.createElement('a');
    link.className = 'card-link';
    link.href = '/?v=' + item.id;
    link.addEventListener('click', (event) => {
      event.preventDefault();
      open(item);
    });

    const h3 = document.createElement('h3');
    h3.className = 'card-title';
    h3.textContent = clean(item.title) || 'Untitled video';

    const meta = document.createElement('p');
    meta.className = 'card-meta';
    const bits = [ago(item.created_at) || 'new'];
    const hosts = mirrors(item).length;
    if (hosts) bits.push(`${hosts} mirror${hosts > 1 ? 's' : ''}`);
    meta.textContent = bits.join(' · ');

    link.append(thumbFor(item, eager), h3, meta);

    const tagText = tags(item.tags).slice(0, 3).join(' · ');
    if (tagText) {
      const line = document.createElement('p');
      line.className = 'card-tags';
      line.textContent = tagText;
      link.append(line);
    }
    wrap.append(link);
    return wrap;
  }

  function mini(item) {
    const li = document.createElement('li');
    const link = document.createElement('a');
    link.className = 'mini';
    link.href = '/?v=' + item.id;
    link.addEventListener('click', (event) => {
      event.preventDefault();
      open(item);
    });
    const h3 = document.createElement('h3');
    h3.textContent = clean(item.title) || 'Untitled video';
    const meta = document.createElement('span');
    meta.className = 'mini-meta';
    meta.textContent = tags(item.tags).slice(0, 2).join(' · ') || ago(item.created_at);
    const body = document.createElement('div');
    body.append(h3, meta);

    const box = thumbFor(item, false);
    box.className = 'mini-thumb';
    const time = duration(item.duration);
    if (time) {
      const badge = document.createElement('span');
      badge.className = 'duration';
      badge.textContent = time;
      box.append(badge);
    }
    link.append(box, body);
    li.append(link);
    return li;
  }

  // ------------------------------------------------------------ data

  async function getJSON(path) {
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

  // Placeholders have the size of a real card, picture box and two title lines
  // included, so the page is already as tall as the grid it is waiting for and
  // filling it moves nothing.
  function skeletons(target, n) {
    target.replaceChildren();
    for (let i = 0; i < n; i += 1) {
      const item = document.createElement('article');
      item.className = 'card card-skeleton';
      item.innerHTML = '<div class="thumb"></div><div class="bar"></div><div class="bar"></div>';
      target.append(item);
    }
  }

  async function load(reset) {
    if (reset) {
      state.page = 1;
      state.items = [];
      skeletons(grid, PAGE);
    }
    const ticket = ++seq;
    const params = new URLSearchParams({ page: state.page, limit: PAGE, sort: state.sort });
    if (state.q) params.set('q', state.q);
    if (state.tag) params.set('tag', state.tag);

    try {
      const data = await getJSON('/api/public/catalog?' + params);
      if (ticket !== seq) return;
      state.pages = data.pages || 1;
      state.items = reset ? data.items : state.items.concat(data.items);
      if (reset) grid.replaceChildren();
      data.items.forEach((item, index) => grid.append(card(item, index < 4)));
      const first = (data.page - 1) * (data.limit || PAGE) + 1;
      const last = Math.min(data.total, first + data.items.length - 1);
      label.textContent = data.total
        ? `${data.total.toLocaleString()} videos${state.q ? ` for “${state.q}”` : ''} · showing ${first}–${last}`
        : 'Nothing here yet';
      empty.hidden = data.total !== 0;
      loadMore.hidden = data.page >= data.pages || data.total === 0;
      clearFilters.hidden = !(state.q || state.tag || state.sort !== DEFAULT_SORT);
      syncExtras();
      if (reset) setHash();
    } catch (error) {
      if (ticket !== seq) return;
      grid.replaceChildren();
      empty.hidden = false;
      loadMore.hidden = true;
      label.textContent = 'Could not load the library';
      toast('Connection failed — try again.');
    }
  }

  // The home page is three answers to three questions: what is worth opening
  // now (ranked feed), what is safest to open (most hosters), and what is new.
  // Each one is its own request, so a slow one never blanks the others.
  async function loadSections() {
    const widget = miniList.closest('.widget');
    const sections = [
      { box: popularSection, grid: popularGrid, sort: 'best', limit: 8 },
      { box: freshSection, grid: freshGrid, sort: 'latest', limit: 8 },
    ];
    sections.forEach(({ box }) => box && box.classList.add('is-loading'));
    await Promise.all([
      (async () => {
        try {
          const data = await getJSON('/api/public/catalog?limit=6&sort=top');
          const items = data.items || [];
          miniList.replaceChildren();
          items.slice(0, 5).forEach((item) => miniList.append(mini(item)));
          if (widget) widget.hidden = !items.length;
        } catch (error) {
          if (widget) widget.hidden = true;
        }
        if (widget) widget.classList.remove('is-loading');
      })(),
      ...sections.map(async ({ box, grid, sort, limit }) => {
        try {
          const data = await getJSON(`/api/public/catalog?limit=${limit}&sort=${sort}`);
          const items = data.items || [];
          grid.replaceChildren();
          items.forEach((item) => grid.append(card(item, false)));
          if (box) {
            box.dataset.empty = items.length ? '' : '1';
            box.hidden = !items.length;
          }
        } catch (error) {
          if (box) box.hidden = true;
        }
        if (box) box.classList.remove('is-loading');
      }),
    ]);
    syncExtras();
  }

  // The strips below the feed answer "what else is there", which is noise under
  // a search result or a category page.
  function syncExtras() {
    const filtered = Boolean(state.q || state.tag);
    [popularSection, freshSection].forEach((box) => {
      if (!box) return;
      box.hidden = filtered || box.dataset.empty === '1';
    });
  }

  async function loadHome() {
    if (state.q || state.tag) {
      featured.hidden = true;
      featured.classList.remove('is-loading');
      return;
    }
    try {
      // The hero needs a picture: a slide with only a gradient is a blank band.
      // The ranked feed is asked for more rows than slides because the newest
      // and best-ranked rows are the ones most likely to have no poster yet.
      const ranked = await getJSON('/api/public/catalog?limit=36&sort=top');
      const items = ranked.items || [];
      const pictured = items.filter((item) => item.has_thumb);
      renderSlider((pictured.length >= 3 ? pictured : items).slice(0, 6));
    } catch (error) {
      featured.hidden = true;
      featured.classList.remove('is-loading');
    }
  }

  function renderSlider(items) {
    if (!items.length) {
      featured.hidden = true;
      featured.classList.remove('is-loading');
      return;
    }
    slider.replaceChildren();
    slider.scrollLeft = 0;
    items.slice(0, 6).forEach((item, index) => {
      const slide = document.createElement('a');
      slide.className = 'slide';
      slide.href = '/?v=' + item.id;
      const hue = (Number(item.id) * 47) % 360;
      slide.style.background =
        `linear-gradient(135deg, hsl(${hue} 30% 20%) 0%, hsl(${(hue + 40) % 360} 32% 11%) 100%)`;
      slide.addEventListener('click', (event) => {
        event.preventDefault();
        open(item);
      });
      if (item.thumb) {
        const img = document.createElement('img');
        img.src = url(item.thumb);
        img.alt = '';
        img.decoding = 'async';
        img.referrerPolicy = 'no-referrer';
        if (index === 0) {
          img.fetchPriority = 'high';
        } else {
          img.loading = 'lazy';
        }
        img.addEventListener('error', () => img.remove(), { once: true });
        slide.append(img);
      }
      const body = document.createElement('div');
      body.className = 'slide-body';
      const kicker = document.createElement('span');
      kicker.className = 'kicker';
      kicker.textContent = index === 0 ? 'Featured' : 'New';
      const h2 = document.createElement('h2');
      h2.textContent = clean(item.title) || 'Untitled video';
      const meta = document.createElement('p');
      const parts = [duration(item.duration) || 'HD'];
      const lead = tags(item.tags)[0];
      if (lead) parts.push(lead);
      const mirrorCount = mirrors(item).length;
      if (mirrorCount) parts.push(`${mirrorCount} mirror${mirrorCount > 1 ? 's' : ''}`);
      meta.textContent = parts.join(' · ');
      body.append(kicker, h2, meta);
      slide.append(body);
      slider.append(slide);
    });
    featured.hidden = false;
    featured.classList.remove('is-loading');
    clearInterval(slideTimer);
    slideTimer = setInterval(() => {
      if (document.hidden) return;
      const width = slider.clientWidth;
      const next = slider.scrollLeft + width >= slider.scrollWidth - 8 ? 0 : slider.scrollLeft + width;
      slider.scrollTo({ left: next, behavior: 'smooth' });
    }, 7000);
  }

  async function loadMeta() {
    try {
      const data = await getJSON('/api/public/catalog/meta');
      const chips = (data.tags || [])
        .map((row) => ({ tag: String(row.tag || '').trim(), count: Number(row.count) || 0 }))
        .filter((row) => row.tag && row.tag.length < 24 && !JUNK.has(row.tag.toLowerCase()))
        .slice(0, 12);

      tagList.replaceChildren();
      chips.forEach((row) => {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'tag';
        button.textContent = row.tag;
        button.title = `${row.count.toLocaleString()} videos`;
        button.addEventListener('click', () => {
          state.tag = state.tag === row.tag ? '' : row.tag;
          state.home = !state.tag;
          syncChips();
          load(true);
          if (state.tag) window.scrollTo({ top: el('results-section').offsetTop - 70, behavior: 'smooth' });
        });
        button.dataset.tag = row.tag;
        tagList.append(button);
      });

      catList.replaceChildren();
      chips.slice(0, 8).forEach((row) => {
        const li = document.createElement('li');
        const link = document.createElement('a');
        link.href = `/?tag=${encodeURIComponent(row.tag)}`;
        link.addEventListener('click', (event) => {
          event.preventDefault();
          state.tag = row.tag;
          searchInput.value = '';
          state.q = '';
          syncChips();
          load(true);
        });
        const name = document.createElement('span');
        name.textContent = row.tag;
        const n = document.createElement('span');
        n.className = 'count';
        n.textContent = count(row.count);
        link.append(name, n);
        li.append(link);
        catList.append(li);
      });
    } catch (error) {
      /* the catalogue still works without the sidebar */
    }
  }

  function syncChips() {
    tagList.querySelectorAll('.tag').forEach((chip) => {
      chip.classList.toggle('is-active', chip.dataset.tag === state.tag);
    });
    title.textContent = state.q ? `Search: ${state.q}` : state.tag ? `Category: ${state.tag}` : (SORTS[state.sort] || SORTS[DEFAULT_SORT]);
  }

  function setHash() {
    const params = new URLSearchParams();
    if (state.q) params.set('q', state.q);
    if (state.tag) params.set('tag', state.tag);
    if (state.sort && state.sort !== DEFAULT_SORT) params.set('sort', state.sort);
    const query = params.toString();
    if (location.hash.startsWith('#v=')) return;
    history.replaceState(null, '', location.pathname + (query ? '?' + query : ''));
  }

  function readQuery() {
    const params = new URLSearchParams(location.search);
    state.q = params.get('q') || '';
    state.tag = params.get('tag') || '';
    state.sort = SORTS[params.get('sort')] ? params.get('sort') : (params.get('sort') === 'random' ? 'random' : DEFAULT_SORT);
    state.home = !state.q && !state.tag;
    searchInput.value = state.q;
    syncChips();
  }

  // ------------------------------------------------------------ player

  function stage() {
    const video = el('player-video');
    const frame = el('player-frame');
    video.pause();
    video.removeAttribute('src');
    video.onerror = null;
    video.load();
    video.hidden = true;
    frame.onload = null;
    frame.hidden = true;
    frame.src = 'about:blank';
    el('player-error').hidden = true;
    el('player-loading').hidden = true;
    if (frameTimer) {
      clearTimeout(frameTimer);
      frameTimer = 0;
    }
  }

  function settleAllMirrors() {
    el('player-error').hidden = false;
    el('player-error').textContent = mirrorList.length
      ? 'None of the mirrors would play. Open one directly instead.'
      : 'No mirror is online for this video yet.';
  }

  // A mirror that will not play used to be a dead end: the viewer saw the
  // hoster's own "The player didn't load" and nothing else. Now every open
  // keeps the full list, and a failure moves to the next mirror, once round.
  function nextMirror() {
    if (!mirrorList.length) return;
    if (mirrorTries >= mirrorList.length) {
      settleAllMirrors();
      return;
    }
    mirrorTries += 1;
    mirrorIndex = (mirrorIndex + 1) % mirrorList.length;
    play(mirrorList[mirrorIndex]);
  }

  function play(source) {
    if (!source) return;
    activeSource = source;
    const at = mirrorList.indexOf(source);
    if (at >= 0) mirrorIndex = at;
    stage();
    el('player-mode').textContent = source.label;
    el('player-open').href = source.open || source.embed;
    el('player-next').hidden = mirrorList.length < 2;
    el('player-sources').querySelectorAll('.source-btn').forEach((button) => {
      button.classList.toggle('is-active', button.dataset.key === source.key);
    });
    const video = el('player-video');
    const frame = el('player-frame');
    // UpVid hands out a plain mp4 on a CDN, so it plays in a video element and
    // no hoster page loads at all. Every other mirror is its own player.
    if (source.type === 'video') {
      video.onerror = () => nextMirror();
      video.referrerPolicy = 'no-referrer';
      video.src = source.direct || source.embed;
      video.hidden = false;
      video.play().catch(() => {});
      return;
    }
    frame.onload = () => {
      if (frameTimer) {
        clearTimeout(frameTimer);
        frameTimer = 0;
      }
    };
    frame.referrerPolicy = 'no-referrer';
    frame.src = source.direct || source.embed;
    frame.hidden = false;
    // A cross-origin frame reports no error, so a hoster that never answers at
    // all is caught by the missing load event. A blank page that did load still
    // needs the button, which is why it stays in sight.
    frameTimer = window.setTimeout(() => {
      frameTimer = 0;
      nextMirror();
    }, 15000);
  }

  function showPlayer(item) {
    if (!item) return;
    activeItem = item;
    el('player-title').textContent = clean(item.title) || 'Untitled video';
    el('player-eyebrow').textContent = [
      tags(item.tags).slice(0, 2).join(' · '),
      ago(item.created_at),
    ].filter(Boolean).join(' · ');
    const list = mirrors(item);
    mirrorList = list;
    mirrorIndex = 0;
    mirrorTries = 0;
    const box = el('player-sources');
    box.replaceChildren();
    list.forEach((source) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'source-btn';
      button.dataset.key = source.key;
      button.textContent = `${source.label} · ${source.host}`;
      button.addEventListener('click', () => {
        mirrorTries = 0;
        play(source);
      });
      box.append(button);
    });
    const tagBox = el('player-tags');
    tagBox.replaceChildren();
    tags(item.tags).slice(0, 8).forEach((tag) => {
      const chip = document.createElement('span');
      chip.className = 'tag';
      chip.textContent = tag;
      tagBox.append(chip);
    });
    el('player').hidden = false;
    document.body.style.overflow = 'hidden';
    loadRelated(item);
    if (!list.length) {
      el('player-next').hidden = true;
      settleAllMirrors();
      return;
    }
    const saved = localStorage.getItem('ov_source');
    play(list.find((source) => source.key === saved) || list[0]);
  }

  // Related videos: the same canonical tags, ranked. A viewer who finishes a
  // clip should not have to go back to the grid to find the next one.
  async function loadRelated(item) {
    if (!relatedBox || !relatedGrid) return;
    relatedBox.hidden = true;
    relatedGrid.replaceChildren();
    const ticket = ++relatedSeq;
    try {
      const data = await getJSON('/api/public/catalog/' + encodeURIComponent(item.id) + '/related?limit=12');
      if (ticket !== relatedSeq || !activeItem || activeItem.id !== item.id) return;
      const items = (data.items || []).filter((row) => Number(row.id) !== Number(item.id)).slice(0, 8);
      if (!items.length) return;
      items.forEach((row) => relatedGrid.append(card(row, false)));
      relatedBox.hidden = false;
    } catch (error) {
      /* the player works without the strip */
    }
  }

  function closePlayer() {
    el('player').hidden = true;
    document.body.style.overflow = '';
    mirrorList = [];
    mirrorTries = 0;
    stage();
    if (location.hash.startsWith('#v=')) history.replaceState(null, '', location.pathname + location.search);
  }

  async function openById(id) {
    if (!id) return;
    try {
      const data = await getJSON('/api/public/catalog/' + encodeURIComponent(id));
      if (data && data.item) showPlayer(data.item);
    } catch (error) {
      toast('That video is not available.');
    }
  }

  // ------------------------------------------------------------ wiring

  function resetFilters() {
    state.q = '';
    state.tag = '';
    state.sort = DEFAULT_SORT;
    searchInput.value = '';
    syncChips();
    load(true);
  }

  searchForm.addEventListener('submit', (event) => {
    event.preventDefault();
    state.q = searchInput.value.trim();
    state.page = 1;
    syncChips();
    load(true);
  });

  searchInput.addEventListener('search', () => {
    if (!searchInput.value) {
      state.q = '';
      syncChips();
      load(true);
    }
  });

  document.querySelectorAll('[data-nav]').forEach((button) => {
    button.addEventListener('click', () => {
      const what = button.dataset.nav;
      if (what === 'tag') {
        el('tag-list').scrollIntoView({ behavior: 'smooth', block: 'center' });
        return;
      }
      state.sort = what;
      state.q = '';
      state.tag = '';
      searchInput.value = '';
      syncChips();
      load(true);
    });
  });

  document.querySelectorAll('[data-more]').forEach((button) => {
    button.addEventListener('click', () => {
      state.sort = button.dataset.more;
      syncChips();
      load(true);
      window.scrollTo({ top: el('results-section').offsetTop - 70, behavior: 'smooth' });
    });
  });

  loadMore.addEventListener('click', () => {
    state.page += 1;
    load(false);
  });

  clearFilters.addEventListener('click', resetFilters);
  el('empty-clear').addEventListener('click', resetFilters);

  el('player-close').addEventListener('click', closePlayer);
  el('player-next').addEventListener('click', () => {
    mirrorTries = 0;
    nextMirror();
  });
  el('player').addEventListener('click', (event) => {
    if (event.target && event.target.id === 'player') closePlayer();
  });
  el('player-copy').addEventListener('click', async () => {
    const link = activeItem ? location.origin + '/?v=' + activeItem.id : location.href;
    try {
      await navigator.clipboard.writeText(link);
      toast('Link copied');
    } catch (error) {
      toast(link);
    }
  });

  el('slide-prev').addEventListener('click', () => {
    slider.scrollBy({ left: -slider.clientWidth, behavior: 'smooth' });
  });
  el('slide-next').addEventListener('click', () => {
    const atEnd = slider.scrollLeft + slider.clientWidth >= slider.scrollWidth - 8;
    slider.scrollTo({ left: atEnd ? 0 : slider.scrollLeft + slider.clientWidth, behavior: 'smooth' });
  });

  document.addEventListener('keydown', (event) => {
    if (event.key === 'Escape' && !el('player').hidden) closePlayer();
    if (event.key === '/' && document.activeElement !== searchInput) {
      event.preventDefault();
      searchInput.focus();
    }
  });

  function ageGate() {
    const gate = el('age-gate');
    if (localStorage.getItem('ov_age') === 'ok') return;
    gate.hidden = false;
    el('age-enter').addEventListener('click', () => {
      localStorage.setItem('ov_age', 'ok');
      gate.hidden = true;
    });
  }

  function start() {
    el('year').textContent = String(new Date().getFullYear());
    ageGate();
    readQuery();
    loadMeta();
    load(true);
    loadSections();
    loadHome();
    const fromHash = location.hash.startsWith('#v=') ? location.hash.slice(3) : '';
    const fromQuery = new URLSearchParams(location.search).get('v') || '';
    if (fromHash || fromQuery) openById(fromHash || fromQuery);
  }

  window.addEventListener('hashchange', () => {
    if (location.hash.startsWith('#v=')) openById(location.hash.slice(3));
    else if (!el('player').hidden) closePlayer();
  });

  start();
})();
