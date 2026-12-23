/* ==========================================================================
   HSL 知识助手 WebUI — application logic (vanilla JS, no build step)
   ========================================================================== */
(function () {
  'use strict';

  const $ = (id) => document.getElementById(id);

  const els = {
    sidebar: $('sidebar'),
    sessionList: $('session-list'),
    newChatBtn: $('new-chat-btn'),
    healthDot: $('health-dot'),
    healthText: $('health-text'),
    healthModels: $('health-models'),
    healthWarn: $('health-warn'),
    topbarTitle: $('topbar-title'),
    dictPill: $('dict-pill'),
    memoryBtn: $('memory-btn'),
    memoryModal: $('memory-modal'),
    memoryList: $('memory-list'),
    memoryClose: $('memory-close'),
    evolutionBtn: $('evolution-btn'),
    evolutionModal: $('evolution-modal'),
    evolutionList: $('evolution-list'),
    evolutionClose: $('evolution-close'),
    evolutionRun: $('evolution-run'),
    themeBtn: $('theme-btn'),
    menuBtn: $('menu-btn'),
    messages: $('messages'),
    emptyState: $('empty-state'),
    attachmentRow: $('attachment-row'),
    fileInput: $('file-input'),
    attachBtn: $('attach-btn'),
    input: $('input'),
    sendBtn: $('send-btn'),
    stopBtn: $('stop-btn'),
    composerStatus: $('composer-status'),
    toastContainer: $('toast-container'),
    dropOverlay: $('drop-overlay'),
  };

  const state = {
    health: null,
    sessions: [],
    currentId: null,
    detail: null,
    attachments: [],
    streaming: false,
    messagesInner: null,
    proactiveShown: new Set(),
  };

  const TOOL_LABELS = {
    Skill: '加载技能',
    attachment_outline: '附件大纲',
    attachment_read: '读取附件',
    attachment_find: '检索附件',
    attachment_build_cards: '生成证据卡',
    dictionary_lookup: '检索资料库',
    dictionary_entry: '读取词条',
    dictionary_compute: '量化计算',
    dictionary_quantify: '量化分析',
    reference_read: '读取模板/参考',
    memory_save: '记住信息',
    memory_search: '检索长期记忆',
    memory_list: '查看长期记忆',
    memory_forget: '忘记信息',
    task_create: '创建任务',
    task_update: '更新任务',
    task_list: '查看任务',
    proactive_mute: '停止主动提醒',
  };

  const MODE_LABELS = { simple: '简单档', medium: '中等档', complex: '复杂档' };
  const TIER_LABELS = { fast: 'fast', standard: 'standard', strong: 'strong' };

  // ---------------------------------------------------------------------
  // Utilities
  // ---------------------------------------------------------------------
  async function api(path, options) {
    const opts = Object.assign({ headers: {} }, options || {});
    if (opts.body && !(opts.body instanceof FormData)) {
      opts.headers['Content-Type'] = 'application/json';
    }
    const resp = await fetch(path, opts);
    let data = null;
    try {
      data = await resp.json();
    } catch (e) {
      data = null;
    }
    if (!resp.ok) {
      const message = (data && data.error) || ('请求失败（HTTP ' + resp.status + '）');
      throw new Error(message);
    }
    return data;
  }

  function toast(message, kind) {
    const el = document.createElement('div');
    el.className = 'toast' + (kind ? ' toast-' + kind : '');
    el.textContent = message;
    els.toastContainer.appendChild(el);
    setTimeout(() => {
      el.style.opacity = '0';
      el.style.transition = 'opacity .25s';
      setTimeout(() => el.remove(), 260);
    }, kind === 'error' ? 5200 : 3000);
  }

  function fmtTime(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (isNaN(d.getTime())) return '';
    const now = new Date();
    const diff = (now.getTime() - d.getTime()) / 1000;
    if (diff >= 0 && diff < 60) return '刚刚';
    if (diff >= 0 && diff < 3600) return Math.floor(diff / 60) + ' 分钟前';
    const pad = (n) => String(n).padStart(2, '0');
    if (d.toDateString() === now.toDateString()) return pad(d.getHours()) + ':' + pad(d.getMinutes());
    const sameYear = d.getFullYear() === now.getFullYear();
    return (sameYear ? '' : d.getFullYear() + '年') + (d.getMonth() + 1) + '月' + d.getDate() + '日';
  }

  function fmtTokens(n) {
    if (!n && n !== 0) return '';
    if (n >= 1000) return (n / 1000).toFixed(1).replace(/\.0$/, '') + 'k';
    return String(n);
  }

  function isNearBottom() {
    const m = els.messages;
    return m.scrollHeight - m.scrollTop - m.clientHeight < 160;
  }

  function scrollToBottom(force) {
    if (force || isNearBottom()) {
      els.messages.scrollTop = els.messages.scrollHeight;
    }
  }

  // ---------------------------------------------------------------------
  // Theme
  // ---------------------------------------------------------------------
  function initTheme() {
    let theme = null;
    try { theme = localStorage.getItem('hsl-theme'); } catch (e) { /* ignore */ }
    if (!theme) {
      theme = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
    }
    document.documentElement.dataset.theme = theme;
  }

  function toggleTheme() {
    const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    document.documentElement.dataset.theme = next;
    try { localStorage.setItem('hsl-theme', next); } catch (e) { /* ignore */ }
  }

  // ---------------------------------------------------------------------
  // Health
  // ---------------------------------------------------------------------
  async function loadHealth() {
    try {
      const health = await api('/api/health');
      state.health = health;
      els.healthDot.className = 'dot ' + (health.configured ? 'dot-ok' : 'dot-warn');
      els.healthText.textContent = health.configured ? '模型已就绪' : '未配置模型密钥';
      const m = health.models || {};
      els.healthModels.textContent = health.configured
        ? '路由 ' + m.classifier + ' · 档位 ' + m.fast + ' / ' + m.standard + ' / ' + m.strong +
          (health.prefetch_enabled ? ' · 预取 ' + m.prefetch : ' · 预取未启用')
        : 'provider: ' + health.provider;
      if (health.model_error) {
        els.healthWarn.hidden = false;
        els.healthWarn.textContent = health.model_error;
      } else {
        els.healthWarn.hidden = true;
      }
      if (health.dictionary) {
        els.dictPill.hidden = false;
        els.dictPill.textContent = '资料库 ' + health.dictionary.terms + ' 词条 · ' +
          health.dictionary.scenarios.length + ' 场景 · ' + health.dictionary.metrics + ' 指标';
      }
      els.composerStatus.textContent = health.configured
        ? 'Enter 发送 · Shift+Enter 换行 · 可拖拽/粘贴附件'
        : '请先在 .env 中配置模型密钥后重启服务';
    } catch (err) {
      els.healthDot.className = 'dot dot-warn';
      els.healthText.textContent = '后端未连接';
      els.healthModels.textContent = String(err.message || err);
    }
  }

  // ---------------------------------------------------------------------
  // Sessions
  // ---------------------------------------------------------------------
  function renderSessionList() {
    els.sessionList.innerHTML = '';
    if (!state.sessions.length) {
      const empty = document.createElement('div');
      empty.className = 'session-meta';
      empty.style.padding = '6px 8px';
      empty.textContent = '暂无会话';
      els.sessionList.appendChild(empty);
      return;
    }
    state.sessions.forEach((s) => {
      const item = document.createElement('div');
      item.className = 'session-item' + (s.id === state.currentId ? ' active' : '');
      item.title = s.title || '新对话';

      const title = document.createElement('div');
      title.className = 'session-title';
      title.textContent = s.title || '新对话';
      const meta = document.createElement('div');
      meta.className = 'session-meta';
      meta.textContent = (s.message_count || 0) + ' 条 · ' + fmtTime(s.updated_at);
      item.appendChild(title);
      item.appendChild(meta);

      const del = document.createElement('button');
      del.className = 'session-del';
      del.type = 'button';
      del.title = '删除会话';
      del.textContent = '✕';
      del.addEventListener('click', (ev) => {
        ev.stopPropagation();
        deleteSession(s.id);
      });
      item.appendChild(del);

      item.addEventListener('click', () => {
        if (state.streaming) {
          toast('请先停止当前生成，再切换会话', 'error');
          return;
        }
        if (s.id !== state.currentId) loadSession(s.id);
        closeSidebarMobile();
      });
      els.sessionList.appendChild(item);
    });
  }

  async function refreshSessionList() {
    try {
      const data = await api('/api/sessions');
      state.sessions = data.sessions || [];
      renderSessionList();
    } catch (err) {
      /* keep old list */
    }
  }

  async function createSession() {
    const data = await api('/api/sessions', { method: 'POST' });
    const session = data.session;
    state.sessions.unshift({
      id: session.id,
      title: session.title,
      created_at: session.created_at,
      updated_at: session.updated_at,
      message_count: session.message_count || 0,
    });
    state.currentId = session.id;
    state.detail = session;
    try { localStorage.setItem('hsl-session', session.id); } catch (e) { /* ignore */ }
    state.attachments = [];
    renderAttachmentRow();
    renderTranscript();
    renderSessionList();
    updateTitle();
    els.input.focus();
    return session;
  }

  async function loadSession(id) {
    try {
      const data = await api('/api/sessions/' + encodeURIComponent(id));
      state.currentId = id;
      state.detail = data.session;
      try { localStorage.setItem('hsl-session', id); } catch (e) { /* ignore */ }
      state.attachments = [];
      renderAttachmentRow();
      renderTranscript();
      renderSessionList();
      updateTitle();
      scrollToBottom(true);
      state.proactiveShown = new Set();
      await refreshProactive();
    } catch (err) {
      toast('加载会话失败：' + err.message, 'error');
    }
  }

  async function refreshCurrentSession() {
    if (!state.currentId) return;
    try {
      const data = await api('/api/sessions/' + encodeURIComponent(state.currentId));
      state.detail = data.session;
      updateTitle();
    } catch (e) { /* ignore */ }
    await refreshSessionList();
  }

  async function deleteSession(id) {
    if (!window.confirm('确定删除这个会话吗？删除后无法恢复。')) return;
    try {
      await api('/api/sessions/' + encodeURIComponent(id), { method: 'DELETE' });
      state.sessions = state.sessions.filter((s) => s.id !== id);
      if (state.currentId === id) {
        state.currentId = null;
        if (state.sessions.length) {
          await loadSession(state.sessions[0].id);
        } else {
          await createSession();
        }
      } else {
        renderSessionList();
      }
      toast('会话已删除', 'ok');
    } catch (err) {
      toast('删除失败：' + err.message, 'error');
    }
  }

  function updateTitle() {
    const title = state.detail ? (state.detail.title || '新对话') : '新对话';
    els.topbarTitle.textContent = title;
    document.title = title + ' · 知识助手';
  }

  // ---------------------------------------------------------------------
  // Transcript rendering (loaded from server)
  // ---------------------------------------------------------------------
  function ensureInner() {
    if (!state.messagesInner) {
      state.messagesInner = document.createElement('div');
      state.messagesInner.className = 'messages-inner';
    }
    return state.messagesInner;
  }

  function renderTranscript() {
    els.messages.innerHTML = '';
    state.messagesInner = null;
    const transcript = (state.detail && state.detail.transcript) || [];
    if (!transcript.length) {
      els.emptyState.hidden = false;
      els.messages.appendChild(els.emptyState);
      return;
    }
    els.emptyState.hidden = true;
    els.emptyState.hidden = true;
    const inner = ensureInner();
    els.messages.appendChild(inner);
    transcript.forEach((entry) => {
      if (entry.role === 'user') {
        inner.appendChild(buildUserMessageEl(entry));
      } else if (entry.role === 'assistant') {
        inner.appendChild(buildAssistantMessageEl(entry));
      }
    });
  }

  function hideEmptyState() {
    els.emptyState.hidden = true;
    if (els.emptyState.parentNode === els.messages) {
      els.messages.removeChild(els.emptyState);
    }
    if (!state.messagesInner) {
      state.messagesInner = document.createElement('div');
      state.messagesInner.className = 'messages-inner';
    }
    if (state.messagesInner.parentNode !== els.messages) {
      els.messages.appendChild(state.messagesInner);
    }
  }

  function buildAttachmentChip(att) {
    const chip = document.createElement('span');
    chip.className = 'att-item';
    const name = document.createElement('span');
    name.className = 'att-name';
    name.textContent = att.filename || att.doc_id;
    const meta = document.createElement('span');
    meta.className = 'att-meta';
    meta.textContent = (att.kind || '文件') + ' · ' + (att.pages || 1) + ' 页 · 约 ' + fmtTokens(att.est_tokens || 0) + ' token';
    chip.appendChild(name);
    chip.appendChild(meta);
    return chip;
  }

  function buildUserMessageEl(entry) {
    const wrap = document.createElement('div');
    wrap.className = 'msg msg-user';
    if (entry.content) {
      const bubble = document.createElement('div');
      bubble.className = 'user-bubble';
      bubble.textContent = entry.content;
      wrap.appendChild(bubble);
    }
    const atts = entry.attachments || [];
    if (atts.length) {
      const row = document.createElement('div');
      row.className = 'user-attachments';
      atts.forEach((att) => row.appendChild(buildAttachmentChip(att)));
      wrap.appendChild(row);
    }
    return wrap;
  }

  function appendUserMessage(entry) {
    hideEmptyState();
    const el = buildUserMessageEl(entry);
    state.messagesInner.appendChild(el);
    scrollToBottom(true);
  }

  function makeBadge(text, cls, title) {
    const b = document.createElement('span');
    b.className = 'badge ' + cls;
    b.textContent = text;
    if (title) b.title = title;
    return b;
  }

  function routeBadges(route) {
    const badges = [];
    if (!route) return badges;
    const mode = route.mode || 'medium';
    const modeLabel = (MODE_LABELS[mode] || mode) + ' → ' + (TIER_LABELS[route.tier] || route.tier || '');
    badges.push(makeBadge(
      modeLabel,
      'badge-' + mode,
      '路由器判定：mode=' + mode + '，档位=' + (route.tier || '') +
        (route.model ? '，模型=' + route.model : '') +
        (route.confidence !== undefined ? '，置信度=' + route.confidence : '') +
        (route.latency_ms !== undefined ? '，分类耗时=' + route.latency_ms + 'ms' : ''),
    ));
    badges.push(route.need_search
      ? makeBadge('需要联网', 'badge-prefetch-ok', '路由判定需要时效性信息，将触发隔离预取')
      : makeBadge('无需联网', 'badge-neutral', '路由判定无需时效性预取'));
    if (route.degraded) {
      badges.push(makeBadge('分类降级', 'badge-degraded', '分类器超时或输出非法，已使用启发式兜底'));
    }
    return badges;
  }

  function prefetchBadge(prefetch) {
    if (!prefetch) return null;
    const status = prefetch.status || 'disabled';
    const map = {
      ok: ['联网预取 · 已获取', 'badge-prefetch-ok'],
      miss: ['联网预取 · 无结果', 'badge-prefetch-miss'],
      error: ['联网预取 · 失败', 'badge-prefetch-error'],
      disabled: ['未触发预取', 'badge-prefetch-disabled'],
      skipped: ['预取已跳过', 'badge-prefetch-skipped'],
    };
    let entry = map[status] || ['预取 ' + status, 'badge-neutral'];
    let tip = '时效性预取状态：' + status;
    if (status === 'disabled' && prefetch.reason === 'unavailable') {
      entry = ['预取不可用', 'badge-prefetch-disabled'];
      tip = '当前模型供应商不支持服务端联网检索（如 DeepSeek API 无 enable_search），本轮不会注入时效信息；模型将基于已有知识回答并提示无法确认最新情况';
    }
    if (prefetch.latency_ms) tip += '，耗时 ' + prefetch.latency_ms + 'ms';
    if (prefetch.facts) tip += '，事实 ' + prefetch.facts + ' 条';
    if (prefetch.chars) tip += '，摘要 ' + prefetch.chars + ' 字';
    if (prefetch.reason && prefetch.reason !== 'unavailable') tip += '，原因 ' + prefetch.reason;
    return makeBadge(entry[0], entry[1], tip);
  }

  function buildThinkingEl(item) {
    const details = document.createElement('details');
    details.className = 'thinking-box';
    const summary = document.createElement('summary');
    summary.textContent = '思考过程';
    const body = document.createElement('div');
    body.className = 'thinking-body';
    body.textContent = item.text || '';
    details.appendChild(summary);
    details.appendChild(body);
    details._body = body;
    return details;
  }

  function prettyJson(raw) {
    if (!raw) return '';
    try {
      return JSON.stringify(JSON.parse(raw), null, 2);
    } catch (e) {
      return raw;
    }
  }

  function buildToolCardEl(item) {
    const refs = createToolCardDom(item.name || 'tool');
    refs.argsRaw = item.input || '';
    refs.argsPre.textContent = prettyJson(refs.argsRaw);
    refs.outputRaw = item.output || '';
    refs.outPre.textContent = refs.outputRaw;
    setToolStatus(refs, item.state || 'pending');
    if (refs.outputRaw) refs.outputWrap.hidden = false;
    // Auto-open cards that have interesting content when replaying history.
    if (refs.argsRaw || refs.outputRaw) {
      if (item.state === 'error' || item.state === 'denied' || item.state === 'interrupted') {
        refs.body.hidden = false;
      }
    }
    return refs;
  }

  function setToolStatus(refs, status) {
    refs.card.dataset.state = status;
    refs.statusEl.className = 'tool-status';
    if (status === 'pending') {
      refs.statusEl.textContent = '调用中…';
      refs.statusEl.classList.add('running');
    } else if (status === 'running') {
      refs.statusEl.textContent = '执行中…';
      refs.statusEl.classList.add('running');
    } else if (status === 'success') {
      refs.statusEl.textContent = '完成';
      refs.statusEl.classList.add('success');
    } else if (status === 'error') {
      refs.statusEl.textContent = '失败';
      refs.statusEl.classList.add('error');
    } else if (status === 'denied') {
      refs.statusEl.textContent = '已拒绝';
      refs.statusEl.classList.add('denied');
    } else if (status === 'interrupted') {
      refs.statusEl.textContent = '已中断';
      refs.statusEl.classList.add('interrupted');
    } else {
      refs.statusEl.textContent = status;
    }
  }

  function createToolCardDom(name) {
    const card = document.createElement('div');
    card.className = 'tool-card';
    const head = document.createElement('div');
    head.className = 'tool-head';
    const icon = document.createElement('span');
    icon.className = 'tool-icon';
    icon.textContent = '🛠';
    const nameEl = document.createElement('span');
    nameEl.className = 'tool-name';
    nameEl.textContent = name;
    const desc = document.createElement('span');
    desc.className = 'tool-desc';
    desc.textContent = TOOL_LABELS[name] || '';
    const statusEl = document.createElement('span');
    statusEl.className = 'tool-status';
    head.appendChild(icon);
    head.appendChild(nameEl);
    head.appendChild(desc);
    head.appendChild(statusEl);

    const body = document.createElement('div');
    body.className = 'tool-body';
    body.hidden = true;

    const argsLabel = document.createElement('div');
    argsLabel.className = 'tool-label';
    argsLabel.textContent = '参数';
    const argsPre = document.createElement('pre');
    argsPre.className = 'tool-pre';
    const outputWrap = document.createElement('div');
    const outLabel = document.createElement('div');
    outLabel.className = 'tool-label';
    outLabel.textContent = '结果';
    const outPre = document.createElement('pre');
    outPre.className = 'tool-pre';
    outputWrap.appendChild(outLabel);
    outputWrap.appendChild(outPre);
    outputWrap.hidden = true;

    body.appendChild(argsLabel);
    body.appendChild(argsPre);
    body.appendChild(outputWrap);

    head.addEventListener('click', () => { body.hidden = !body.hidden; });
    card.appendChild(head);
    card.appendChild(body);

    return {
      card: card, head: head, desc: desc, statusEl: statusEl, body: body,
      argsLabel: argsLabel, argsPre: argsPre, outputWrap: outputWrap, outPre: outPre,
      argsRaw: '', outputRaw: '',
    };
  }

  function buildAssistantMessageEl(entry) {
    const wrap = document.createElement('div');
    wrap.className = 'msg msg-assistant';
    const avatar = document.createElement('div');
    avatar.className = 'assistant-avatar';
    avatar.textContent = '知';
    const body = document.createElement('div');
    body.className = 'assistant-body';
    wrap.appendChild(avatar);
    wrap.appendChild(body);

    const badgeRow = document.createElement('div');
    badgeRow.className = 'badge-row';
    routeBadges(entry.route).forEach((b) => badgeRow.appendChild(b));
    const pb = prefetchBadge(entry.prefetch);
    if (pb) badgeRow.appendChild(pb);
    if (badgeRow.childNodes.length) body.appendChild(badgeRow);

    const items = entry.items || [];
    items.forEach((item) => {
      if (item.kind === 'thinking') {
        body.appendChild(buildThinkingEl(item));
      } else if (item.kind === 'text') {
        const div = document.createElement('div');
        div.className = 'md';
        div.innerHTML = window.renderMarkdown(item.text || '');
        body.appendChild(div);
      } else if (item.kind === 'tool') {
        const refs = buildToolCardEl(item);
        body.appendChild(refs.card);
      }
    });

    if (entry.error && entry.error.message) {
      const err = document.createElement('div');
      err.className = 'error-box';
      err.textContent = '生成出错：' + entry.error.message;
      body.appendChild(err);
    }
    if (entry.finished_reason === 'cancelled' || entry.finished_reason === 'interrupted') {
      const note = document.createElement('div');
      note.className = 'stopped-note';
      note.textContent = '已停止生成';
      body.appendChild(note);
    }
    const usage = entry.usage || {};
    if ((usage.input_tokens || 0) + (usage.output_tokens || 0) > 0) {
      const tokens = makeBadge(
        'tokens ' + fmtTokens(usage.input_tokens) + ' / ' + fmtTokens(usage.output_tokens),
        'badge-neutral',
        '本轮主模型累计 token：输入 ' + usage.input_tokens + '，输出 ' + usage.output_tokens,
      );
      body.appendChild(tokens);
    }
    if (!body.childNodes.length) {
      const div = document.createElement('div');
      div.className = 'md';
      div.textContent = '（无内容）';
      body.appendChild(div);
    }
    return wrap;
  }

  // ---------------------------------------------------------------------
  // Live streaming rendering
  // ---------------------------------------------------------------------
  function beginAssistantLive() {
    hideEmptyState();
    const wrap = document.createElement('div');
    wrap.className = 'msg msg-assistant';
    const avatar = document.createElement('div');
    avatar.className = 'assistant-avatar';
    avatar.textContent = '知';
    const body = document.createElement('div');
    body.className = 'assistant-body';
    wrap.appendChild(avatar);
    wrap.appendChild(body);

    const badgeRow = document.createElement('div');
    badgeRow.className = 'badge-row';
    badgeRow.appendChild(makeBadge('正在分析请求…', 'badge-neutral'));
    body.appendChild(badgeRow);

    const itemsContainer = document.createElement('div');
    itemsContainer.className = 'assistant-body';
    itemsContainer.style.gap = '10px';
    body.appendChild(itemsContainer);

    state.messagesInner.appendChild(wrap);
    scrollToBottom(true);

    return {
      wrap: wrap, body: body, badgeRow: badgeRow, items: itemsContainer,
      thinking: {}, texts: {}, tools: {}, textOrder: [],
      tokensBadge: null, started: false, ended: false, done: false,
    };
  }

  function scheduleTextRender(item) {
    if (item.raf) return;
    item.raf = requestAnimationFrame(() => {
      item.raf = null;
      item.el.innerHTML = window.renderMarkdown(item.raw);
      scrollToBottom(false);
    });
  }

  function handleStreamEvent(evt, live) {
    if (!evt || !evt.type) return;
    switch (evt.type) {
      case 'user':
        break;
      case 'start': {
        live.started = true;
        live.badgeRow.innerHTML = '';
        routeBadges(evt.route).forEach((b) => live.badgeRow.appendChild(b));
        const pb = prefetchBadge(evt.prefetch);
        if (pb) live.badgeRow.appendChild(pb);
        break;
      }
      case 'thinking_start': {
        const el = document.createElement('details');
        el.className = 'thinking-box';
        const summary = document.createElement('summary');
        summary.textContent = '思考过程';
        const body = document.createElement('div');
        body.className = 'thinking-body';
        el.appendChild(summary);
        el.appendChild(body);
        live.thinking[evt.id] = { el: el, body: body, text: '' };
        live.items.appendChild(el);
        scrollToBottom(false);
        break;
      }
      case 'thinking_delta': {
        const t = live.thinking[evt.id];
        if (t) {
          t.text += evt.delta || '';
          t.body.textContent = t.text;
          scrollToBottom(false);
        }
        break;
      }
      case 'text_start': {
        const el = document.createElement('div');
        el.className = 'md streaming-cursor';
        live.items.appendChild(el);
        const item = { el: el, raw: '', raf: null, done: false };
        live.texts[evt.id] = item;
        live.textOrder.push(item);
        scrollToBottom(false);
        break;
      }
      case 'text_delta': {
        const t = live.texts[evt.id];
        if (t) {
          t.raw += evt.delta || '';
          scheduleTextRender(t);
        }
        break;
      }
      case 'text_end': {
        const t = live.texts[evt.id];
        if (t) {
          t.done = true;
          if (t.raf) { cancelAnimationFrame(t.raf); t.raf = null; }
          t.el.innerHTML = window.renderMarkdown(t.raw);
          t.el.classList.remove('streaming-cursor');
          scrollToBottom(false);
        }
        break;
      }
      case 'tool_start': {
        const refs = createToolCardDom(evt.name || 'tool');
        setToolStatus(refs, 'pending');
        live.tools[evt.id] = refs;
        live.items.appendChild(refs.card);
        scrollToBottom(false);
        break;
      }
      case 'tool_input_delta': {
        const refs = live.tools[evt.id];
        if (refs) {
          refs.argsRaw += evt.delta || '';
          refs.argsPre.textContent = refs.argsRaw.length > 400 ? refs.argsRaw.slice(0, 400) + '…' : refs.argsRaw;
        }
        break;
      }
      case 'tool_call_end': {
        const refs = live.tools[evt.id];
        if (refs) {
          refs.argsPre.textContent = prettyJson(refs.argsRaw);
        }
        break;
      }
      case 'tool_result_start': {
        const refs = live.tools[evt.id];
        if (refs) {
          setToolStatus(refs, 'running');
          refs.outputWrap.hidden = false;
        }
        break;
      }
      case 'tool_result_delta': {
        const refs = live.tools[evt.id];
        if (refs) {
          refs.outputRaw += evt.delta || '';
          refs.outPre.textContent = refs.outputRaw;
          scrollToBottom(false);
        }
        break;
      }
      case 'tool_result_end': {
        const refs = live.tools[evt.id];
        if (refs) {
          setToolStatus(refs, evt.state || 'success');
          refs.outPre.textContent = refs.outputRaw;
          if (evt.state && evt.state !== 'success') refs.body.hidden = false;
        }
        break;
      }
      case 'end': {
        live.ended = true;
        const usage = evt.usage || {};
        if ((usage.input_tokens || 0) + (usage.output_tokens || 0) > 0) {
          // Keep the tokens badge as the last row of the assistant body.
          const badge = makeBadge(
            'tokens ' + fmtTokens(usage.input_tokens) + ' / ' + fmtTokens(usage.output_tokens),
            'badge-neutral',
            '本轮主模型累计 token：输入 ' + usage.input_tokens + '，输出 ' + usage.output_tokens,
          );
          const row = document.createElement('div');
          row.className = 'badge-row';
          row.appendChild(badge);
          live.body.appendChild(row);
        }
        if (evt.error && evt.error.message) {
          const err = document.createElement('div');
          err.className = 'error-box';
          err.textContent = '生成出错：' + evt.error.message;
          live.items.appendChild(err);
          toast(evt.error.message, 'error');
        }
        scrollToBottom(false);
        break;
      }
      case 'cancelled': {
        const note = document.createElement('div');
        note.className = 'stopped-note';
        note.textContent = '已停止生成';
        live.items.appendChild(note);
        scrollToBottom(false);
        break;
      }
      case 'error': {
        if (!live.started) {
          live.badgeRow.innerHTML = '';
          live.badgeRow.appendChild(makeBadge('未开始', 'badge-neutral'));
        }
        const err = document.createElement('div');
        err.className = 'error-box';
        err.textContent = evt.message || '未知错误';
        live.items.appendChild(err);
        toast(evt.message || '发生错误', 'error');
        scrollToBottom(false);
        break;
      }
      case 'notice': {
        const note = document.createElement('div');
        note.className = 'notice-box';
        note.textContent = evt.message || '';
        live.items.appendChild(note);
        scrollToBottom(false);
        break;
      }
      case 'done': {
        live.done = true;
        break;
      }
      default:
        break;
    }
  }

  function finalizeLive(live) {
    Object.keys(live.texts).forEach((id) => {
      const t = live.texts[id];
      if (t.raf) { cancelAnimationFrame(t.raf); t.raf = null; }
      t.el.innerHTML = window.renderMarkdown(t.raw);
      t.el.classList.remove('streaming-cursor');
    });
    if (!live.started && !live.badgeRow.childNodes.length) {
      live.badgeRow.appendChild(makeBadge('未开始', 'badge-neutral'));
    }
  }

  // ---------------------------------------------------------------------
  // Sending / streaming
  // ---------------------------------------------------------------------
  function setStreaming(on) {
    state.streaming = on;
    els.sendBtn.hidden = on;
    els.stopBtn.hidden = !on;
    els.attachBtn.disabled = on;
    els.input.placeholder = on ? '正在生成回复…' : '输入问题，或粘贴/拖入附件…（Enter 发送，Shift+Enter 换行）';
    updateSendEnabled();
  }

  async function sendMessage() {
    if (state.streaming) return;
    const text = els.input.value.trim();
    if (!text && state.attachments.length === 0) {
      els.input.focus();
      return;
    }
    if (!state.currentId) {
      try { await createSession(); } catch (err) { toast('创建会话失败：' + err.message, 'error'); return; }
    }
    const attachments = state.attachments.slice();
    const attachmentIds = attachments.map((a) => a.doc_id);

    els.input.value = '';
    autoGrow();
    state.attachments = [];
    renderAttachmentRow();

    appendUserMessage({ role: 'user', content: text, attachments: attachments, created_at: new Date().toISOString() });
    setStreaming(true);
    const live = beginAssistantLive();

    try {
      const resp = await fetch('/api/sessions/' + encodeURIComponent(state.currentId) + '/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: text, attachments: attachmentIds }),
      });
      if (!resp.ok || !resp.body) {
        let message = '请求失败（HTTP ' + resp.status + '）';
        try {
          const data = await resp.json();
          if (data && data.error) message = data.error;
        } catch (e) { /* ignore */ }
        handleStreamEvent({ type: 'error', message: message }, live);
      } else {
        const reader = resp.body.getReader();
        const decoder = new TextDecoder('utf-8');
        let buffer = '';
        while (true) {
          const chunk = await reader.read();
          if (chunk.done) break;
          buffer += decoder.decode(chunk.value, { stream: true });
          let sep;
          while ((sep = buffer.indexOf('\n\n')) !== -1) {
            const frame = buffer.slice(0, sep);
            buffer = buffer.slice(sep + 2);
            const dataLines = frame.split('\n')
              .filter((line) => line.indexOf('data:') === 0)
              .map((line) => line.slice(5).replace(/^ /, ''));
            if (!dataLines.length) continue;
            let evt = null;
            try { evt = JSON.parse(dataLines.join('\n')); } catch (e) { continue; }
            handleStreamEvent(evt, live);
          }
        }
        if (!live.done) {
          // Stream closed without explicit done (e.g. server restart).
          handleStreamEvent({ type: 'done' }, live);
        }
      }
    } catch (err) {
      handleStreamEvent({ type: 'error', message: '网络错误：' + (err && err.message ? err.message : err) }, live);
    } finally {
      finalizeLive(live);
      setStreaming(false);
      await refreshCurrentSession();
      await refreshProactive();
      els.input.focus();
    }
  }

  async function stopGeneration() {
    if (!state.streaming || !state.currentId) return;
    els.stopBtn.disabled = true;
    try {
      await api('/api/sessions/' + encodeURIComponent(state.currentId) + '/cancel', { method: 'POST' });
    } catch (err) {
      toast('停止失败：' + err.message, 'error');
    } finally {
      setTimeout(() => { els.stopBtn.disabled = false; }, 400);
    }
  }

  // ---------------------------------------------------------------------
  // Attachments
  // ---------------------------------------------------------------------
  function renderAttachmentRow() {
    els.attachmentRow.innerHTML = '';
    if (typeof updateSendEnabled === 'function') updateSendEnabled();
    if (!state.attachments.length) {
      els.attachmentRow.hidden = true;
      return;
    }
    els.attachmentRow.hidden = false;
    state.attachments.forEach((att) => {
      const chip = document.createElement('span');
      chip.className = 'att-item';
      chip.title = att.filename + ' [' + att.doc_id + ']';
      const name = document.createElement('span');
      name.className = 'att-name';
      name.textContent = att.filename;
      const meta = document.createElement('span');
      meta.className = 'att-meta';
      meta.textContent = (att.kind || '') + ' · ' + (att.pages || 1) + '页' + (att.long ? ' · 长文' : '') + (att.ocr_suspected ? ' · OCR' : '');
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'att-remove';
      btn.title = '移除附件';
      btn.textContent = '✕';
      btn.addEventListener('click', () => {
        state.attachments = state.attachments.filter((a) => a.doc_id !== att.doc_id);
        renderAttachmentRow();
      });
      chip.appendChild(name);
      chip.appendChild(meta);
      chip.appendChild(btn);
      els.attachmentRow.appendChild(chip);
    });
  }

  async function uploadFiles(fileList) {
    const files = Array.prototype.slice.call(fileList || []);
    if (!files.length) return;
    if (state.streaming) {
      toast('正在生成回复，请稍后再上传附件', 'error');
      return;
    }
    if (!state.currentId) {
      try { await createSession(); } catch (err) { toast('创建会话失败：' + err.message, 'error'); return; }
    }
    const form = new FormData();
    files.forEach((f) => form.append('files', f, f.name));
    toast('正在上传并解析 ' + files.length + ' 个文件…');
    try {
      const data = await api('/api/sessions/' + encodeURIComponent(state.currentId) + '/upload', {
        method: 'POST',
        body: form,
      });
      (data.attachments || []).forEach((att) => {
        if (!state.attachments.some((a) => a.doc_id === att.doc_id)) {
          state.attachments.push(att);
        }
      });
      renderAttachmentRow();
      (data.errors || []).forEach((e) => toast(e.filename + '：' + e.error, 'error'));
      if ((data.attachments || []).length) {
        toast('已添加 ' + data.attachments.length + ' 个附件', 'ok');
        els.input.focus();
      }
    } catch (err) {
      toast('上传失败：' + err.message, 'error');
    }
  }

  // ---------------------------------------------------------------------
  // Proactive messages (task reminders / confirmations)
  // ---------------------------------------------------------------------
  const PROACTIVE_KIND_LABELS = {
    reminder: '定时提醒',
    confirm: '待确认',
    retry: '任务提醒',
  };

  async function refreshProactive() {
    if (!state.currentId) return;
    try {
      const data = await api(
        '/api/proactive?unread=1&session_id=' + encodeURIComponent(state.currentId),
      );
      (data.messages || []).forEach((msg) => {
        if (!state.proactiveShown.has(msg.id)) {
          state.proactiveShown.add(msg.id);
          appendProactiveCard(msg);
        }
      });
    } catch (e) { /* ignore polling errors */ }
  }

  function appendProactiveCard(msg) {
    hideEmptyState();
    const inner = ensureInner();
    if (!inner.parentNode) els.messages.appendChild(inner);
    const card = document.createElement('div');
    card.className = 'proactive-card';
    const head = document.createElement('div');
    head.className = 'proactive-head';
    head.textContent = '主动消息 · ' + (PROACTIVE_KIND_LABELS[msg.kind] || msg.kind || '提醒');
    const body = document.createElement('div');
    body.className = 'proactive-body';
    body.textContent = msg.content;
    const actions = document.createElement('div');
    actions.className = 'proactive-actions';
    const remove = () => { if (card.parentNode) card.parentNode.removeChild(card); };
    if (msg.kind === 'confirm' && msg.task_id) {
      const okBtn = document.createElement('button');
      okBtn.type = 'button';
      okBtn.className = 'btn btn-primary proactive-btn';
      okBtn.textContent = '确认执行';
      okBtn.addEventListener('click', async () => {
        try {
          await api('/api/proactive/' + msg.id + '/ack', {
            method: 'POST',
            body: JSON.stringify({ decision: 'confirm' }),
          });
          toast('已确认任务 ' + msg.task_id, 'ok');
          remove();
        } catch (err) { toast('确认失败：' + err.message, 'error'); }
      });
      const noBtn = document.createElement('button');
      noBtn.type = 'button';
      noBtn.className = 'btn proactive-btn';
      noBtn.textContent = '取消任务';
      noBtn.addEventListener('click', async () => {
        try {
          await api('/api/proactive/' + msg.id + '/ack', {
            method: 'POST',
            body: JSON.stringify({ decision: 'decline' }),
          });
          toast('已取消任务', 'ok');
          remove();
        } catch (err) { toast('取消失败：' + err.message, 'error'); }
      });
      actions.appendChild(okBtn);
      actions.appendChild(noBtn);
    } else {
      const readBtn = document.createElement('button');
      readBtn.type = 'button';
      readBtn.className = 'btn btn-primary proactive-btn';
      readBtn.textContent = '知道了';
      readBtn.addEventListener('click', async () => {
        try {
          await api('/api/proactive/' + msg.id + '/read', { method: 'POST' });
          remove();
        } catch (err) { toast('操作失败：' + err.message, 'error'); }
      });
      actions.appendChild(readBtn);
    }
    const muteBtn = document.createElement('button');
    muteBtn.type = 'button';
    muteBtn.className = 'btn proactive-btn';
    muteBtn.textContent = '不再提醒';
    muteBtn.addEventListener('click', async () => {
      const payload = msg.task_id
        ? { kind: 'task', key: String(msg.task_id) }
        : { kind: 'global', key: '' };
      try {
        await api('/api/proactive/mute', { method: 'POST', body: JSON.stringify(payload) });
        await api('/api/proactive/' + msg.id + '/read', { method: 'POST' });
        toast('已停止提醒', 'ok');
        remove();
      } catch (err) { toast('设置失败：' + err.message, 'error'); }
    });
    actions.appendChild(muteBtn);
    card.appendChild(head);
    card.appendChild(body);
    card.appendChild(actions);
    inner.appendChild(card);
    scrollToBottom(true);
  }

  // ---------------------------------------------------------------------
  // Evolution center (proposals / gate / approve / rollback)
  // ---------------------------------------------------------------------
  const EVOLUTION_STATUS_LABELS = {
    proposed: '待评测',
    gate_passed: '通过门禁·待确认',
    gate_failed: '未通过门禁',
    active: '已生效',
    rejected: '已驳回',
    rolled_back: '已回滚',
  };

  async function openEvolutionPanel() {
    els.evolutionModal.hidden = false;
    els.evolutionList.innerHTML = '<div class="memory-empty">加载中…</div>';
    try {
      const [data, dash] = await Promise.all([
        api('/api/evolution/proposals?status=all'),
        api('/api/evolution/dashboard').catch(() => null),
      ]);
      renderEvolutionList(data.proposals || [], data.active || [], dash);
    } catch (err) {
      els.evolutionList.innerHTML = '';
      const msg = document.createElement('div');
      msg.className = 'memory-empty';
      msg.textContent = '加载失败：' + err.message;
      els.evolutionList.appendChild(msg);
    }
  }

  function evolutionAction(pid, action, extra) {
    const body = extra ? JSON.stringify(extra) : undefined;
    return api('/api/evolution/proposals/' + encodeURIComponent(pid) + '/' + action, {
      method: 'POST',
      body: body,
    });
  }

  function renderEvolutionList(proposals, active, dashboard) {
    els.evolutionList.innerHTML = '';
    const info = document.createElement('div');
    info.className = 'evolution-summary';
    let summaryText = '已生效 ' + active.length + ' 条；共 ' + proposals.length + ' 条提案。所有规则/提示词补丁需人工确认后生效。';
    if (dashboard) {
      const p = dashboard.proposals || {};
      const a = dashboard.active || {};
      const o = dashboard.online || {};
      const r = dashboard.rollbacks || {};
      const passRate = p.gate_pass_rate === null || p.gate_pass_rate === undefined
        ? '—' : Math.round(p.gate_pass_rate * 100) + '%';
      summaryText = '提案 ' + (p.total || 0) + ' 条（门禁通过率 ' + passRate + '）' +
        ' · 生效 规则/提示词 ' + (a.rules_and_prompts || 0) +
        ' / 工具 ' + (a.tools || 0) + ' / 技能 ' + (a.skills || 0) +
        ' / 子Agent ' + (a.subagents || 0) +
        ' · 轨迹 ' + ((o.total_traces) || 0) + ' · 反馈纠正率 ' +
        Math.round((o.correction_rate || 0) * 100) + '% · 回滚 ' + (r.total || 0) + ' 次';
    }
    info.textContent = summaryText;
    els.evolutionList.appendChild(info);
    if (!proposals.length) {
      const empty = document.createElement('div');
      empty.className = 'memory-empty';
      empty.textContent = '还没有提案。累计轨迹后点击“立即反思”，或等待每日 18:00 自动反思。';
      els.evolutionList.appendChild(empty);
      return;
    }
    proposals.forEach((p) => {
      const row = document.createElement('div');
      row.className = 'memory-item evolution-item evolution-status-' + (p.status || 'proposed');
      const main = document.createElement('div');
      main.className = 'memory-main';
      const meta = document.createElement('div');
      meta.className = 'memory-meta';
      const kindLabel = { rule: '规则 L1', prompt: '提示词 L2', tool: '工具 L4', skill: '技能 L3', subagent: '子Agent L4' }[p.kind] || p.kind;
      const statusLabel = (p.status === 'active' && p.disabled) ? '已停用' : (EVOLUTION_STATUS_LABELS[p.status] || p.status);
      meta.textContent = '[' + p.id + '] ' + kindLabel +
        ' · ' + statusLabel +
        (p.status === 'active' && !p.disabled && p.kind !== 'tool' && p.kind !== 'skill' ? ' · 灰度 ' + (p.canary_percent || 100) + '%' : '') +
        (p.kind === 'tool' || p.kind === 'skill' ? ' · 沙箱发布' : '') +
        (p.kind === 'subagent' ? ' · 受控注册' : '');
      const title = document.createElement('div');
      title.className = 'memory-content';
      title.textContent = p.title || '';
      const content = document.createElement('pre');
      content.className = 'evolution-content';
      content.textContent = p.content || '';
      main.appendChild(meta);
      main.appendChild(title);
      if (p.rationale) {
        const why = document.createElement('div');
        why.className = 'memory-meta';
        why.textContent = '动机：' + p.rationale;
        main.appendChild(why);
      }
      main.appendChild(content);
      const gate = p.gate;
      if (gate) {
        const gateEl = document.createElement('div');
        gateEl.className = 'memory-meta evolution-gate';
        const b = gate.baseline || {};
        const c = gate.candidate || {};
        if (gate.error) {
          gateEl.textContent = '门禁失败：' + gate.error;
        } else if (c.tests_total !== undefined) {
          gateEl.textContent = '沙箱门禁 ' + (gate.passed ? '通过' : '未通过') +
            ' · 测试 ' + (c.tests_passed || 0) + '/' + (c.tests_total || 0);
        } else if (c.skill_name !== undefined) {
          gateEl.textContent = '技能校验 ' + (gate.passed ? '通过' : '未通过') +
            ' · 附件 ' + (c.files || 0) + ' 个 · ' + (c.chars || 0) + ' 字';
        } else if (c.subagent_name !== undefined) {
          gateEl.textContent = '子Agent 校验 ' + (gate.passed ? '通过' : '未通过') +
            ' · 技能 ' + ((c.skills || []).join('、') || '无') +
            ' · max_iters ' + (c.max_iters || 0) +
            ' · 超时 ' + (c.max_runtime_seconds || 0) + 's';
        } else {
          gateEl.textContent = '门禁 ' + (gate.passed ? '通过' : '未通过') +
            ' · 基线通过率 ' + Number(b.pass_rate || 0).toFixed(2) +
            ' → 候选 ' + Number(c.pass_rate || 0).toFixed(2) +
            ' · 错误 ' + (b.errors || 0) + ' → ' + (c.errors || 0);
        }
        main.appendChild(gateEl);
      }
      row.appendChild(main);

      const actions = document.createElement('div');
      actions.className = 'memory-actions';
      if (p.status === 'gate_passed') {
        const ok = document.createElement('button');
        ok.type = 'button'; ok.className = 'btn btn-primary memory-btn'; ok.textContent = '批准';
        ok.addEventListener('click', async () => {
          try { await evolutionAction(p.id, 'approve', { canary_percent: 100 }); toast('已批准 ' + p.id, 'ok'); openEvolutionPanel(); }
          catch (err) { toast('批准失败：' + err.message, 'error'); }
        });
        const canary = document.createElement('button');
        canary.type = 'button'; canary.className = 'btn memory-btn'; canary.textContent = '灰度10%';
        canary.addEventListener('click', async () => {
          try { await evolutionAction(p.id, 'approve', { canary_percent: 10 }); toast('已灰度启用 ' + p.id, 'ok'); openEvolutionPanel(); }
          catch (err) { toast('启用失败：' + err.message, 'error'); }
        });
        actions.appendChild(ok);
        actions.appendChild(canary);
      }
      if (p.status === 'proposed' || p.status === 'gate_failed') {
        const no = document.createElement('button');
        no.type = 'button'; no.className = 'btn memory-btn'; no.textContent = '驳回';
        no.addEventListener('click', async () => {
          try { await evolutionAction(p.id, 'reject', { reason: 'manual' }); toast('已驳回 ' + p.id, 'ok'); openEvolutionPanel(); }
          catch (err) { toast('驳回失败：' + err.message, 'error'); }
        });
        actions.appendChild(no);
      }
      if (p.status === 'active' && (p.kind === 'tool' || p.kind === 'skill' || p.kind === 'subagent')) {
        const toggle = document.createElement('button');
        toggle.type = 'button'; toggle.className = 'btn memory-btn';
        toggle.textContent = p.disabled ? '启用' : '停用';
        toggle.addEventListener('click', async () => {
          try {
            await api('/api/evolution/proposals/' + encodeURIComponent(p.id) + '/toggle', {
              method: 'POST',
              body: JSON.stringify({ enabled: !!p.disabled }),
            });
            toast((p.disabled ? '已启用 ' : '已停用 ') + p.id, 'ok');
            openEvolutionPanel();
          } catch (err) { toast('操作失败：' + err.message, 'error'); }
        });
        actions.appendChild(toggle);
      }
      if (p.status === 'active') {
        const rb = document.createElement('button');
        rb.type = 'button'; rb.className = 'btn memory-btn'; rb.textContent = '回滚';
        rb.addEventListener('click', async () => {
          try { await evolutionAction(p.id, 'rollback', { reason: 'manual' }); toast('已回滚 ' + p.id, 'ok'); openEvolutionPanel(); }
          catch (err) { toast('回滚失败：' + err.message, 'error'); }
        });
        actions.appendChild(rb);
      }
      row.appendChild(actions);
      els.evolutionList.appendChild(row);
    });
  }

  // ---------------------------------------------------------------------
  // Composer helpers
  // ---------------------------------------------------------------------
  function autoGrow() {
    els.input.style.height = 'auto';
    els.input.style.height = Math.min(els.input.scrollHeight, 180) + 'px';
  }

  function updateSendEnabled() {
    const hasContent = els.input.value.trim().length > 0 || state.attachments.length > 0;
    els.sendBtn.disabled = state.streaming || !hasContent;
  }

  function closeSidebarMobile() {
    els.sidebar.classList.remove('open');
  }

  // ---------------------------------------------------------------------
  // Event binding
  // ---------------------------------------------------------------------
  function bindEvents() {
    els.themeBtn.addEventListener('click', toggleTheme);
    els.menuBtn.addEventListener('click', (ev) => {
      ev.stopPropagation();
      els.sidebar.classList.toggle('open');
    });
    document.addEventListener('click', (ev) => {
      if (els.sidebar.classList.contains('open') && !els.sidebar.contains(ev.target) && ev.target !== els.menuBtn) {
        closeSidebarMobile();
      }
    });

    els.newChatBtn.addEventListener('click', async () => {
      if (state.streaming) {
        toast('请先停止当前生成，再新建会话', 'error');
        return;
      }
      try {
        await createSession();
        closeSidebarMobile();
        await refreshSessionList();
      } catch (err) {
        toast('创建会话失败：' + err.message, 'error');
      }
    });

    els.sendBtn.addEventListener('click', sendMessage);
    els.stopBtn.addEventListener('click', stopGeneration);

    els.input.addEventListener('input', () => { autoGrow(); updateSendEnabled(); });
    els.input.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing && ev.keyCode !== 229) {
        ev.preventDefault();
        if (!els.sendBtn.disabled) sendMessage();
      }
    });
    els.input.addEventListener('paste', (ev) => {
      const files = ev.clipboardData && ev.clipboardData.files;
      if (files && files.length) {
        ev.preventDefault();
        uploadFiles(files);
      }
    });

    els.attachBtn.addEventListener('click', () => {
      if (state.streaming) return;
      els.fileInput.value = '';
      els.fileInput.click();
    });
    els.fileInput.addEventListener('change', () => uploadFiles(els.fileInput.files));

    // Drag & drop anywhere over the main area.
    let dragDepth = 0;
    const hasFiles = (ev) => ev.dataTransfer && Array.prototype.indexOf.call(ev.dataTransfer.types || [], 'Files') !== -1;
    els.messages.parentNode.addEventListener('dragenter', (ev) => {
      if (!hasFiles(ev)) return;
      ev.preventDefault();
      dragDepth += 1;
      els.dropOverlay.hidden = false;
    });
    els.messages.parentNode.addEventListener('dragover', (ev) => {
      if (!hasFiles(ev)) return;
      ev.preventDefault();
      ev.dataTransfer.dropEffect = 'copy';
    });
    els.messages.parentNode.addEventListener('dragleave', (ev) => {
      if (!hasFiles(ev)) return;
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0) els.dropOverlay.hidden = true;
    });
    els.messages.parentNode.addEventListener('drop', (ev) => {
      if (!hasFiles(ev)) return;
      ev.preventDefault();
      dragDepth = 0;
      els.dropOverlay.hidden = true;
      uploadFiles(ev.dataTransfer.files);
    });

    els.evolutionBtn?.addEventListener('click', openEvolutionPanel);
    els.evolutionClose?.addEventListener('click', () => { els.evolutionModal.hidden = true; });
    els.evolutionModal?.addEventListener('click', (ev) => {
      if (ev.target === els.evolutionModal) els.evolutionModal.hidden = true;
    });
    els.evolutionRun?.addEventListener('click', async () => {
      try {
        const resp = await api('/api/evolution/run', { method: 'POST' });
        toast(resp.started ? '已启动反思任务（完成后刷新查看）' : '反思任务已在运行', 'ok');
      } catch (err) { toast('启动失败：' + err.message, 'error'); }
    });
    els.memoryBtn?.addEventListener('click', openMemoryPanel);
    els.memoryClose?.addEventListener('click', () => { els.memoryModal.hidden = true; });
    els.memoryModal?.addEventListener('click', (ev) => {
      if (ev.target === els.memoryModal) els.memoryModal.hidden = true;
    });

    // Example prompt cards.
    document.querySelectorAll('.example-card').forEach((card) => {
      card.addEventListener('click', () => {
        els.input.value = card.dataset.prompt || '';
        autoGrow();
        updateSendEnabled();
        els.input.focus();
      });
    });

    // Poll proactive messages while the page is open.
    setInterval(() => {
      if (!state.streaming) refreshProactive();
    }, 15000);

    // Keep scrolled to bottom on resize.
    window.addEventListener('resize', () => {
      if (isNearBottom()) scrollToBottom(true);
    });
  }

  // ---------------------------------------------------------------------
  // Long-term memory panel
  // ---------------------------------------------------------------------
  async function openMemoryPanel() {
    els.memoryModal.hidden = false;
    els.memoryList.innerHTML = '<div class="memory-empty">加载中…</div>';
    try {
      const data = await api('/api/memory?status=all&limit=200');
      renderMemoryList(data.memories || []);
    } catch (err) {
      els.memoryList.innerHTML = '';
      const msg = document.createElement('div');
      msg.className = 'memory-empty';
      msg.textContent = '加载失败：' + err.message;
      els.memoryList.appendChild(msg);
    }
  }

  function renderMemoryList(items) {
    els.memoryList.innerHTML = '';
    if (!items.length) {
      const empty = document.createElement('div');
      empty.className = 'memory-empty';
      empty.textContent = '还没有长期记忆。对助手说“请记住……”即可开始。';
      els.memoryList.appendChild(empty);
      return;
    }
    items.forEach((item) => {
      const row = document.createElement('div');
      row.className = 'memory-item memory-status-' + (item.status || 'active');
      const main = document.createElement('div');
      main.className = 'memory-main';
      const meta = document.createElement('div');
      meta.className = 'memory-meta';
      meta.textContent = '[' + item.id + '] ' + item.type + ' · ' + item.status +
        ' · 置信度 ' + Number(item.confidence || 0).toFixed(2);
      const content = document.createElement('div');
      content.className = 'memory-content';
      content.textContent = item.content;
      main.appendChild(meta);
      main.appendChild(content);
      row.appendChild(main);
      const actions = document.createElement('div');
      actions.className = 'memory-actions';
      if (item.status === 'candidate') {
        const ok = document.createElement('button');
        ok.className = 'btn btn-primary memory-btn';
        ok.type = 'button';
        ok.textContent = '确认';
        ok.addEventListener('click', async () => {
          try {
            await api('/api/memory/' + encodeURIComponent(item.id) + '/confirm', { method: 'POST' });
            toast('已确认记忆 ' + item.id, 'success');
            openMemoryPanel();
          } catch (err) { toast('确认失败：' + err.message, 'error'); }
        });
        actions.appendChild(ok);
      }
      if (item.status !== 'deleted') {
        const del = document.createElement('button');
        del.className = 'btn memory-btn';
        del.type = 'button';
        del.textContent = '删除';
        del.addEventListener('click', async () => {
          try {
            await api('/api/memory/' + encodeURIComponent(item.id), { method: 'DELETE' });
            toast('已删除记忆 ' + item.id, 'success');
            openMemoryPanel();
          } catch (err) { toast('删除失败：' + err.message, 'error'); }
        });
        actions.appendChild(del);
      }
      row.appendChild(actions);
      els.memoryList.appendChild(row);
    });
  }

  // ---------------------------------------------------------------------
  // Boot
  // ---------------------------------------------------------------------
  async function init() {
    initTheme();
    bindEvents();
    updateSendEnabled();
    await loadHealth();

    try {
      const data = await api('/api/sessions');
      state.sessions = data.sessions || [];
    } catch (err) {
      state.sessions = [];
      toast('无法连接后端：' + err.message, 'error');
    }
    renderSessionList();

    let preferred = null;
    try { preferred = localStorage.getItem('hsl-session'); } catch (e) { /* ignore */ }
    if (preferred && state.sessions.some((s) => s.id === preferred)) {
      await loadSession(preferred);
    } else if (state.sessions.length) {
      await loadSession(state.sessions[0].id);
    } else {
      try {
        await createSession();
      } catch (err) {
        toast('创建会话失败：' + err.message, 'error');
        els.emptyState.hidden = false;
        els.messages.appendChild(els.emptyState);
      }
    }
  }

  init();
})();
