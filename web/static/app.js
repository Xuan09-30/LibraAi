/* ============================================================================
   Project Libra — Friend-First Web Companion Controller (v12.0.0)
   Obsidian Linen & Warm Brass · Sandboxed Companion · All B1–B20 Fixes Applied
   ============================================================================ */

(() => {
  'use strict';

  const RENDER_INTERVAL_MS = 50;

  // ---------------------------------------------------------------------------
  // STATE
  // ---------------------------------------------------------------------------
  const state = {
    token: '',
    user: null, // { role, is_host, email, name, display_name }
    sessions: [],
    currentSessionId: null,
    isStreaming: false,
    abortController: null,
    ttsEnabled: localStorage.getItem('libra_tts') === 'true',
    theme: localStorage.getItem('libra_theme') || 'dark',
    attachment: null, // { file_path, filename, file_type, preview_url }
    lastBriefing: null,
    pendingBugScreenshot: '',
    html2canvasLoaded: false,
    mediaRecorder: null,
    audioChunks: [],
    isRecording: false,
    providers: { google: false, github: false, email_otp: true, guest_trial: true, localhost_auto: false },
  };

  // Active progressive-rendering handle (avoids stale closures & rAF/timeout races)
  let activeStream = null;
  let renderTimer = null;
  let renderRaf = null;

  // ---------------------------------------------------------------------------
  // DOM HELPERS
  // ---------------------------------------------------------------------------
  const $ = (id) => document.getElementById(id);

  function escapeHtml(str) {
    return String(str == null ? '' : str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function safeUrl(raw) {
    const u = String(raw || '').trim();
    if (/^https?:\/\//i.test(u) || u.startsWith('/api/')) return u;
    return '#';
  }

  function setBanner(message, variant = 'info') {
    const banner = $('status-banner');
    const textEl = $('status-banner-text');
    if (!banner || !textEl) return;
    if (!message) {
      banner.hidden = true;
      textEl.textContent = '';
      return;
    }
    banner.className = `status-banner ${variant}`;
    textEl.textContent = String(message);
    banner.hidden = false;
  }

  function showToast(message, variant = 'info') {
    const shelf = $('toast-shelf');
    if (!shelf) return;
    const item = document.createElement('div');
    item.className = `toast-item ${variant}`;
    item.textContent = String(message);
    shelf.appendChild(item);
    setTimeout(() => {
      item.style.opacity = '0';
      item.style.transform = 'translateY(6px)';
      item.style.transition = 'opacity 0.2s ease, transform 0.2s ease';
      setTimeout(() => item.remove(), 220);
    }, 3400);
  }

  function authHeaders(extra = {}) {
    const h = { ...extra };
    if (state.token) {
      h.Authorization = `Bearer ${state.token}`;
    }
    return h;
  }

  async function apiFetch(url, options = {}) {
    const headers = authHeaders(options.headers || {});
    return fetch(url, {
      ...options,
      headers,
      credentials: 'same-origin',
    });
  }

  // ---------------------------------------------------------------------------
  // AUDIO QUEUE PLAYER (B14: clean stop() + queue reset)
  // ---------------------------------------------------------------------------
  class AudioQueuePlayer {
    constructor() {
      this.queue = [];
      this.currentAudio = null;
      this.playing = false;
    }

    enqueueBase64Wav(b64) {
      if (!b64) return;
      this.queue.push(b64);
      if (!this.playing) this._playNext();
    }

    _playNext() {
      if (!this.queue.length) {
        this.playing = false;
        this.currentAudio = null;
        return;
      }
      this.playing = true;
      const b64 = this.queue.shift();
      const audio = new Audio(`data:audio/wav;base64,${b64}`);
      this.currentAudio = audio;
      const done = () => {
        if (this.currentAudio === audio) {
          this.currentAudio = null;
          this._playNext();
        }
      };
      audio.onended = done;
      audio.onerror = done;
      audio.play().catch(done);
    }

    stop() {
      this.queue = [];
      this.playing = false;
      if (this.currentAudio) {
        try {
          this.currentAudio.pause();
          this.currentAudio.currentTime = 0;
          this.currentAudio.src = '';
        } catch (_) {}
        this.currentAudio = null;
      }
    }
  }

  const audioPlayer = new AudioQueuePlayer();

  // ---------------------------------------------------------------------------
  // THEME ENGINE (Obsidian Linen Dark <-> Alabaster Folio Light)
  // ---------------------------------------------------------------------------
  function applyTheme(theme) {
    const clean = theme === 'light' ? 'light' : 'dark';
    state.theme = clean;
    document.documentElement.setAttribute('data-theme', clean);
    localStorage.setItem('libra_theme', clean);

    const metaTheme = document.querySelector('meta[name="theme-color"]');
    if (metaTheme) {
      metaTheme.setAttribute('content', clean === 'light' ? '#f8f6f2' : '#141210');
    }
    const darkBtn = $('set-theme-dark');
    const lightBtn = $('set-theme-light');
    if (darkBtn) darkBtn.classList.toggle('active', clean === 'dark');
    if (lightBtn) lightBtn.classList.toggle('active', clean === 'light');
  }

  // ---------------------------------------------------------------------------
  // SAFE MARKDOWN RENDERER (B6: callback replacers immune to $& / $$, tables,
  // ordered lists, Prism highlighting, clean block unwrapping)
  // ---------------------------------------------------------------------------
  function renderMarkdown(rawText) {
    if (!rawText) return '';
    let text = String(rawText).replace(/\r\n/g, '\n');

    const blocks = [];
    const stash = (html) => {
      const idx = blocks.length;
      blocks.push(html);
      return `\u0000BLOCK_${idx}\u0000`;
    };

    // 1. Extract fenced code blocks safely
    text = text.replace(/```([a-zA-Z0-9_+-]*)\n?([\s\S]*?)```/g, (_, lang, code) => {
      const safeLang = (lang || 'plaintext').toLowerCase().replace(/[^a-z0-9_+-]/g, '') || 'plaintext';
      const cleanCode = code.replace(/\n$/, '');
      let highlighted = escapeHtml(cleanCode);
      if (window.Prism && window.Prism.languages && window.Prism.languages[safeLang]) {
        try {
          highlighted = window.Prism.highlight(cleanCode, window.Prism.languages[safeLang], safeLang);
        } catch (_) {}
      }
      const encodedCopy = escapeHtml(cleanCode);
      return stash(
        `<div class="code-block-wrap">` +
          `<div class="code-block-head"><span>${escapeHtml(safeLang)}</span>` +
          `<button type="button" class="code-copy-btn" data-copy-code="${encodedCopy}">Copy</button></div>` +
          `<pre class="language-${safeLang}"><code class="language-${safeLang}">${highlighted}</code></pre>` +
        `</div>`
      );
    });

    // 2. Extract inline code safely
    const inlines = [];
    const stashInline = (html) => {
      const idx = inlines.length;
      inlines.push(html);
      return `\u0000INLINE_${idx}\u0000`;
    };

    text = text.replace(/`([^`\n]+)`/g, (_, code) => stashInline(`<code>${escapeHtml(code)}</code>`));

    // 3. Escape remaining HTML to prevent XSS
    text = escapeHtml(text);

    // 4. Parse Markdown tables
    const lines = text.split('\n');
    const outLines = [];
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      if (
        i + 1 < lines.length &&
        line.includes('|') &&
        /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])
      ) {
        const parseRow = (r) => r.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map((c) => c.trim());
        const headers = parseRow(line);
        i += 2;
        const bodyRows = [];
        while (i < lines.length && lines[i].includes('|') && lines[i].trim() !== '') {
          bodyRows.push(parseRow(lines[i]));
          i += 1;
        }
        const ths = headers.map((h) => `<th>${formatInline(h)}</th>`).join('');
        const trs = bodyRows
          .map((row) => `<tr>${headers.map((_, idx) => `<td>${formatInline(row[idx] || '')}</td>`).join('')}</tr>`)
          .join('');
        outLines.push(stash(`<div class="md-table-wrap"><table class="md-table"><thead><tr>${ths}</tr></thead><tbody>${trs}</tbody></table></div>`));
        continue;
      }
      outLines.push(line);
      i += 1;
    }

    // 5. Block-level elements (headings, blockquotes, lists, paragraphs)
    const renderedBlocks = [];
    let listType = null;
    let listItems = [];
    let paraLines = [];

    const flushPara = () => {
      if (!paraLines.length) return;
      const joined = paraLines.join('<br>');
      renderedBlocks.push(`<p>${formatInline(joined)}</p>`);
      paraLines = [];
    };

    const flushList = () => {
      if (!listItems.length) return;
      const tag = listType === 'ol' ? 'ol' : 'ul';
      renderedBlocks.push(`<${tag}>${listItems.map((it) => `<li>${formatInline(it)}</li>`).join('')}</${tag}>`);
      listItems = [];
      listType = null;
    };

    for (const rawLine of outLines) {
      const trimmed = rawLine.trim();
      if (!trimmed) {
        flushPara();
        flushList();
        continue;
      }
      if (/^\u0000BLOCK_\d+\u0000$/.test(trimmed)) {
        flushPara();
        flushList();
        renderedBlocks.push(trimmed);
        continue;
      }
      const hMatch = trimmed.match(/^(#{1,3})\s+(.+)$/);
      if (hMatch) {
        flushPara();
        flushList();
        const lvl = hMatch[1].length;
        renderedBlocks.push(`<h${lvl}>${formatInline(hMatch[2])}</h${lvl}>`);
        continue;
      }
      const bqMatch = trimmed.match(/^&gt;\s?(.*)$/);
      if (bqMatch) {
        flushPara();
        flushList();
        renderedBlocks.push(`<blockquote>${formatInline(bqMatch[1])}</blockquote>`);
        continue;
      }
      const ulMatch = trimmed.match(/^[-*•]\s+(.+)$/);
      if (ulMatch) {
        flushPara();
        if (listType && listType !== 'ul') flushList();
        listType = 'ul';
        listItems.push(ulMatch[1]);
        continue;
      }
      const olMatch = trimmed.match(/^\d+\.\s+(.+)$/);
      if (olMatch) {
        flushPara();
        if (listType && listType !== 'ol') flushList();
        listType = 'ol';
        listItems.push(olMatch[1]);
        continue;
      }
      flushList();
      paraLines.push(rawLine);
    }
    flushPara();
    flushList();

    let html = renderedBlocks.join('\n');

    // Restore inline & block placeholders via function callbacks (immune to $& / $$!)
    html = html.replace(/\u0000INLINE_(\d+)\u0000/g, (_, idx) => inlines[Number(idx)] || '');
    html = html.replace(/\u0000BLOCK_(\d+)\u0000/g, (_, idx) => blocks[Number(idx)] || '');
    return html;
  }

  function formatInline(s) {
    let out = String(s || '');
    // Markdown links [label](url)
    out = out.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_, label, url) => {
      const href = safeUrl(url.replace(/&amp;/g, '&'));
      const target = href.startsWith('http') ? ' target="_blank" rel="noopener noreferrer"' : '';
      return `<a href="${escapeHtml(href)}"${target}>${label}</a>`;
    });
    // Bold, italic, strikethrough
    out = out.replace(/\*\*([^*\n]+)\*\*/g, (_, v) => `<strong>${v}</strong>`);
    out = out.replace(/\*([^*\n]+)\*/g, (_, v) => `<em>${v}</em>`);
    out = out.replace(/~~([^~\n]+)~~/g, (_, v) => `<del>${v}</del>`);
    return out;
  }

  // ---------------------------------------------------------------------------
  // PROGRESSIVE STREAMING RENDERER (Contract #6 preserved + B4/B5 fixed)
  // ---------------------------------------------------------------------------
  function cancelProgressiveTimers() {
    if (renderTimer !== null) {
      clearTimeout(renderTimer);
      renderTimer = null;
    }
    if (renderRaf !== null) {
      cancelAnimationFrame(renderRaf);
      renderRaf = null;
    }
  }

  function renderProgressive(force) {
    if (!activeStream) return;
    const now = performance.now();

    const commit = () => {
      renderRaf = null;
      if (!activeStream) return;
      activeStream.lastRenderAt = performance.now();

      // Update reasoning / <think> accordion cleanly WITHOUT touching answer prose
      if (activeStream.thinkText && activeStream.thinkEl) {
        activeStream.thinkEl.hidden = false;
        const contentNode = activeStream.thinkEl.querySelector('.think-content');
        if (contentNode) contentNode.textContent = activeStream.thinkText;
      }

      // Render answer prose independently
      if (activeStream.proseEl) {
        if (activeStream.answerText) {
          activeStream.proseEl.innerHTML = renderMarkdown(activeStream.answerText);
        } else if (!activeStream.done) {
          activeStream.proseEl.innerHTML = '<div class="streaming-dots" aria-label="Libra is thinking"><span></span><span></span><span></span></div>';
        }
      }
      scrollChatToBottom();
    };

    if (force) {
      cancelProgressiveTimers();
      commit();
      return;
    }

    const elapsed = now - (activeStream.lastRenderAt || 0);
    if (elapsed >= RENDER_INTERVAL_MS) {
      if (renderTimer !== null) {
        clearTimeout(renderTimer);
        renderTimer = null;
      }
      if (renderRaf === null) {
        renderRaf = requestAnimationFrame(commit);
      }
    } else if (renderTimer === null) {
      renderTimer = setTimeout(() => {
        renderTimer = null;
        if (renderRaf === null) {
          renderRaf = requestAnimationFrame(commit);
        }
      }, Math.max(0, RENDER_INTERVAL_MS - elapsed));
    }
  }

  function scrollChatToBottom() {
    const sc = $('chat-scroll');
    if (!sc) return;
    sc.scrollTop = sc.scrollHeight;
  }

  // ---------------------------------------------------------------------------
  // MESSAGE DOM BUILDERS
  // ---------------------------------------------------------------------------
  let _lastSuggestionFetchTs = 0;

  function renderStarterSuggestions(items) {
    const grid = $('starter-grid');
    if (!grid || !Array.isArray(items) || !items.length) return;
    grid.innerHTML = '';
    for (const s of items.slice(0, 3)) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'starter-card';
      btn.setAttribute('data-prompt', String(s.prompt || s.title || '').trim());
      if (s.source) btn.setAttribute('data-source', String(s.source));

      const kicker = document.createElement('span');
      kicker.className = 'starter-kicker';
      kicker.textContent = String(s.kicker || 'Idea');

      const title = document.createElement('span');
      title.className = 'starter-title';
      title.textContent = String(s.title || s.prompt || '');

      btn.appendChild(kicker);
      btn.appendChild(title);
      grid.appendChild(btn);
    }
  }

  async function loadStarterSuggestions(force = false) {
    if (!state.user) return;
    const now = Date.now();
    if (!force && now - _lastSuggestionFetchTs < 1500) return;
    _lastSuggestionFetchTs = now;
    try {
      const resp = await apiFetch('/api/suggestions');
      if (!resp.ok) return;
      const data = await resp.json();
      if (data && Array.isArray(data.suggestions) && data.suggestions.length) {
        renderStarterSuggestions(data.suggestions);
      }
    } catch (_) {}
  }

  function showEmptyState(visible) {
    const empty = $('empty-state');
    if (empty) empty.hidden = !visible;
    if (visible && state.user) {
      loadStarterSuggestions(false);
    }
  }

  function appendUserMessage(text, attachment = null) {
    showEmptyState(false);
    const list = $('messages-list');
    const row = document.createElement('article');
    row.className = 'msg-row user';

    if (attachment && attachment.filename) {
      const chip = document.createElement('div');
      chip.className = 'msg-attachment-chip';
      chip.textContent = `Attached: ${attachment.filename}`;
      row.appendChild(chip);
    }

    const bubble = document.createElement('div');
    bubble.className = 'msg-user-bubble';
    bubble.textContent = text;
    row.appendChild(bubble);

    list.appendChild(row);
    scrollChatToBottom();
    return row;
  }

  function createAssistantMessageShell() {
    showEmptyState(false);
    const list = $('messages-list');
    const row = document.createElement('article');
    row.className = 'msg-row assistant';

    const wrap = document.createElement('div');
    wrap.className = 'msg-assistant-wrap';

    const avatar = document.createElement('img');
    avatar.className = 'msg-avatar';
    avatar.src = '/static/icon.png';
    avatar.alt = 'Libra';
    avatar.width = 28;
    avatar.height = 28;

    const body = document.createElement('div');
    body.className = 'msg-assistant-body';

    // Persistent collapsible Thinking / Steps accordion (B4)
    const thinkEl = document.createElement('details');
    thinkEl.className = 'think-accordion';
    thinkEl.hidden = true;
    thinkEl.innerHTML =
      `<summary>` +
        `<svg class="think-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="9 18 15 12 9 6"/></svg>` +
        `<span class="think-label">Reasoning trace</span>` +
      `</summary>` +
      `<div class="think-content"></div>` +
      `<div class="thought-steps-list" hidden></div>`;

    const proseEl = document.createElement('div');
    proseEl.className = 'msg-prose';
    proseEl.innerHTML = '<div class="streaming-dots" aria-label="Libra is thinking"><span></span><span></span><span></span></div>';

    const mediaEl = document.createElement('div');
    mediaEl.className = 'msg-media-slot';

    const actionsEl = document.createElement('div');
    actionsEl.className = 'msg-footer-actions';
    actionsEl.hidden = true;

    body.appendChild(thinkEl);
    body.appendChild(proseEl);
    body.appendChild(mediaEl);
    body.appendChild(actionsEl);
    wrap.appendChild(avatar);
    wrap.appendChild(body);
    row.appendChild(wrap);
    list.appendChild(row);
    scrollChatToBottom();

    return { row, thinkEl, proseEl, mediaEl, actionsEl };
  }

  function appendThoughtStep(shell, step) {
    if (!shell || !shell.thinkEl || !step) return;
    const rawTitle = String(step.title || '').trim();
    const rawDetail = String(step.detail || step.thought || '').trim();
    if (!rawTitle && !rawDetail) return;

    shell.thinkEl.hidden = false;
    const stepsWrap = shell.thinkEl.querySelector('.thought-steps-list');
    if (!stepsWrap) return;
    stepsWrap.hidden = false;
    const item = document.createElement('div');
    item.className = 'thought-step-row';

    const num = document.createElement('span');
    num.className = 'thought-step-num';
    num.textContent = step.step ? `${step.step}.` : '•';

    const txt = document.createElement('span');
    const title = rawTitle ? `${rawTitle}${rawDetail ? ': ' : ''}` : '';
    txt.textContent = `${title}${rawDetail}`;

    item.appendChild(num);
    item.appendChild(txt);
    stepsWrap.appendChild(item);
  }

  function attachAssistantActions(shell, finalText) {
    if (!shell || !shell.actionsEl || !finalText) return;
    shell.actionsEl.innerHTML = '';

    const copyBtn = document.createElement('button');
    copyBtn.type = 'button';
    copyBtn.className = 'msg-action-btn';
    copyBtn.textContent = 'Copy';
    copyBtn.addEventListener('click', () => {
      navigator.clipboard?.writeText(finalText).then(() => showToast('Copied response', 'ok')).catch(() => {});
    });

    const speakBtn = document.createElement('button');
    speakBtn.type = 'button';
    speakBtn.className = 'msg-action-btn';
    speakBtn.textContent = 'Read aloud';
    speakBtn.addEventListener('click', () => speakTextViaServer(finalText));

    shell.actionsEl.appendChild(copyBtn);
    shell.actionsEl.appendChild(speakBtn);
    shell.actionsEl.hidden = false;
  }

  async function speakTextViaServer(text) {
    if (!text) return;
    try {
      const resp = await apiFetch('/api/tts', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: text.slice(0, 3800) }),
      });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        showToast(err.detail || 'Voice synthesis unavailable on this host.', 'error');
        return;
      }
      const data = await resp.json();
      if (data.audio_base64) {
        audioPlayer.stop();
        audioPlayer.enqueueBase64Wav(data.audio_base64);
      }
    } catch (_) {
      showToast('Could not reach voice synthesis service.', 'error');
    }
  }

  // ---------------------------------------------------------------------------
  // SESSIONS (Contract #6 preserved: fetchSessions, switchSession)
  // ---------------------------------------------------------------------------
  async function fetchSessions() {
    if (!state.user) return [];
    try {
      const resp = await apiFetch('/api/sessions');
      if (resp.status === 401) {
        handleUnauthorized();
        return [];
      }
      if (!resp.ok) return [];
      const data = await resp.json();
      state.sessions = Array.isArray(data.sessions) ? data.sessions : [];
      renderSessionList();
      return state.sessions;
    } catch (_) {
      return [];
    }
  }

  function renderSessionList() {
    const list = $('session-list');
    if (!list) return;
    list.innerHTML = '';

    if (!state.sessions.length) {
      const empty = document.createElement('div');
      empty.className = 'session-empty';
      empty.textContent = 'No conversations yet. Start a thread below.';
      list.appendChild(empty);
      return;
    }

    for (const s of state.sessions) {
      const sid = s.session_id || s.id;
      const item = document.createElement('div');
      item.className = `session-item${sid === state.currentSessionId ? ' active' : ''}`;
      item.dataset.sessionId = sid;

      const titleBtn = document.createElement('button');
      titleBtn.type = 'button';
      titleBtn.className = 'session-title';
      titleBtn.textContent = s.title || 'New Chat';
      titleBtn.addEventListener('click', () => {
        switchSession(sid);
        closeMobileDrawer();
      });

      const acts = document.createElement('div');
      acts.className = 'session-actions';

      const renBtn = document.createElement('button');
      renBtn.type = 'button';
      renBtn.className = 'session-act-btn';
      renBtn.title = 'Rename';
      renBtn.setAttribute('aria-label', 'Rename thread');
      renBtn.innerHTML = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>';
      renBtn.addEventListener('click', async (ev) => {
        ev.stopPropagation();
        const next = prompt('Rename conversation:', s.title || 'New Chat');
        if (!next || !next.trim()) return;
        const r = await apiFetch(`/api/sessions/${encodeURIComponent(sid)}`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ title: next.trim() }),
        });
        if (r.ok) {
          await fetchSessions();
          if (sid === state.currentSessionId) {
            $('topbar-thread-title').textContent = next.trim();
          }
        }
      });

      acts.appendChild(renBtn);

      if (sid !== 'default') {
        const delBtn = document.createElement('button');
        delBtn.type = 'button';
        delBtn.className = 'session-act-btn danger';
        delBtn.title = 'Delete';
        delBtn.setAttribute('aria-label', 'Delete thread');
        delBtn.innerHTML = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/></svg>';
        delBtn.addEventListener('click', async (ev) => {
          ev.stopPropagation();
          const r = await apiFetch(`/api/sessions/${encodeURIComponent(sid)}`, { method: 'DELETE' });
          if (r.ok) {
            if (sid === state.currentSessionId) {
              state.currentSessionId = null;
              clearMessagesView();
            }
            await fetchSessions();
          }
        });
        acts.appendChild(delBtn);
      }

      item.appendChild(titleBtn);
      item.appendChild(acts);
      list.appendChild(item);
    }
  }

  function clearMessagesView() {
    audioPlayer.stop();
    const list = $('messages-list');
    if (list) list.innerHTML = '';
    showEmptyState(true);
    const titleEl = $('topbar-thread-title');
    if (titleEl) titleEl.textContent = 'New conversation';
  }

  async function switchSession(sessionId) {
    if (!sessionId || !state.user) return;
    if (state.user.role !== 'host' && sessionId === 'default') return;
    audioPlayer.stop();
    state.currentSessionId = sessionId;
    renderSessionList();

    try {
      const resp = await apiFetch(`/api/sessions/${encodeURIComponent(sessionId)}`);
      if (!resp.ok) {
        if (resp.status === 401) handleUnauthorized();
        return;
      }
      const data = await resp.json();
      const title = (data.session && data.session.title) || 'Conversation';
      $('topbar-thread-title').textContent = title;

      const list = $('messages-list');
      list.innerHTML = '';
      const msgs = Array.isArray(data.messages) ? data.messages : [];
      if (!msgs.length) {
        showEmptyState(true);
        return;
      }
      showEmptyState(false);
      for (const m of msgs) {
        if (m.role === 'user') {
          appendUserMessage(m.content || '');
        } else {
          const shell = createAssistantMessageShell();
          const parsed = splitThinkTags(m.content || '');
          if (parsed.think) {
            shell.thinkEl.hidden = false;
            shell.thinkEl.querySelector('.think-content').textContent = parsed.think;
          }
          shell.proseEl.innerHTML = renderMarkdown(parsed.answer);
          attachAssistantActions(shell, parsed.answer);
        }
      }
      scrollChatToBottom();
      if (state.user && state.user.is_host) {
        fetchTokenSummary();
      }
    } catch (_) {
      showToast('Could not load conversation thread.', 'error');
    }
  }

  async function createNewChat() {
    if (!state.user) {
      openAuthModal();
      return;
    }
    audioPlayer.stop();
    try {
      const resp = await apiFetch('/api/sessions/new', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ title: 'New Chat' }),
      });
      if (resp.ok) {
        const data = await resp.json();
        state.currentSessionId = data.session_id;
        clearMessagesView();
        await fetchSessions();
        $('chat-input')?.focus();
      }
    } catch (_) {
      state.currentSessionId = null;
      clearMessagesView();
    }
  }

  function splitThinkTags(raw) {
    let think = '';
    const answer = String(raw || '').replace(/<think>([\s\S]*?)<\/think>/gi, (_, inner) => {
      think += (think ? '\n' : '') + inner.trim();
      return '';
    }).trim();
    return { think, answer };
  }

  // ---------------------------------------------------------------------------
  // SEND MESSAGE (SSE Streaming + Attachment Branch, B4/B5/B8/B9 fixed)
  // ---------------------------------------------------------------------------
  function setStreamingUI(active) {
    state.isStreaming = active;
    const btn = $('send-btn');
    const lbl = $('send-btn-label');
    if (!btn || !lbl) return;
    if (active) {
      btn.disabled = false;
      btn.classList.add('stop-mode');
      lbl.textContent = 'Stop';
    } else {
      btn.classList.remove('stop-mode');
      lbl.textContent = 'Send';
      updateSendButtonDisabled();
    }
  }

  function updateSendButtonDisabled() {
    if (state.isStreaming) return;
    const input = $('chat-input');
    const btn = $('send-btn');
    if (!input || !btn) return;
    btn.disabled = !(input.value.trim().length > 0 || state.attachment !== null);
  }

  function stopGeneration() {
    if (state.abortController) {
      state.abortController.abort();
      state.abortController = null;
    }
    audioPlayer.stop();
    setStreamingUI(false);
  }

  async function sendMessage(overridePrompt = null) {
    if (!state.user) {
      openAuthModal();
      return;
    }
    if (state.isStreaming) {
      stopGeneration();
      return;
    }

    const input = $('chat-input');
    const text = (overridePrompt !== null ? overridePrompt : (input ? input.value : '')).trim();
    const attached = state.attachment;
    if (!text && !attached) return;

    if (input && overridePrompt === null) {
      input.value = '';
      autoResizeTextarea(input);
    }
    clearAttachment();

    appendUserMessage(text || `Analyze ${attached.filename}`, attached);
    const shell = createAssistantMessageShell();

    state.abortController = new AbortController();
    setStreamingUI(true);

    const payload = {
      prompt: text,
      session_id: state.currentSessionId || undefined,
      synthesize_audio: state.ttsEnabled,
      stream: !attached,
    };
    if (attached) {
      payload.attached_file_path = attached.file_path;
      payload.attached_file_name = attached.filename;
      payload.attached_file_type = attached.file_type;
    }

    if (attached) {
      // Attachment non-streaming flow (B8: abort, error, audio, thought_steps)
      try {
        const resp = await apiFetch('/api/chat', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
          signal: state.abortController.signal,
        });
        if (!resp.ok) {
          const err = await resp.json().catch(() => ({}));
          throw new Error(err.detail || `Request failed (${resp.status})`);
        }
        const data = await resp.json();
        if (data.session_id) state.currentSessionId = data.session_id;
        if (data.session_title) $('topbar-thread-title').textContent = data.session_title;

        if (Array.isArray(data.thought_steps)) {
          data.thought_steps.forEach((step) => appendThoughtStep(shell, step));
        }

        const parsed = splitThinkTags(data.reply_text || '');
        if (parsed.think) {
          shell.thinkEl.hidden = false;
          shell.thinkEl.querySelector('.think-content').textContent = parsed.think;
        }
        shell.proseEl.innerHTML = renderMarkdown(parsed.answer || 'Done.');

        if (data.generated_image_url) {
          const img = document.createElement('img');
          img.className = 'msg-gen-img';
          img.src = data.generated_image_url;
          img.alt = 'Generated chart';
          shell.mediaEl.appendChild(img);
        }

        if (data.audio_base64 && state.ttsEnabled) {
          audioPlayer.enqueueBase64Wav(data.audio_base64);
        }

        attachAssistantActions(shell, parsed.answer);
        await fetchSessions();
        if (state.user && state.user.is_host) fetchTokenSummary();
      } catch (err) {
        if (err && err.name === 'AbortError') {
          shell.row.remove();
        } else {
          shell.proseEl.textContent = `Could not complete request: ${err.message || 'Network error'}`;
        }
      } finally {
        state.abortController = null;
        setStreamingUI(false);
      }
      return;
    }

    // SSE Streaming flow (B4/B5/B9)
    activeStream = {
      shell,
      thinkEl: shell.thinkEl,
      proseEl: shell.proseEl,
      thinkText: '',
      answerText: '',
      rawStreamBuf: '',
      inThinkTag: false,
      lastRenderAt: 0,
      done: false,
    };

    try {
      const resp = await apiFetch('/api/chat?stream=true', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
        signal: state.abortController.signal,
      });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || `Server returned HTTP ${resp.status}`);
      }

      const reader = resp.body.getReader();
      const decoder = new TextDecoder();
      let sseBuf = '';

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        sseBuf += decoder.decode(value, { stream: true });

        let nlIdx;
        while ((nlIdx = sseBuf.indexOf('\n\n')) !== -1) {
          const rawEvent = sseBuf.slice(0, nlIdx).trim();
          sseBuf = sseBuf.slice(nlIdx + 2);
          if (!rawEvent.startsWith('data:')) continue;
          const jsonStr = rawEvent.slice(5).trim();
          if (!jsonStr || jsonStr === '[DONE]') continue;

          let evt;
          try {
            evt = JSON.parse(jsonStr);
          } catch (_) {
            continue;
          }

          if (evt.type === 'meta') {
            if (evt.session_id) state.currentSessionId = evt.session_id;
            if (evt.session_title) $('topbar-thread-title').textContent = evt.session_title;
          } else if (evt.type === 'thought') {
            activeStream.thinkText += String(evt.content || '');
            renderProgressive(false);
          } else if (evt.type === 'thought_step' && evt.step) {
            appendThoughtStep(shell, evt.step);
          } else if (evt.type === 'clear') {
            // Reset answer + partial tag buffers cleanly — NEVER wipe thinkEl! (B4, F8)
            activeStream.answerText = '';
            activeStream.rawStreamBuf = '';
            activeStream.inThinkTag = false;
            renderProgressive(false);
          } else if (evt.type === 'token') {
            ingestStreamToken(String(evt.content || ''));
            renderProgressive(false);
          } else if (evt.type === 'error') {
            flushStreamBuffer();
            const errMsg = String(evt.message || 'Response interrupted.');
            showToast(errMsg, 'error');
            if (!activeStream.answerText.trim()) {
              activeStream.answerText = errMsg;
            } else if (evt.partial) {
              activeStream.answerText += `\n\n_${errMsg}_`;
            }
            renderProgressive(true);
          } else if (evt.type === 'audio' && evt.audio_base64 && state.ttsEnabled) {
            audioPlayer.enqueueBase64Wav(evt.audio_base64);
          } else if (evt.type === 'done') {
            flushStreamBuffer();
            if (evt.reply_text && !activeStream.answerText.trim()) {
              activeStream.answerText = String(evt.reply_text);
            }
            activeStream.done = true;
            if (evt.token_metrics && state.user && state.user.is_host) {
              updateHudSpeed(evt.token_metrics.tokens_per_sec || evt.token_metrics.tok_per_sec);
            }
          }
        }
      }

      flushStreamBuffer();
      activeStream.done = true;
      renderProgressive(true);
      if (!activeStream.answerText && !activeStream.thinkText) {
        shell.row.remove();
      } else {
        attachAssistantActions(shell, activeStream.answerText);
      }

      await fetchSessions();
      if (state.user && state.user.is_host) fetchTokenSummary();
    } catch (err) {
      cancelProgressiveTimers();
      if (err && err.name === 'AbortError') {
        flushStreamBuffer();
        if (activeStream && !activeStream.answerText && !activeStream.thinkText) {
          shell.row.remove();
        } else if (activeStream) {
          activeStream.done = true;
          renderProgressive(true);
          attachAssistantActions(shell, activeStream.answerText);
        }
      } else {
        flushStreamBuffer();
        shell.proseEl.textContent = `Could not reach Libra: ${err.message || 'Connection interrupted'}`;
      }
    } finally {
      activeStream = null;
      state.abortController = null;
      setStreamingUI(false);
    }
  }

  function flushStreamBuffer() {
    if (!activeStream || !activeStream.rawStreamBuf) return;
    const rem = activeStream.rawStreamBuf;
    activeStream.rawStreamBuf = '';
    if (activeStream.inThinkTag) {
      const cleaned = rem.replace(/<\/think>/gi, '');
      activeStream.thinkText += cleaned;
      activeStream.inThinkTag = false;
    } else {
      const cleaned = rem.replace(/<\/?think>/gi, '');
      activeStream.answerText += cleaned;
    }
  }

  function ingestStreamToken(chunk) {
    if (!activeStream || !chunk) return;
    // Handle inline <think>...</think> blocks cleanly without leaking raw tags
    activeStream.rawStreamBuf += chunk;
    while (activeStream.rawStreamBuf.length) {
      if (activeStream.inThinkTag) {
        const closeIdx = activeStream.rawStreamBuf.indexOf('</think>');
        if (closeIdx !== -1) {
          activeStream.thinkText += activeStream.rawStreamBuf.slice(0, closeIdx);
          activeStream.rawStreamBuf = activeStream.rawStreamBuf.slice(closeIdx + 8);
          activeStream.inThinkTag = false;
        } else {
          // Hold back up to 8 chars in case </think> splits across chunks
          const safeLen = Math.max(0, activeStream.rawStreamBuf.length - 8);
          if (safeLen > 0) {
            activeStream.thinkText += activeStream.rawStreamBuf.slice(0, safeLen);
            activeStream.rawStreamBuf = activeStream.rawStreamBuf.slice(safeLen);
          }
          break;
        }
      } else {
        const openIdx = activeStream.rawStreamBuf.indexOf('<think>');
        if (openIdx !== -1) {
          activeStream.answerText += activeStream.rawStreamBuf.slice(0, openIdx);
          activeStream.rawStreamBuf = activeStream.rawStreamBuf.slice(openIdx + 7);
          activeStream.inThinkTag = true;
        } else {
          const safeLen = Math.max(0, activeStream.rawStreamBuf.length - 7);
          if (safeLen > 0) {
            activeStream.answerText += activeStream.rawStreamBuf.slice(0, safeLen);
            activeStream.rawStreamBuf = activeStream.rawStreamBuf.slice(safeLen);
          }
          break;
        }
      }
    }
  }

  // ---------------------------------------------------------------------------
  // AUTHENTICATION & 1-CLICK GUEST TRIAL (B1, B2, F7)
  // ---------------------------------------------------------------------------
  async function loadAuthProviders() {
    try {
      const resp = await fetch('/api/auth/providers', { credentials: 'same-origin' });
      if (resp.ok) {
        state.providers = await resp.json();
      }
    } catch (_) {}

    const gBtn = $('google-login-btn');
    const ghBtn = $('github-login-btn');
    const guestBlock = $('auth-guest-block');
    if (gBtn) gBtn.hidden = !state.providers.google;
    if (ghBtn) ghBtn.hidden = !state.providers.github;
    if (guestBlock) guestBlock.hidden = state.providers.guest_trial === false;
  }

  function openAuthModal(dismissible = false) {
    const modal = $('auth-modal');
    const closeBtn = $('auth-close-btn');
    if (closeBtn) closeBtn.hidden = !dismissible;
    if (modal) modal.hidden = false;
    $('auth-error-msg').hidden = true;
    loadAuthProviders();
  }

  function closeAuthModal() {
    const modal = $('auth-modal');
    if (modal) modal.hidden = true;
  }

  function setAuthError(msg) {
    const el = $('auth-error-msg');
    if (!el) return;
    el.textContent = msg;
    el.hidden = !msg;
  }

  function handleUnauthorized() {
    state.token = '';
    state.user = null;
    try { localStorage.removeItem('libra_token'); } catch (_) {}
    updateUIForRole();
    openAuthModal(false);
  }

  async function startGuestTrial() {
    const btn = $('guest-trial-btn');
    setAuthError('');
    if (btn) {
      btn.disabled = true;
      btn.textContent = 'Starting sandbox session...';
    }
    try {
      const resp = await fetch('/api/auth/guest-trial', {
        method: 'POST',
        credentials: 'same-origin',
      });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        setAuthError(err.detail || 'Guest trial is unavailable right now.');
        return;
      }
      const data = await resp.json();
      state.token = '';
      state.user = {
        authenticated: true,
        role: 'guest',
        is_host: false,
        email: data.email || '',
        name: data.name || 'Guest',
        display_name: data.display_name || 'Guest',
      };
      state.currentSessionId = data.session_id || null;
      closeAuthModal();
      updateUIForRole();
      await fetchSessions();
      clearMessagesView();
      showToast('Guest session ready — say hello to Libra.', 'ok');
      $('chat-input')?.focus();
    } catch (_) {
      setAuthError('Could not connect to Libra server.');
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = 'Continue as Guest';
      }
    }
  }

  async function initSession() {
    // S9-S10: Purge any legacy localStorage token and rely on HttpOnly `libra_auth` cookie
    try { localStorage.removeItem('libra_token'); } catch (_) {}
    state.token = '';

    // Capture ?token= invite link cleanly and exchange it for an HttpOnly cookie
    const params = new URLSearchParams(window.location.search);
    const urlToken = params.get('token');
    if (urlToken) {
      window.history.replaceState({}, document.title, window.location.pathname);
      try {
        await fetch('/api/auth/exchange-token', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          credentials: 'same-origin',
          body: JSON.stringify({ token: urlToken.trim() }),
        });
      } catch (_) {}
    }

    try {
      const resp = await apiFetch('/api/auth/me');
      if (resp.ok) {
        const me = await resp.json();
        state.user = {
          authenticated: true,
          role: me.role || 'guest',
          is_host: Boolean(me.is_host || me.role === 'host'),
          email: me.email || '',
          name: me.name || me.display_name || me.label || 'User',
          display_name: me.display_name || me.name || 'User',
          allow_guest_trial: me.allow_guest_trial,
        };
        closeAuthModal();
        updateUIForRole();
        const sessions = await fetchSessions();
        if (sessions.length) {
          const preferred = state.user.is_host ? sessions[0] : sessions.find((s) => s.session_id !== 'default') || sessions[0];
          if (preferred && preferred.session_id) {
            await switchSession(preferred.session_id);
          }
        }
        if (state.user.is_host) {
          fetchTokenSummary();
          loadGamingBadge();
        }
        refreshFeedbackBadge();
        loadStarterSuggestions();
        return;
      }
    } catch (_) {
      setBanner('Unable to reach the Libra backend. Check that Project Libra is running.', 'error');
    }

    // Unauthenticated: show welcoming Friend-First Auth modal (zero 401 loop)
    state.token = '';
    localStorage.removeItem('libra_token');
    state.user = null;
    updateUIForRole();
    openAuthModal(false);
  }

  function updateUIForRole() {
    const isAuthed = Boolean(state.user);
    const isHost = Boolean(state.user && state.user.is_host);

    const hostNav = $('host-workspace-nav');
    const hudBtn = $('token-hud-btn');
    const tabAccess = $('tab-btn-access');
    const tabIntegrations = $('tab-btn-integrations');
    if (hostNav) hostNav.hidden = !isHost;
    if (hudBtn) hudBtn.hidden = !isHost;
    if (tabAccess) tabAccess.hidden = !isHost;
    if (tabIntegrations) tabIntegrations.hidden = !isHost;

    const nameEl = $('account-name');
    const roleEl = $('account-role');
    const avatarEl = $('account-avatar');
    const subEl = $('brand-role-sub');
    const authBtn = $('auth-action-btn');

    if (isAuthed) {
      const disp = state.user.display_name || state.user.name || 'Guest';
      if (nameEl) nameEl.textContent = disp;
      if (roleEl) {
        roleEl.textContent = isHost
          ? 'Host workspace'
          : (state.user.role === 'guest' ? 'Guest trial (sandboxed)' : state.user.email || 'Signed in');
      }
      if (avatarEl) avatarEl.textContent = disp.charAt(0).toUpperCase() || 'L';
      if (subEl) subEl.textContent = isHost ? 'Host Companion' : 'Web Companion';
      if (authBtn) authBtn.textContent = 'Sign out';
    } else {
      if (nameEl) nameEl.textContent = 'Guest';
      if (roleEl) roleEl.textContent = 'Not signed in';
      if (avatarEl) avatarEl.textContent = 'L';
      if (subEl) subEl.textContent = 'Web Companion';
      if (authBtn) authBtn.textContent = 'Sign in';
    }

    const heading = $('welcome-heading');
    const subtitle = $('welcome-subtitle');
    if (heading && subtitle) {
      if (isHost) {
        heading.textContent = `Good to see you, ${state.user.display_name || 'Commander'}.`;
        subtitle.textContent = 'Your local AI companion is ready. Access your Daily Briefing, Memory Vault, or start a conversation below.';
      } else {
        heading.textContent = 'What shall we explore?';
        subtitle.textContent = 'Try Libra on local hardware — ask anything, share a file, and leave feedback if you spot something clever or broken.';
      }
    }
  }

  async function signOut() {
    audioPlayer.stop();
    try {
      await apiFetch('/api/auth/logout', { method: 'POST' });
    } catch (_) {}
    state.token = '';
    state.user = null;
    state.sessions = [];
    state.currentSessionId = null;
    localStorage.removeItem('libra_token');
    renderSessionList();
    clearMessagesView();
    updateUIForRole();
    openAuthModal(false);
    showToast('Signed out', 'ok');
  }

  // ---------------------------------------------------------------------------
  // TELEMETRY (Contract #6 preserved: fetchTokenSummary — Host Only)
  // ---------------------------------------------------------------------------
  function updateHudSpeed(speed) {
    const lbl = $('token-hud-label');
    if (!lbl) return;
    const num = Number(speed || 0);
    lbl.textContent = num > 0 ? `${num.toFixed(1)} tok/s` : 'Ready';
  }

  async function fetchTokenSummary() {
    if (!state.user || !state.user.is_host) return null;
    try {
      const qs = state.currentSessionId ? `?session_id=${encodeURIComponent(state.currentSessionId)}` : '';
      const resp = await apiFetch(`/api/tokens/summary${qs}`);
      if (!resp.ok) return null;
      const json = await resp.json();
      const data = json.data || {};
      const speed = data.last_turn ? data.last_turn.tokens_per_sec : 0;
      updateHudSpeed(speed);
      return data;
    } catch (_) {
      return null;
    }
  }

  async function openTelemetryModal() {
    if (!state.user || !state.user.is_host) return;
    openModal('token-modal');
    const body = $('token-modal-body');
    body.innerHTML = '<p class="setting-desc">Loading live hardware and token metrics...</p>';

    const [tokData, vitalsResp] = await Promise.all([
      fetchTokenSummary(),
      apiFetch('/api/vitals').catch(() => null),
    ]);
    const vitals = vitalsResp && vitalsResp.ok ? await vitalsResp.json() : null;

    const lastTurn = (tokData && tokData.last_turn) || {};
    const today = (tokData && tokData.today) || {};
    const saved = (tokData && tokData.saved_tokens) || {};
    const gpu = (vitals && vitals.gpu) || {};

    const vramText =
      gpu.vram_used_mb != null && gpu.vram_total_mb != null
        ? `${(gpu.vram_used_mb / 1024).toFixed(1)} / ${(gpu.vram_total_mb / 1024).toFixed(1)} GB`
        : 'Unavailable';

    body.innerHTML =
      `<div class="metric-grid">` +
        `<div class="metric-cell"><div class="metric-label">Last Turn Speed</div><div class="metric-value">${Number(lastTurn.tokens_per_sec || 0).toFixed(1)} tok/s</div><div class="metric-sub">${lastTurn.output_tokens || 0} output tokens</div></div>` +
        `<div class="metric-cell"><div class="metric-label">Today Total</div><div class="metric-value">${Number(today.total_tokens || 0).toLocaleString()}</div><div class="metric-sub">${Number(saved.total_saved || 0).toLocaleString()} tokens saved</div></div>` +
        `<div class="metric-cell"><div class="metric-label">CPU &amp; RAM</div><div class="metric-value">${vitals && vitals.cpu_percent != null ? `${Math.round(vitals.cpu_percent)}%` : 'N/A'}</div><div class="metric-sub">RAM ${vitals && vitals.ram_percent != null ? `${Math.round(vitals.ram_percent)}%` : 'N/A'}</div></div>` +
        `<div class="metric-cell"><div class="metric-label">GPU / VRAM</div><div class="metric-value">${escapeHtml(vramText)}</div><div class="metric-sub">${escapeHtml(gpu.name || 'Unavailable')}</div></div>` +
      `</div>` +
      `<p class="setting-desc">Runtime version: ${escapeHtml((vitals && vitals.full_version) || 'Project Libra')}</p>`;
  }

  // ---------------------------------------------------------------------------
  // SINGLE UNIFIED DAILY BRIEFING MODAL (B3, F2 — Host Only)
  // ---------------------------------------------------------------------------
  async function loadDailyBriefing(force = false) {
    if (!state.user || !state.user.is_host) return;
    openModal('briefing-modal');
    const body = $('briefing-modal-body');
    const meta = $('briefing-meta-line');
    meta.textContent = force ? 'Refreshing live telemetry...' : 'Loading today\'s briefing...';
    body.innerHTML = '<p class="setting-desc">Gathering weather, reminders, hardware, and workspace status...</p>';

    try {
      const resp = await apiFetch(`/api/briefing?force=${force ? 'true' : 'false'}`);
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || `Server responded with HTTP ${resp.status}`);
      }
      const card = await resp.json();
      state.lastBriefing = card;

      const dateStr = card.date || new Date().toISOString().slice(0, 10);
      const cityStr = card.city || 'Local';
      const cacheLabel = card.cached ? 'Cached today' : 'Freshly synthesized';
      meta.textContent = `${dateStr} · ${cityStr} · ${cacheLabel}`;

      const bullets = Array.isArray(card.bullets) ? card.bullets : [];
      const t = card.telemetry || {};
      const w = t.weather || {};
      const h = t.hardware || {};
      const g = t.git || {};
      const r = t.reminders || {};

      const weatherVal = w.available && w.temp_c != null ? `${w.temp_c}°C` : 'Unavailable';
      const weatherSub = w.available ? `${w.condition || ''}${w.rain_chance != null ? ` · ${w.rain_chance}% rain` : ''}` : 'Offline fallback';
      const hwVal = h.available && h.cpu_percent != null ? `CPU ${Math.round(h.cpu_percent)}%` : 'Unavailable';
      const hwSub = h.available
        ? [
            h.ram_percent != null ? `RAM ${Math.round(h.ram_percent)}%` : null,
            h.gpu_temp_c != null ? `GPU ${Math.round(h.gpu_temp_c)}°C` : null,
            h.nvme_free_gb != null ? `${Number(h.nvme_free_gb).toFixed(0)} GB free` : null,
          ].filter(Boolean).join(' · ') || 'Healthy'
        : 'Sensors unavailable';
      const gitVal = g.available ? (g.branch || 'Repository') : 'Unavailable';
      const gitSub = g.available ? (g.summary || 'Working tree clean') : 'No git workspace';
      const remVal = r.available ? `${r.count ?? 0} active` : 'Unavailable';
      const remSub = r.available ? `${r.overdue_count || 0} overdue · ${r.due_today_count || 0} today` : 'Schedule offline';

      body.innerHTML =
        `<ul class="briefing-bullets">${bullets.map((b) => `<li>${escapeHtml(String(b).replace(/^[•*-]\s*/, ''))}</li>`).join('')}</ul>` +
        `<div class="metric-grid">` +
          `<div class="metric-cell"><div class="metric-label">Weather (${escapeHtml(cityStr)})</div><div class="metric-value">${escapeHtml(weatherVal)}</div><div class="metric-sub">${escapeHtml(weatherSub)}</div></div>` +
          `<div class="metric-cell"><div class="metric-label">Host Hardware</div><div class="metric-value">${escapeHtml(hwVal)}</div><div class="metric-sub">${escapeHtml(hwSub)}</div></div>` +
          `<div class="metric-cell"><div class="metric-label">Git Workspace</div><div class="metric-value">${escapeHtml(gitVal)}</div><div class="metric-sub">${escapeHtml(gitSub)}</div></div>` +
          `<div class="metric-cell"><div class="metric-label">Reminders</div><div class="metric-value">${escapeHtml(remVal)}</div><div class="metric-sub">${escapeHtml(remSub)}</div></div>` +
        `</div>`;
    } catch (err) {
      meta.textContent = 'Briefing could not be loaded';
      body.innerHTML =
        `<p class="setting-desc" style="color:var(--danger);margin-bottom:14px;">${escapeHtml(err.message || 'Unable to fetch daily briefing.')}</p>` +
        `<button type="button" class="btn-secondary" id="briefing-retry-btn">Try again</button>`;
      $('briefing-retry-btn')?.addEventListener('click', () => loadDailyBriefing(true));
    }
  }

  // ---------------------------------------------------------------------------
  // MEMORY VAULT MODAL (B13: dynamic categories — Host Only)
  // ---------------------------------------------------------------------------
  async function loadVault() {
    if (!state.user || !state.user.is_host) return;
    const q = ($('vault-search-input')?.value || '').trim();
    const cat = $('vault-category-select')?.value || '';
    const params = new URLSearchParams();
    if (q) params.set('q', q);
    if (cat) params.set('category', cat);

    const listEl = $('vault-list');
    listEl.innerHTML = '<p class="setting-desc">Loading vault facts...</p>';

    try {
      const resp = await apiFetch(`/api/vault${params.toString() ? '?' + params.toString() : ''}`);
      if (!resp.ok) throw new Error('Vault request failed');
      const data = await resp.json();
      const facts = Array.isArray(data.facts) ? data.facts : [];

      // Populate dynamic categories when unfiltered (B13)
      if (!cat) {
        const select = $('vault-category-select');
        if (select) {
          const cats = Array.from(new Set(facts.map((f) => f.category).filter(Boolean))).sort();
          select.innerHTML = '<option value="">All categories</option>' +
            cats.map((c) => `<option value="${escapeHtml(c)}">${escapeHtml(c)}</option>`).join('');
        }
      }

      listEl.innerHTML = '';
      if (!facts.length) {
        listEl.innerHTML = '<p class="setting-desc">No memories stored yet.</p>';
        return;
      }

      for (const f of facts) {
        const row = document.createElement('div');
        row.className = 'list-row';

        const main = document.createElement('div');
        main.className = 'list-row-main';
        const t = document.createElement('div');
        t.className = 'list-row-title';
        t.textContent = f.value || '';
        const m = document.createElement('div');
        m.className = 'list-row-meta';
        m.textContent = `${f.category || 'general'}${f.pinned ? ' · Pinned' : ''}`;
        main.appendChild(t);
        main.appendChild(m);

        const acts = document.createElement('div');
        acts.style.display = 'flex';
        acts.style.gap = '6px';

        const pinBtn = document.createElement('button');
        pinBtn.type = 'button';
        pinBtn.className = 'btn-secondary';
        pinBtn.textContent = f.pinned ? 'Unpin' : 'Pin';
        pinBtn.addEventListener('click', async () => {
          const r = await apiFetch(`/api/vault/${f.id}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ pinned: !f.pinned }),
          });
          if (r.ok) loadVault();
        });

        const delBtn = document.createElement('button');
        delBtn.type = 'button';
        delBtn.className = 'btn-danger';
        delBtn.textContent = 'Delete';
        delBtn.addEventListener('click', async () => {
          const r = await apiFetch(`/api/vault/${f.id}`, { method: 'DELETE' });
          if (r.ok) loadVault();
        });

        acts.appendChild(pinBtn);
        acts.appendChild(delBtn);
        row.appendChild(main);
        row.appendChild(acts);
        listEl.appendChild(row);
      }
    } catch (_) {
      listEl.innerHTML = '<p class="setting-desc" style="color:var(--danger);">Could not load Memory Vault.</p>';
    }
  }

  // ---------------------------------------------------------------------------
  // GAMING SHIELD MODAL (Host Only)
  // ---------------------------------------------------------------------------
  async function loadGamingBadge() {
    if (!state.user || !state.user.is_host) return;
    try {
      const resp = await apiFetch('/api/gaming/status');
      if (!resp.ok) return;
      const g = await resp.json();
      const isActive = Boolean(g.gaming_shield_active ?? g.gaming_lite_mode ?? g.active);
      const el = $('nav-gaming-state');
      if (el) el.textContent = isActive ? 'Active' : (g.override_mode || 'Auto');
    } catch (_) {}
  }

  async function openGamingModal() {
    if (!state.user || !state.user.is_host) return;
    openModal('gaming-modal');
    const body = $('gaming-modal-body');
    body.innerHTML = '<p class="setting-desc">Checking Gaming Shield status...</p>';

    try {
      const resp = await apiFetch('/api/gaming/status');
      if (!resp.ok) throw new Error('Gaming status unavailable');
      const g = await resp.json();
      const isActive = Boolean(g.gaming_shield_active ?? g.gaming_lite_mode ?? g.active);
      const activeGame = g.active_game || (Array.isArray(g.active_games) && g.active_games.length ? g.active_games.join(', ') : '') || g.detected_game || 'No game running';
      const mode = g.override_mode || 'auto';

      body.innerHTML =
        `<div class="metric-grid">` +
          `<div class="metric-cell"><div class="metric-label">Shield State</div><div class="metric-value">${isActive ? 'Gaming Lite' : 'Normal'}</div><div class="metric-sub">${escapeHtml(activeGame)}</div></div>` +
          `<div class="metric-cell"><div class="metric-label">Override Mode</div><div class="metric-value">${escapeHtml(mode.toUpperCase())}</div><div class="metric-sub">Automatic VRAM governor</div></div>` +
        `</div>` +
        `<div class="setting-section">` +
          `<div class="setting-row">` +
            `<div><div class="setting-label">Governor Mode</div><div class="setting-desc">Force Gaming Lite on/off or let Libra detect games automatically</div></div>` +
            `<div class="segmented">` +
              `<button type="button" class="seg-btn ${mode === 'auto' ? 'active' : ''}" data-gmode="auto">Auto</button>` +
              `<button type="button" class="seg-btn ${mode === 'on' ? 'active' : ''}" data-gmode="on">On</button>` +
              `<button type="button" class="seg-btn ${mode === 'off' ? 'active' : ''}" data-gmode="off">Off</button>` +
            `</div>` +
          `</div>` +
        `</div>` +
        `<div class="setting-section">` +
          `<button id="gaming-heal-audio-btn" class="btn-secondary" type="button">Restore host audio levels</button>` +
        `</div>`;

      body.querySelectorAll('[data-gmode]').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const targetMode = btn.getAttribute('data-gmode');
          const r = await apiFetch('/api/gaming/mode', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ mode: targetMode }),
          });
          if (r.ok) {
            showToast(`Gaming Shield set to ${targetMode}`, 'ok');
            loadGamingBadge();
            openGamingModal();
          }
        });
      });

      $('gaming-heal-audio-btn')?.addEventListener('click', async () => {
        const r = await apiFetch('/api/gaming/heal-audio', { method: 'POST' });
        if (r.ok) showToast('Audio ducking restored.', 'ok');
      });
    } catch (err) {
      body.innerHTML = `<p class="setting-desc" style="color:var(--danger);">${escapeHtml(err.message)}</p>`;
    }
  }

  // ---------------------------------------------------------------------------
  // FEEDBACK & LAZY HTML2CANVAS SCREENSHOT (B12)
  // ---------------------------------------------------------------------------
  function loadHtml2CanvasLazy() {
    if (window.html2canvas) return Promise.resolve(window.html2canvas);
    return new Promise((resolve, reject) => {
      const s = document.createElement('script');
      s.src = '/static/html2canvas.min.js';
      s.onload = () => resolve(window.html2canvas);
      s.onerror = () => reject(new Error('Could not load screenshot library'));
      document.head.appendChild(s);
    });
  }

  async function refreshFeedbackBadge() {
    if (!state.user) return;
    try {
      const resp = await apiFetch('/api/bugs');
      if (!resp.ok) return;
      const data = await resp.json();
      const count = (data.stats && data.stats.active_count) || 0;
      const badge = $('bug-badge');
      if (badge) {
        badge.textContent = String(count);
        badge.hidden = count === 0;
      }
    } catch (_) {}
  }

  async function openFeedbackModal() {
    if (!state.user) {
      openAuthModal();
      return;
    }
    openModal('feedback-modal');
    const heading = $('bug-list-heading');
    if (heading) {
      heading.textContent = state.user.is_host ? 'All submitted reports' : 'Your submitted reports';
    }
    const listEl = $('bug-list');
    listEl.innerHTML = '<p class="setting-desc">Loading reports...</p>';

    try {
      const resp = await apiFetch('/api/bugs');
      if (!resp.ok) throw new Error('Could not load reports');
      const data = await resp.json();
      const reports = Array.isArray(data.reports) ? data.reports : [];
      listEl.innerHTML = '';
      if (!reports.length) {
        listEl.innerHTML = '<p class="setting-desc">No open reports yet. Share any thoughts above.</p>';
        return;
      }

      for (const rep of reports) {
        const row = document.createElement('div');
        row.className = 'list-row';
        const main = document.createElement('div');
        main.className = 'list-row-main';
        const title = document.createElement('div');
        title.className = 'list-row-title';
        title.textContent = `[${rep.category || 'General'}] ${rep.description || ''}`;
        const meta = document.createElement('div');
        meta.className = 'list-row-meta';
        meta.textContent = `${rep.reporter || 'Guest'} · ${rep.created_at || ''}`;
        main.appendChild(title);
        main.appendChild(meta);
        row.appendChild(main);

        if (state.user.is_host) {
          const resolveBtn = document.createElement('button');
          resolveBtn.type = 'button';
          resolveBtn.className = 'btn-secondary';
          resolveBtn.textContent = 'Resolve';
          resolveBtn.addEventListener('click', async () => {
            const r = await apiFetch(`/api/bugs/${encodeURIComponent(rep.id)}`, { method: 'DELETE' });
            if (r.ok) {
              showToast('Report archived', 'ok');
              openFeedbackModal();
              refreshFeedbackBadge();
            }
          });
          row.appendChild(resolveBtn);
        }
        listEl.appendChild(row);
      }
    } catch (_) {
      listEl.innerHTML = '<p class="setting-desc">Unable to load reports right now.</p>';
    }
  }

  // ---------------------------------------------------------------------------
  // SETTINGS MODAL (Profile, Host Invites, One-Time Google OAuth & GitHub)
  // ---------------------------------------------------------------------------
  async function openSettingsModal(initialTab = 'general') {
    openModal('settings-modal');
    switchSettingsTab(initialTab);
    $('set-tts-check').checked = state.ttsEnabled;

    if (state.user) {
      loadProfileFields();
      if (state.user.is_host) {
        $('set-guest-trial-check').checked = state.user.allow_guest_trial !== false;
        loadInvitesAndUsers();
        loadIntegrationsConfig();
      }
    }
  }

  function switchSettingsTab(tabName) {
    document.querySelectorAll('#settings-modal .modal-tab').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.tab === tabName);
    });
    document.querySelectorAll('#settings-modal .settings-panel').forEach((panel) => {
      panel.hidden = panel.id !== `settings-tab-${tabName}`;
    });
    const body = document.querySelector('#settings-modal .modal-body');
    if (body) body.scrollTop = 0;
  }

  async function loadProfileFields() {
    try {
      const resp = await apiFetch('/api/user/profile');
      if (!resp.ok) return;
      const data = await resp.json();
      const p = data.profile || {};
      $('prof-name').value = p.display_name || '';
      $('prof-location').value = p.location || '';
      $('prof-about').value = p.about_user || '';
      if ($('prof-interests')) $('prof-interests').value = p.interests || '';
      $('prof-instructions').value = p.custom_instructions || '';
    } catch (_) {}
  }

  async function loadInvitesAndUsers() {
    const invList = $('invite-list');
    const usrList = $('users-list');
    try {
      const [rInv, rUsr] = await Promise.all([apiFetch('/api/tokens/guests'), apiFetch('/api/users')]);
      if (rInv.ok && invList) {
        const d = await rInv.json();
        const toks = d.tokens || [];
        invList.innerHTML = '';
        if (!toks.length) {
          invList.innerHTML = '<p class="setting-desc">No active named invites.</p>';
        } else {
          for (const t of toks) {
            const row = document.createElement('div');
            row.className = 'list-row';
            const main = document.createElement('div');
            main.className = 'list-row-main';
            const title = document.createElement('div');
            title.className = 'list-row-title';
            title.textContent = t.label || 'Guest';
            const meta = document.createElement('div');
            meta.className = 'list-row-meta';
            meta.textContent = `Expires ${t.expires_at || 'soon'}`;
            main.appendChild(title);
            main.appendChild(meta);

            const rev = document.createElement('button');
            rev.type = 'button';
            rev.className = 'btn-danger';
            rev.textContent = 'Revoke';
            rev.addEventListener('click', async () => {
              const del = await apiFetch(`/api/tokens/guests/${encodeURIComponent(t.token)}`, { method: 'DELETE' });
              if (del.ok) loadInvitesAndUsers();
            });
            row.appendChild(main);
            row.appendChild(rev);
            invList.appendChild(row);
          }
        }
      }
      if (rUsr.ok && usrList) {
        const d = await rUsr.json();
        const users = d.users || [];
        usrList.innerHTML = '';
        for (const u of users) {
          const row = document.createElement('div');
          row.className = 'list-row';
          const main = document.createElement('div');
          main.className = 'list-row-main';
          const title = document.createElement('div');
          title.className = 'list-row-title';
          title.textContent = `${u.display_name || u.email} (${u.role})`;
          const meta = document.createElement('div');
          meta.className = 'list-row-meta';
          meta.textContent = u.email || '';
          main.appendChild(title);
          main.appendChild(meta);
          row.appendChild(main);
          usrList.appendChild(row);
        }
      }
    } catch (_) {}
  }

  async function loadIntegrationsConfig() {
    try {
      const [gResp, ghResp] = await Promise.all([apiFetch('/api/auth/google-config'), apiFetch('/api/github/config')]);
      if (gResp.ok) {
        const g = await gResp.json();
        $('google-redirect-uri').value = g.redirect_uri || '';
        $('google-cid-input').value = g.client_id || '';
        $('google-cfg-status').textContent = g.configured
          ? `Configured (${g.source || 'saved'}). You will not be prompted again.`
          : 'Not configured yet. Save once here to enable Google Sign-In permanently.';
      }
      if (ghResp.ok) {
        const gh = await ghResp.json();
        $('github-repo-input').value = gh.repo || '';
        $('github-cfg-status').textContent = gh.has_token
          ? `Connected to ${gh.repo}. Bug reports sync automatically.`
          : 'Not connected yet. Add a Personal Access Token to sync feedback to GitHub Issues.';
      }
    } catch (_) {}
  }

  // ---------------------------------------------------------------------------
  // ATTACHMENTS, VOICE RECORDING, MARKDOWN BLOB EXPORT (B11)
  // ---------------------------------------------------------------------------
  function clearAttachment() {
    state.attachment = null;
    const prev = $('attach-preview');
    if (prev) prev.hidden = true;
    const fi = $('file-input');
    if (fi) fi.value = '';
    updateSendButtonDisabled();
  }

  async function handleFileSelect(file) {
    if (!file) return;
    const fd = new FormData();
    fd.append('file', file);
    if (state.currentSessionId) fd.append('session_id', state.currentSessionId);

    try {
      showToast(`Uploading ${file.name}...`);
      const resp = await apiFetch('/api/upload', { method: 'POST', body: fd });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        showToast(err.detail || 'Upload failed.', 'error');
        return;
      }
      const data = await resp.json();
      state.attachment = {
        file_path: data.file_path,
        filename: data.filename,
        file_type: data.file_type,
        preview_url: data.preview_url,
      };
      $('attach-preview-name').textContent = `${data.filename} (${Math.max(1, Math.round((data.file_size || 0) / 1024))} KB)`;
      $('attach-preview').hidden = false;
      updateSendButtonDisabled();
    } catch (_) {
      showToast('File upload failed.', 'error');
    }
  }

  async function toggleVoiceRecording() {
    if (!state.user) {
      openAuthModal();
      return;
    }
    const btn = $('voice-btn');
    if (state.isRecording && state.mediaRecorder) {
      state.mediaRecorder.stop();
      return;
    }
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      showToast('Microphone recording is unavailable in this browser.', 'error');
      return;
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      state.audioChunks = [];
      const mr = new MediaRecorder(stream);
      state.mediaRecorder = mr;
      state.isRecording = true;
      btn?.classList.add('recording');

      mr.ondataavailable = (ev) => {
        if (ev.data && ev.data.size > 0) state.audioChunks.push(ev.data);
      };
      mr.onstop = async () => {
        state.isRecording = false;
        btn?.classList.remove('recording');
        stream.getTracks().forEach((t) => t.stop());
        const blob = new Blob(state.audioChunks, { type: mr.mimeType || 'audio/webm' });
        if (!blob.size) return;

        const fd = new FormData();
        fd.append('audio', blob, 'recording.webm');
        if (state.currentSessionId) fd.append('session_id', state.currentSessionId);

        const shell = createAssistantMessageShell();
        try {
          const resp = await apiFetch('/api/voice', { method: 'POST', body: fd });
          if (!resp.ok) throw new Error('Voice processing failed');
          const data = await resp.json();
          if (data.transcribed_text) {
            shell.row.remove();
            appendUserMessage(data.transcribed_text);
            const replyShell = createAssistantMessageShell();
            replyShell.proseEl.innerHTML = renderMarkdown(data.reply_text || '');
            attachAssistantActions(replyShell, data.reply_text || '');
            if (data.audio_base64) audioPlayer.enqueueBase64Wav(data.audio_base64);
            if (data.session_id) state.currentSessionId = data.session_id;
            await fetchSessions();
          } else {
            shell.proseEl.textContent = data.reply_text || 'No speech detected.';
          }
        } catch (err) {
          shell.proseEl.textContent = `Voice error: ${err.message || 'Could not process audio'}`;
        }
      };
      mr.start();
    } catch (_) {
      showToast('Microphone permission denied.', 'error');
    }
  }

  async function exportCurrentSession() {
    if (!state.currentSessionId) {
      showToast('No active conversation to export yet.');
      return;
    }
    try {
      const resp = await apiFetch(`/api/sessions/${encodeURIComponent(state.currentSessionId)}/export`);
      if (!resp.ok) throw new Error('Export failed');
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `libra_${state.currentSessionId}.md`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      showToast('Conversation exported as Markdown.', 'ok');
    } catch (_) {
      showToast('Could not export conversation.', 'error');
    }
  }

  // ---------------------------------------------------------------------------
  // MODAL & SIDEBAR UTILITIES
  // ---------------------------------------------------------------------------
  function openModal(id) {
    const el = $(id);
    if (el) el.hidden = false;
  }

  function closeModal(id) {
    const el = $(id);
    if (el) el.hidden = true;
  }

  function closeMobileDrawer() {
    $('app-shell')?.classList.remove('mobile-drawer-open');
    $('sidebar-backdrop')?.classList.remove('visible');
  }

  function toggleSidebar() {
    const shell = $('app-shell');
    if (!shell) return;
    if (window.innerWidth <= 860) {
      const open = shell.classList.toggle('mobile-drawer-open');
      $('sidebar-backdrop')?.classList.toggle('visible', open);
    } else {
      shell.classList.toggle('sidebar-collapsed');
    }
  }

  function autoResizeTextarea(el) {
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(180, Math.max(28, el.scrollHeight))}px`;
  }

  // ---------------------------------------------------------------------------
  // EVENT BINDING & BOOT
  // ---------------------------------------------------------------------------
  function bindEvents() {
    $('sidebar-toggle-btn')?.addEventListener('click', toggleSidebar);
    $('drawer-close-btn')?.addEventListener('click', toggleSidebar);
    $('sidebar-backdrop')?.addEventListener('click', closeMobileDrawer);
    $('new-chat-btn')?.addEventListener('click', () => {
      createNewChat();
      closeMobileDrawer();
    });

    $('theme-toggle-btn')?.addEventListener('click', () => applyTheme(state.theme === 'dark' ? 'light' : 'dark'));
    $('set-theme-dark')?.addEventListener('click', () => applyTheme('dark'));
    $('set-theme-light')?.addEventListener('click', () => applyTheme('light'));

    $('tts-toggle-btn')?.addEventListener('click', () => {
      state.ttsEnabled = !state.ttsEnabled;
      localStorage.setItem('libra_tts', String(state.ttsEnabled));
      const btn = $('tts-toggle-btn');
      btn.classList.toggle('active', state.ttsEnabled);
      btn.setAttribute('aria-pressed', String(state.ttsEnabled));
      if (!state.ttsEnabled) audioPlayer.stop();
      showToast(state.ttsEnabled ? 'Spoken replies enabled' : 'Spoken replies muted');
    });

    $('set-tts-check')?.addEventListener('change', (e) => {
      state.ttsEnabled = Boolean(e.target.checked);
      localStorage.setItem('libra_tts', String(state.ttsEnabled));
      $('tts-toggle-btn')?.classList.toggle('active', state.ttsEnabled);
    });

    $('status-banner-close')?.addEventListener('click', () => setBanner(''));

    // Composer events
    const chatInput = $('chat-input');
    chatInput?.addEventListener('input', () => {
      autoResizeTextarea(chatInput);
      updateSendButtonDisabled();
    });
    chatInput?.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        sendMessage();
      }
    });
    $('send-btn')?.addEventListener('click', () => sendMessage());

    $('attach-btn')?.addEventListener('click', () => $('file-input')?.click());
    $('file-input')?.addEventListener('change', (e) => {
      const f = e.target.files && e.target.files[0];
      if (f) handleFileSelect(f);
    });
    $('attach-remove-btn')?.addEventListener('click', clearAttachment);
    $('voice-btn')?.addEventListener('click', toggleVoiceRecording);
    $('export-chat-btn')?.addEventListener('click', exportCurrentSession);

    // Delegated click listener for dynamic grounded starter suggestion cards
    $('starter-grid')?.addEventListener('click', (e) => {
      const card = e.target.closest('.starter-card');
      if (!card) return;
      const p = card.getAttribute('data-prompt');
      if (p) sendMessage(p);
    });

    // Delegated copy-code buttons inside Markdown blocks
    $('messages-list')?.addEventListener('click', (e) => {
      const btn = e.target.closest('.code-copy-btn');
      if (!btn) return;
      const code = btn.getAttribute('data-copy-code') || '';
      navigator.clipboard?.writeText(code).then(() => {
        btn.textContent = 'Copied';
        setTimeout(() => { btn.textContent = 'Copy'; }, 1600);
      }).catch(() => {});
    });

    // Host workspace modal triggers
    $('nav-briefing-btn')?.addEventListener('click', () => { closeMobileDrawer(); loadDailyBriefing(false); });
    $('briefing-refresh-btn')?.addEventListener('click', () => loadDailyBriefing(true));
    $('briefing-listen-btn')?.addEventListener('click', () => {
      if (state.lastBriefing && state.lastBriefing.spoken_text) {
        speakTextViaServer(state.lastBriefing.spoken_text);
      }
    });

    $('token-hud-btn')?.addEventListener('click', openTelemetryModal);
    $('nav-vault-btn')?.addEventListener('click', () => { closeMobileDrawer(); openModal('vault-modal'); loadVault(); });
    $('vault-search-input')?.addEventListener('input', () => loadVault());
    $('vault-category-select')?.addEventListener('change', () => loadVault());
    $('vault-add-btn')?.addEventListener('click', async () => {
      const val = ($('vault-new-value')?.value || '').trim();
      const cat = ($('vault-new-cat')?.value || 'general').trim() || 'general';
      if (!val) return;
      const r = await apiFetch('/api/vault', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ entity: 'user', relation: 'note', value: val, category: cat, pinned: false }),
      });
      if (r.ok) {
        $('vault-new-value').value = '';
        loadVault();
        showToast('Saved to Memory Vault', 'ok');
      }
    });

    $('nav-gaming-btn')?.addEventListener('click', () => { closeMobileDrawer(); openGamingModal(); });
    $('nav-airdrop-btn')?.addEventListener('click', () => { closeMobileDrawer(); openModal('airdrop-modal'); });
    $('airdrop-send-btn')?.addEventListener('click', async () => {
      const fi = $('airdrop-file-input');
      const file = fi && fi.files && fi.files[0];
      const msgEl = $('airdrop-status-msg');
      if (!file) {
        msgEl.textContent = 'Select a file first.';
        return;
      }
      const fd = new FormData();
      fd.append('file', file);
      fd.append('open_on_pc', $('airdrop-open-check')?.checked ? 'true' : 'false');
      msgEl.textContent = 'Transferring to Host PC...';
      try {
        const r = await apiFetch('/api/bridge/drop', { method: 'POST', body: fd });
        const d = await r.json().catch(() => ({}));
        msgEl.textContent = r.ok ? (d.message || 'Transferred cleanly.') : (d.detail || 'Transfer failed.');
      } catch (_) {
        msgEl.textContent = 'Transfer failed due to network error.';
      }
    });

    // Feedback modal
    $('feedback-open-btn')?.addEventListener('click', openFeedbackModal);
    $('bug-capture-btn')?.addEventListener('click', async () => {
      const status = $('bug-shot-status');
      status.hidden = false;
      status.textContent = 'Capturing screenshot...';
      try {
        const h2c = await loadHtml2CanvasLazy();
        closeModal('feedback-modal');
        await new Promise((r) => setTimeout(r, 80));
        const canvas = await h2c(document.body, { scale: 0.75, logging: false });
        state.pendingBugScreenshot = canvas.toDataURL('image/png');
        openModal('feedback-modal');
        status.textContent = 'Screenshot attached.';
      } catch (_) {
        openModal('feedback-modal');
        status.textContent = 'Could not capture screenshot on this browser.';
      }
    });

    $('bug-submit-btn')?.addEventListener('click', async () => {
      const desc = ($('bug-desc-input')?.value || '').trim();
      if (!desc) {
        showToast('Please write a short description first.', 'error');
        return;
      }
      const resp = await apiFetch('/api/bugs', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          reporter_name: ($('bug-reporter-input')?.value || '').trim(),
          category: $('bug-category-select')?.value || 'General',
          description: desc,
          session_id: state.currentSessionId || '',
          device_info: navigator.userAgent.slice(0, 140),
          screenshot: state.pendingBugScreenshot || '',
        }),
      });
      if (resp.ok) {
        $('bug-desc-input').value = '';
        state.pendingBugScreenshot = '';
        $('bug-shot-status').hidden = true;
        showToast('Feedback submitted — thank you!', 'ok');
        openFeedbackModal();
        refreshFeedbackBadge();
      } else {
        const err = await resp.json().catch(() => ({}));
        showToast(err.detail || 'Could not submit feedback.', 'error');
      }
    });

    // Settings modal & tabs
    $('open-settings-btn')?.addEventListener('click', () => { closeMobileDrawer(); openSettingsModal('general'); });
    $('auth-action-btn')?.addEventListener('click', () => {
      if (state.user) signOut();
      else openAuthModal(false);
    });

    document.querySelectorAll('#settings-modal .modal-tab').forEach((tab) => {
      tab.addEventListener('click', () => switchSettingsTab(tab.dataset.tab));
    });

    $('prof-save-btn')?.addEventListener('click', async () => {
      const resp = await apiFetch('/api/user/profile', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          display_name: $('prof-name').value.trim(),
          location: $('prof-location').value.trim(),
          about_user: $('prof-about').value.trim(),
          interests: ($('prof-interests')?.value || '').trim(),
          custom_instructions: $('prof-instructions').value.trim(),
        }),
      });
      if (resp.ok) showToast('Profile saved.', 'ok');
      else showToast('Could not save profile.', 'error');
    });

    $('set-guest-trial-check')?.addEventListener('change', async (e) => {
      const enabled = Boolean(e.target.checked);
      const r = await apiFetch('/api/auth/guest-trial/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled }),
      });
      if (r.ok) {
        if (state.user) state.user.allow_guest_trial = enabled;
        showToast(enabled ? 'Guest trials enabled' : 'Guest trials paused', 'ok');
      }
    });

    $('invite-create-btn')?.addEventListener('click', async () => {
      const label = ($('invite-label-input')?.value || '').trim() || 'Friend';
      const days = Number($('invite-days-select')?.value || 7);
      const resp = await apiFetch('/api/tokens/guests', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ label, expires_in_days: days }),
      });
      if (resp.ok) {
        const d = await resp.json();
        $('invite-label-input').value = '';
        if (d.invite_url) {
          navigator.clipboard?.writeText(d.invite_url).catch(() => {});
        }
        showToast(`Invite link for ${label} created & copied.`, 'ok');
        loadInvitesAndUsers();
      }
    });

    $('google-cfg-save-btn')?.addEventListener('click', async () => {
      const cid = ($('google-cid-input')?.value || '').trim();
      const csec = ($('google-csec-input')?.value || '').trim();
      if (!cid) {
        showToast('Enter a Google Client ID first.', 'error');
        return;
      }
      const resp = await apiFetch('/api/auth/google-config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ client_id: cid, client_secret: csec }),
      });
      const d = await resp.json().catch(() => ({}));
      if (resp.ok) {
        $('google-csec-input').value = '';
        showToast(d.message || 'Google Sign-In saved permanently.', 'ok');
        loadIntegrationsConfig();
      } else {
        showToast(d.detail || 'Could not save Google Sign-In config.', 'error');
      }
    });

    $('github-cfg-save-btn')?.addEventListener('click', async () => {
      const repo = ($('github-repo-input')?.value || '').trim();
      const token = ($('github-pat-input')?.value || '').trim();
      if (!token) {
        showToast('Paste a GitHub Personal Access Token.', 'error');
        return;
      }
      const resp = await apiFetch('/api/github/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ repo, token }),
      });
      const d = await resp.json().catch(() => ({}));
      if (resp.ok) {
        $('github-pat-input').value = '';
        showToast('GitHub issue sync connected.', 'ok');
        loadIntegrationsConfig();
      } else {
        showToast(d.detail || 'GitHub verification failed.', 'error');
      }
    });

    // Auth modal actions
    $('guest-trial-btn')?.addEventListener('click', startGuestTrial);
    $('auth-close-btn')?.addEventListener('click', closeAuthModal);

    const requestOtp = async (mode) => {
      setAuthError('');
      const email = ($('auth-email-input')?.value || '').trim();
      if (!email || !email.includes('@')) {
        setAuthError('Enter a valid email address.');
        return;
      }
      const resp = await fetch('/api/auth/send-code', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email, mode }),
      });
      const d = await resp.json().catch(() => ({}));
      if (!resp.ok || d.status === 'not_found' || d.status === 'already_exists') {
        setAuthError(d.message || d.detail || 'Could not send verification code.');
        return;
      }
      $('auth-otp-step').hidden = false;
      showToast(d.message || 'Check your email for the 6-digit code.', 'ok');
    };

    $('auth-send-login-btn')?.addEventListener('click', () => requestOtp('login'));
    $('auth-send-signup-btn')?.addEventListener('click', () => requestOtp('signup'));
    $('auth-verify-otp-btn')?.addEventListener('click', async () => {
      setAuthError('');
      const email = ($('auth-email-input')?.value || '').trim();
      const code = ($('auth-otp-input')?.value || '').trim();
      const resp = await fetch('/api/auth/verify-code', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({ email, code }),
      });
      const d = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        setAuthError(d.detail || 'Verification failed.');
        return;
      }
      state.token = '';
      closeAuthModal();
      await initSession();
    });

    $('auth-token-submit-btn')?.addEventListener('click', async () => {
      setAuthError('');
      const raw = ($('auth-token-input')?.value || '').trim();
      if (!raw) {
        setAuthError('Paste an invite token or host access key.');
        return;
      }
      const check = await fetch('/api/auth/exchange-token', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({ token: raw }),
      });
      if (check.ok) {
        $('auth-token-input').value = '';
        state.token = '';
        closeAuthModal();
        await initSession();
      } else {
        state.token = '';
        setAuthError('That access key was not recognized.');
      }
    });

    // Global modal close handlers
    document.querySelectorAll('.modal-close-x').forEach((btn) => {
      btn.addEventListener('click', () => closeModal(btn.getAttribute('data-close')));
    });
    document.querySelectorAll('.modal-overlay').forEach((overlay) => {
      overlay.addEventListener('click', (e) => {
        if (e.target === overlay && overlay.id !== 'auth-modal') {
          overlay.hidden = true;
        }
      });
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        document.querySelectorAll('.modal-overlay:not([hidden])').forEach((m) => {
          if (m.id !== 'auth-modal') m.hidden = true;
        });
        closeMobileDrawer();
      }
    });
  }

  // Expose contract functions cleanly on window for automated checks & debugging
  window.fetchSessions = fetchSessions;
  window.switchSession = switchSession;
  window.fetchTokenSummary = fetchTokenSummary;
  window.renderProgressive = renderProgressive;

  // Boot
  document.addEventListener('DOMContentLoaded', () => {
    applyTheme(state.theme);
    const ttsBtn = $('tts-toggle-btn');
    if (ttsBtn) {
      ttsBtn.classList.toggle('active', state.ttsEnabled);
      ttsBtn.setAttribute('aria-pressed', String(state.ttsEnabled));
    }
    bindEvents();
    initSession();

    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('/sw.js').catch(() => {});
    }
  });
})();
