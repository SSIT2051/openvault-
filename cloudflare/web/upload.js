(function () {
  'use strict';

  const API = 'https://onionvault-api.pns2051gaimer.workers.dev';

  const form = document.getElementById('upload-form');
  const zone = document.getElementById('dropzone');
  const input = document.getElementById('file');
  const progress = document.getElementById('progress');
  const bar = document.getElementById('bar');
  const result = document.getElementById('result');
  const errorBox = document.getElementById('error-box');
  const note = document.getElementById('note');
  const submit = document.getElementById('submit');
  const dropTitle = document.getElementById('drop-title');
  const dropNote = document.getElementById('drop-note');

  document.getElementById('year').textContent = String(new Date().getFullYear());

  function human(bytes) {
    const units = ['B', 'KB', 'MB', 'GB'];
    let value = Number(bytes) || 0;
    let index = 0;
    while (value >= 1024 && index < units.length - 1) {
      value /= 1024;
      index += 1;
    }
    return (value < 10 && index ? value.toFixed(1) : Math.round(value)) + ' ' + units[index];
  }

  function pick(file) {
    if (!file) return;
    dropTitle.textContent = file.name;
    dropNote.textContent = human(file.size) + ' · ready to publish';
  }

  input.addEventListener('change', () => pick(input.files[0]));

  ['dragenter', 'dragover'].forEach((name) => {
    zone.addEventListener(name, (event) => {
      event.preventDefault();
      zone.classList.add('is-over');
    });
  });

  ['dragleave', 'drop'].forEach((name) => {
    zone.addEventListener(name, (event) => {
      event.preventDefault();
      zone.classList.remove('is-over');
    });
  });

  zone.addEventListener('drop', (event) => {
    const file = event.dataTransfer?.files?.[0];
    if (!file) return;
    const bucket = new DataTransfer();
    bucket.items.add(file);
    input.files = bucket.files;
    pick(file);
  });

  function send(target, data, onProgress) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open('POST', target, true);
      xhr.responseType = 'json';
      xhr.upload.addEventListener('progress', (event) => {
        if (event.lengthComputable) onProgress(event.loaded / event.total);
      });
      xhr.addEventListener('load', () => {
        const body = xhr.response || {};
        if (xhr.status >= 200 && xhr.status < 300) resolve(body);
        else reject(new Error(body.detail || ('HTTP ' + xhr.status)));
      });
      xhr.addEventListener('error', () => reject(new Error('network')));
      xhr.addEventListener('abort', () => reject(new Error('aborted')));
      xhr.send(data);
    });
  }

  // A Worker cannot carry a video-sized body, so the control host is asked for
  // its own upload address and used first. The Worker path stays as a fallback
  // for small files.
  async function targets() {
    const out = [];
    const meta = document.querySelector('meta[name="upload-api"]')?.content || '';
    if (meta) out.push(meta);
    try {
      const response = await fetch(API + '/api/public/upload-config', { cache: 'no-store' });
      const config = await response.json();
      if (config.upload_url && !out.includes(config.upload_url)) out.push(config.upload_url);
    } catch {
      /* fall through to the Worker */
    }
    out.push(API + '/api/public/upload');
    return out;
  }

  async function upload(data, onProgress) {
    let last = null;
    for (const target of await targets()) {
      try {
        return await send(target, data, onProgress);
      } catch (error) {
        last = error;
        // A body over the Worker limit comes back as 413 from the proxy; the
        // origin URL in the meta tag avoids that path entirely.
        if (!/network|HTTP 404|HTTP 405|HTTP 413/i.test(String(error.message))) throw error;
      }
    }
    throw last || new Error('upload failed');
  }

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const file = input.files[0];
    if (!file) {
      note.textContent = 'Choose a video file first.';
      return;
    }
    if (!/^video\//.test(file.type) && !/\.(mp4|mkv|mov|webm|avi|wmv|flv|ts|m4v)$/i.test(file.name)) {
      note.textContent = 'That does not look like a video file.';
      return;
    }

    const data = new FormData();
    data.append('file', file);
    data.append('title', document.getElementById('title').value.trim());
    data.append('tags', document.getElementById('tags').value.trim());

    submit.disabled = true;
    submit.textContent = 'Uploading…';
    result.hidden = true;
    errorBox.hidden = true;
    progress.hidden = false;
    bar.style.width = '0%';
    note.textContent = 'Sending the file. Keep this tab open until it finishes.';

    try {
      const body = await upload(data, (ratio) => {
        const percent = Math.max(2, Math.round(ratio * 100));
        bar.style.width = (ratio < 1 ? percent : 96) + '%';
        submit.textContent = 'Uploading… ' + percent + '%';
      });
      bar.style.width = '100%';
      const item = body.item || {};
      const links = document.getElementById('mirror-links');
      links.replaceChildren();
      const rows = [
        ['HD 1 · Byse', item.hd1_open],
        ['HD 2 · Streamtape', item.hd2_open],
        ['HD 3 · AnonMP4', item.hd3_open],
        ['HD 4 · UpVid', item.hd4_open],
        ['HD 5 · Doodstream', item.hd5_open],
      ];
      rows.forEach(([label, href]) => {
        if (!href) return;
        const link = document.createElement('a');
        link.href = /^https?:/i.test(href) ? href : API + href;
        link.target = '_blank';
        link.rel = 'noopener';
        const slot = document.createElement('span');
        slot.className = 'slot';
        slot.textContent = label;
        const state = document.createElement('span');
        state.textContent = 'open';
        link.append(slot, state);
        links.append(link);
      });
      if (!links.children.length && item.hd2_embed) {
        const link = document.createElement('a');
        link.href = API + item.hd2_embed;
        link.textContent = 'Open the player';
        links.append(link);
      }
      document.getElementById('result-title').textContent = body.duplicate ? 'Already in the library' : 'Published';
      document.getElementById('result-note').textContent = body.duplicate
        ? 'This exact video was already uploaded, so the existing copy is shown.'
        : 'Your video is live on Streamtape and Doodstream.';
      document.getElementById('watch-link').href = item.id ? '/?v=' + item.id : '/';
      result.hidden = false;
      progress.hidden = true;
      note.textContent = 'Upload finished.';
      form.reset();
      dropTitle.textContent = 'Choose a video or drop it here';
      dropNote.textContent = 'MP4, MKV, MOV, WEBM · up to 2 GB';
    } catch (error) {
      progress.hidden = true;
      errorBox.hidden = false;
      document.getElementById('error-note').textContent = String(error.message || error);
      note.textContent = 'The upload did not finish. Try again.';
    } finally {
      submit.disabled = false;
      submit.textContent = 'Upload and publish';
    }
  });

  document.getElementById('reset').addEventListener('click', () => {
    result.hidden = true;
    errorBox.hidden = true;
    progress.hidden = true;
    dropTitle.textContent = 'Choose a video or drop it here';
    dropNote.textContent = 'MP4, MKV, MOV, WEBM · up to 2 GB';
  });
})();
