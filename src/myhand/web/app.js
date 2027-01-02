const params = new URLSearchParams(location.search);
const token = params.get('token') || '';
let sessionId = '';
let source = null;
let running = false;
let queued = [];
const ui = {};

const $ = (id) => document.getElementById(id);
const livePanel = $('live-panel');
const liveEl = $('live');
const liveTitle = $('live-title');
const liveThinkPanel = $('live-thinking');
const liveThinkEl = $('live-thinking-body');
let retryTimer = null;
let lastError = null;

function withToken(path) {
  const sep = path.includes('?') ? '&' : '?';
  return `${path}${sep}token=${encodeURIComponent(token)}`;
}
window.myhandWithToken = withToken;

async function api(path, method = 'GET', body = null, query = null) {
  let target = withToken(path);
  if (query) {
    const extra = new URLSearchParams(query).toString();
    target += (target.includes('?') ? '&' : '?') + extra;
  }
  const options = { method, headers: {} };
  if (body !== null) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  const resp = await fetch(target, options);
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    const err = new Error(data.error || `HTTP ${resp.status}`);
    err.code = data.code;
    throw err;
  }
  return data;
}
window.myhandApi = api;

async function ensureTrust(err) {
  if (err.code !== 'needs_trust') return false;
  const trusted = await new Promise((resolve) => {
    const wb = ui.wb;
    if (!wb) { resolve(window.confirm('信任此目录并加载其中的 AGENTS.md？\n（无论是否信任，命令都以你的权限运行，没有沙箱）')); return; }
    wb.openOverlay('目录信任', (body) => {
      body.appendChild(el('p', '', '信任此目录并加载其中的 AGENTS.md？'));
      body.appendChild(el('p', 'wb-muted', '无论是否信任，命令都以你的权限运行，没有沙箱。'));
      const actions = el('div', 'wb-setup-actions');
      const no = el('button', 'btn btn-subtle', '不信任'); no.type = 'button';
      const yes = el('button', 'btn btn-primary', '信任'); yes.type = 'button';
      no.onclick = () => { wb.overlayLocked = false; wb.closeOverlay(); resolve(false); };
      yes.onclick = () => { wb.overlayLocked = false; wb.closeOverlay(); resolve(true); };
      actions.appendChild(no); actions.appendChild(yes);
      body.appendChild(actions);
    });
    const head = wb.overlay && wb.overlay.querySelector('.wb-dialog-head');
    const close = head && head.querySelector('button');
    if (close) close.remove();
    wb.overlay.onmousedown = null;
    wb.overlayLocked = true;
  });
  await api('/api/trust', 'POST', { trusted });
  return true;
}

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}

function scrollBottom(force = false) {
  const box = $('messages');
  if (force || box.scrollHeight - box.scrollTop - box.clientHeight < 140) {
    box.scrollTop = box.scrollHeight;
  }
}

function removeEmptyState() {
  const empty = $('messages').querySelector('.empty-state');
  if (empty) empty.remove();
}

function showEmptyState() {
  const box = $('messages');
  box.textContent = '';
  const wrap = el('div', 'empty-state');
  wrap.appendChild(el('div', 'empty-mark', 'M'));
  wrap.appendChild(el('h1', '', '今天想构建什么？'));
  wrap.appendChild(el('p', '', 'MyHand 只有一个 bash 工具，会自己读写上下文，并把每一步展示在这里。'));
  const suggestions = el('div', 'suggestions');
  for (const text of ['列出当前目录文件', '查看 git status', '解释一下项目结构']) {
    const btn = el('button', 'suggestion', text);
    btn.type = 'button';
    btn.onclick = () => { $('prompt').value = text; $('prompt').focus(); };
    suggestions.appendChild(btn);
  }
  wrap.appendChild(suggestions);
  box.appendChild(wrap);
}

function appendMessage(node) {
  const box = $('messages');
  // Keep the live card last so newly appended messages never appear below it.
  if (livePanel && livePanel.parentNode === box) box.insertBefore(node, livePanel);
  else box.appendChild(node);
  return node;
}

function appendPendingUser(text) {
  const box = $('messages');
  removeEmptyState();
  const node = el('div', 'msg user pending');
  node.dataset.pending = '1';
  node.appendChild(el('div', 'role', '你'));
  const body = el('div', 'body md');
  body.innerHTML = MyHandMarkdown.renderMarkdown(text);
  appendMessage(node);
  scrollBottom(true);
  return node;
}

function addNotice(text) {
  removeEmptyState();
  appendMessage(el('div', 'msg notice', text));
  scrollBottom();
}

function addErrorBanner(status, reply) {
  removeEmptyState();
  const box = el('div', 'msg error-banner');
  box.appendChild(el('div', 'error-title', `本轮执行中断（${status || 'error'}）`));
  box.appendChild(el('div', 'error-detail', reply || '模型请求失败'));
  const actions = el('div', 'error-actions');
  const btn = el('button', 'btn btn-primary', '重试本轮');
  btn.type = 'button';
  btn.onclick = () => {
    lastError = null;
    box.remove();
    const text = ui.lastUserMsg && typeof ui.lastUserMsg.item.content === 'string'
      ? ui.lastUserMsg.item.content : '';
    if (text) submitTask(text);
  };
  actions.appendChild(btn);
  box.appendChild(actions);
  appendMessage(box);
  scrollBottom();
}

function stopRetryTimer() {
  if (retryTimer !== null) {
    clearInterval(retryTimer);
    retryTimer = null;
  }
}

function clearErrorBanners() {
  for (const node of document.querySelectorAll('.msg.error-banner')) node.remove();
}

function setRunning(value) {
  running = value;
  const badge = $('status');
  badge.querySelector('.label').textContent = value ? '运行中' : '就绪';
  badge.classList.toggle('running', value);
  $('send').disabled = value;
  $('interrupt').disabled = !value;
}

function clearLiveThinking() {
  if (!liveThinkPanel) return;
  liveThinkPanel.hidden = true;
  liveThinkEl.textContent = '';
  const summary = liveThinkPanel.querySelector('summary');
  if (summary) summary.textContent = '思考过程';
}

function clearLive() {
  stopRetryTimer();
  if (!livePanel) return;
  liveEl.textContent = '';
  clearLiveThinking();
  livePanel.classList.remove('active');
}

function resetLive(title) {
  stopRetryTimer();
  if (!livePanel) return;
  liveEl.textContent = '';
  clearLiveThinking();
  liveTitle.textContent = title || '正在输出…';
  livePanel.classList.add('active');
}

function showLive(title) {
  if (!livePanel) return;
  if (title) liveTitle.textContent = title;
  livePanel.classList.add('active');
}

function appendLive(text) {
  if (!livePanel) return;
  liveEl.textContent += text;
  liveEl.scrollTop = liveEl.scrollHeight;
}

function appendLiveThinking(delta) {
  if (!livePanel || !liveThinkPanel || !delta) return;
  showLive('正在思考…');
  liveThinkPanel.hidden = false;
  liveThinkPanel.open = true;
  const next = liveThinkEl.textContent + delta;
  liveThinkEl.textContent = next.length > 20000 ? next.slice(-20000) : next;
  const summary = liveThinkPanel.querySelector('summary');
  if (summary) summary.textContent = `思考过程 · ${liveThinkEl.textContent.length} 字`;
  liveThinkEl.scrollTop = liveThinkEl.scrollHeight;
}

function toolCallInfo(call) {
  // Canonical transcript items store {id, name, arguments: object}; OpenAI wire
  // responses use {id, function: {name, arguments: JSON string}}. Support both.
  const fn = call.function || call;
  let args = {};
  if (typeof fn.arguments === 'string') {
    try {
      args = fn.arguments ? JSON.parse(fn.arguments) : {};
    } catch (_err) {
      args = {};
    }
  } else if (fn.arguments && typeof fn.arguments === 'object') {
    args = fn.arguments;
  }
  return { name: fn.name || call.name || 'bash', command: args.command || '', args };
}

function toolResultsById(items) {
  const results = {};
  for (const item of items) {
    if (item.role === 'tool' && item.tool_call_id) {
      results[item.tool_call_id] = item.content == null ? '' : String(item.content);
    }
  }
  return results;
}

function renderMeter(meta) {
  const parts = [
    `turn ${meta.turn || 0}`,
    `~${meta.input_tokens || 0} in / ${meta.output_tokens || 0} out`,
  ];
  if (meta.cost_usd) parts.push(`$${Number(meta.cost_usd).toFixed(2)}`);
  if (ui.maxCost != null) parts.push(`max $${Number(ui.maxCost).toFixed(2)}`);
  parts.push(`${Number(meta.elapsed_s || 0).toFixed(1)}s`);
  parts.push(`edits ${meta.transcript_edits || 0}`);
  $('meter').textContent = '';
  for (const part of parts) {
    $('meter').appendChild(el('span', '', part));
  }
}

function renderState(state) {
  const container = $('messages');
  container.textContent = '';
  const items = state.items || [];
  if (!items.length) showEmptyState();

  const results = toolResultsById(items);
  const pairedResults = new Set();
  const isHumanInput = (item) => item.role === 'user'
    && (item.origin === 'user' || (item.origin === undefined && typeof item.content === 'string'));
  // Codex-style rewind: map each genuine user message to the turn that processed it,
  // so "回退到这条消息之前" can cut the transcript right before the selected prompt.
  const turnAfter = new Map();
  let pendingUser = [];
  for (let i = 0; i < items.length; i++) {
    const it = items[i];
    if (it.role === 'harness') {
      const m = /^\[harness\] turn (\d+)/.exec(String(it.content || ''));
      if (m) {
        for (const idx of pendingUser) turnAfter.set(idx, Number(m[1]));
        pendingUser = [];
      }
    } else if (it.role === 'user' && isHumanInput(it)) {
      pendingUser.push(i);
    }
  }
  const appendThumbs = (box, item) => {
    const inlineImages = window.myhandContentImages(item.content);
    if (!(item.images && item.images.length) && !inlineImages.length) return;
    const thumbs = el('div', 'thumbs');
    for (const image of item.images || []) {
      if (!image.blob) continue;
      const img = document.createElement('img');
      img.className = 'thumb';
      img.alt = image.mime || 'image';
      img.src = withToken(
        `/api/blob?session=${encodeURIComponent(sessionId)}&blob=${encodeURIComponent(image.blob)}`
      );
      thumbs.appendChild(img);
    }
    for (const image of inlineImages) {
      const img = document.createElement('img');
      img.className = 'thumb';
      img.alt = image.mime || 'image';
      img.src = image.url;
      thumbs.appendChild(img);
    }
    box.appendChild(thumbs);
  };
  items.forEach((item, index) => {
    const role = item.role || 'unknown';
    const content = role === 'user' || role === 'assistant'
      ? window.myhandDisplayContent(item.content)
      : item.content == null ? '' : String(item.content);
    if (role === 'user' && !isHumanInput(item)) {
      // The model wrote this "user" item into transcript.json itself (e.g. a preview image):
      // render it on the model side instead of pretending the person typed it.
      const box = el('div', 'msg injected');
      box.dataset.index = String(index);
      box.appendChild(el('div', 'role', '模型写入'));
      const body = el('div', 'body md');
      body.innerHTML = MyHandMarkdown.renderMarkdown(content);
      box.appendChild(body);
      appendThumbs(box, item);
      container.appendChild(box);
    } else if (role === 'user' || role === 'assistant') {
      const box = el('div', `msg ${role}`);
      box.dataset.index = String(index);
      box.appendChild(el('div', 'role', role === 'user' ? '你' : '模型'));
      if (role === 'assistant' && item.thinking) {
        const thought = String(item.thinking).trim();
        const think = el('details', 'thinking');
        think.appendChild(el('summary', '', `思考过程 · ${thought.length} 字`));
        const thinkBody = el('div', 'thinking-body md');
        thinkBody.innerHTML = MyHandMarkdown.renderMarkdown(thought);
        think.appendChild(thinkBody);
        box.appendChild(think);
      }
      const body = el('div', 'body md');
      body.innerHTML = MyHandMarkdown.renderMarkdown(content);
      box.appendChild(body);
      appendThumbs(box, item);
      if (role === 'user') {
        const turn = turnAfter.get(index);
        if (turn !== undefined && !state.running) {
          const btn = el('button', 'msg-rewind');
          btn.type = 'button';
          btn.title = '回退到此消息之前：移除该消息及其后的对话，原提示词填回输入框';
          btn.setAttribute('aria-label', '回退到此消息之前');
          btn.appendChild(window.MyHandIcons.ui('rewind', 'ui-i-sm'));
          btn.onclick = (e) => {
            e.stopPropagation();
            showRewindMenu(btn, item, turn);
          };
          box.appendChild(btn);
          ui.lastUserMsg = { item, turn };
        }
      }
      for (const call of item.tool_calls || []) {
        const id = call.id || '';
        const info = toolCallInfo(call);
        const output = results[id];
        if (id) pairedResults.add(id);
        const block = el('details', 'tool-pair');
        block.open = true;
        const label = info.command
          ? `$ ${info.command.split('\n')[0].slice(0, 120)}`
          : `工具调用 ${info.name}`;
        block.appendChild(el('summary', '', label));
        const cmdSection = el('div', 'tool-pair-section');
        cmdSection.appendChild(el('div', 'tool-pair-label', '命令'));
        cmdSection.appendChild(el('pre', '', info.command || JSON.stringify(info.args, null, 2)));
        block.appendChild(cmdSection);
        if (output !== undefined) {
          const outSection = el('div', 'tool-pair-section');
          outSection.appendChild(el('div', 'tool-pair-label', '输出'));
          outSection.appendChild(el('pre', '', output));
          block.appendChild(outSection);
        } else {
          block.appendChild(el('div', 'tool-pair-label', '等待输出…'));
        }
        box.appendChild(block);
      }
      container.appendChild(box);
    } else if (role === 'tool') {
      if (pairedResults.has(item.tool_call_id)) return;
      const details = el('details', 'msg tool');
      details.appendChild(el('summary', '', '工具输出'));
      details.appendChild(el('pre', '', content));
      container.appendChild(details);
    } else if (role === 'harness') {
      container.appendChild(el('div', 'msg harness', content));
    }
  });

  const meta = state.meta || {};
  ui.lastMeta = meta;
  renderMeter(meta);
  if (ui.timeline) ui.timeline.update(items, false);
  setRunning(Boolean(state.running));
  if (lastError) addErrorBanner(lastError.status, lastError.reply);
  if (livePanel) container.appendChild(livePanel);
  if (items.length) scrollBottom(true);
  else container.scrollTop = 0;
}

function handleEvent(event) {
  const type = event.type;
  const data = event.data || {};
  if (type === 'snapshot') {
    // The opening SSE event and manual refreshes carry the full state; the agent's
    // post-turn "snapshot" notification only carries {turn}, so never render it as state.
    if (Array.isArray(data.items)) {
      clearLive();
      renderState(data);
    }
  } else if (type === 'state') {
    renderState(data);
  } else if (type === 'thinking') {
    stopRetryTimer();
    appendLiveThinking(data.delta || '');
    scrollBottom();
  } else if (type === 'text') {
    stopRetryTimer();
    showLive('正在输出…');
    appendLive(data.delta || '');
    scrollBottom();
  } else if (type === 'retry') {
    // Discard the half-written text from the failed attempt so the retry is not duplicated.
    resetLive('重试中…');
    const attempt = Number(data.attempt) || 0;
    const max = Number(data.max) || 0;
    const wait = Math.max(0, Number(data.wait_s) || 0);
    const progress = max ? `第 ${attempt}/${max} 次尝试` : (attempt ? `第 ${attempt} 次尝试` : '重试中');
    const reason = String(data.reason || '流式请求中断').slice(0, 300);
    liveTitle.textContent = `${progress} · 等待重试 ${Math.ceil(wait)}s`;
    appendLive(`上游模型请求中断：${reason}\n`);
    const started = Date.now();
    retryTimer = setInterval(() => {
      const spent = Math.floor((Date.now() - started) / 1000);
      const left = Math.max(0, Math.ceil(wait - (Date.now() - started) / 1000));
      liveTitle.textContent = left > 0
        ? `${progress} · 等待重试 ${left}s（已用时 ${spent}s）`
        : `${progress} · 正在重新连接模型…`;
    }, 1000);
  } else if (type === 'tool_start') {
    stopRetryTimer();
    showLive('正在执行命令');
    appendLive(`${liveEl.textContent && !liveEl.textContent.endsWith('\n') ? '\n' : ''}$ ${data.command}\n`);
    scrollBottom();
  } else if (type === 'turn') {
    stopRetryTimer();
    // Only reset the live output when another step follows; for the final answer keep the
    // streamed text on screen until the finalized messages are rendered.
    if (data.continues === false) showLive('正在输出…');
    else resetLive('正在思考…');
    api(`/api/state?session=${encodeURIComponent(sessionId)}`).then(renderState).catch(console.error);
  } else if (type === 'finished') {
    stopRetryTimer();
    lastError = data.status === 'error' ? { status: data.status, reply: data.reply } : null;
    if (data.status && data.status !== 'done' && data.status !== 'error') {
      addNotice(`结束：${data.status} ${data.reply || ''}`);
    }
    setRunning(false);
    let nextTask = null;
    if (data.status === 'done' && queued.length) {
      nextTask = queued.shift();
    } else if (data.status !== 'done' && queued.length) {
      $('prompt').value = [queued.join('\n'), $('prompt').value].filter(Boolean).join('\n');
      queued = [];
    }
    // Keep the live card visible until the final messages are rendered, so the output
    // does not disappear for a frame between the finished event and the state refresh.
    api(`/api/state?session=${encodeURIComponent(sessionId)}`).then((state) => {
      clearLive();
      renderState(state);
      if (ui.wb) ui.wb.refreshSidebar();
      if (ui.panels) ui.panels.draw();
      if (ui.suggestions) ui.suggestions.refresh(sessionId, state.meta?.turn || 0);
      if (nextTask) submitTask(nextTask);
    }).catch((err) => {
      clearLive();
      console.error(err);
    });
  } else if (type === 'questions') {
    if (ui.wb) ui.wb.showQuestions();
  } else if (type === 'model_switch') {
    addNotice(`已切换模型：${data.provider_after} / ${data.model_after}${data.cleared ? `（清理 ${data.cleared} 条推理字段）` : ''}`);
  } else if (['repair', 'rollback', 'crash_recovery', 'compaction'].includes(type)) {
    addNotice(`[harness] ${type}: ${JSON.stringify(data)}`);
  }
}

async function refreshModel() {
  const info = await api(`/api/model?session=${encodeURIComponent(sessionId)}`);
  $('model-name').textContent = info.model || '选择模型';
  $('model-picker').title = `当前模型：${info.provider} / ${info.model || '未设置'}\n点击切换（或输入 /model）`;
  return info;
}

async function switchModel(model, provider = '') {
  if (running) { addNotice('任务运行中，请等待结束后再切换模型'); return; }
  try {
    await api('/api/model', 'POST', {
      session: sessionId,
      model,
      ...(provider ? { provider } : {}),
    });
    renderState(await api(`/api/state?session=${encodeURIComponent(sessionId)}`));
    await refreshModel();
  } catch (err) {
    addNotice(`切换模型失败：${err.message}`);
  }
}

async function openModelPicker() {
  let info;
  try { info = await refreshModel(); }
  catch (err) { addNotice(`读取模型失败：${err.message}`); return; }
  const wb = ui.wb;
  if (!wb) return;
  wb.openOverlay('选择模型', (body) => {
    body.appendChild(el('div', 'model-picker-meta',
      `${info.provider} · ${info.base_url || '默认服务'} · 切换仅对当前会话生效`));
    const list = el('div', 'model-picker-list');
    for (const name of info.models || (info.model ? [info.model] : [])) {
      const active = name === info.model;
      const btn = el('button', 'model-option' + (active ? ' active' : ''));
      btn.type = 'button';
      btn.appendChild(el('span', '', name));
      const mark = el('span', 'model-check');
      if (active) mark.append(window.MyHandIcons.ui('check', 'ui-i-sm'), document.createTextNode('当前'));
      btn.appendChild(mark);
      btn.onclick = async () => {
        wb.closeOverlay();
        if (!active) await switchModel(name);
      };
      list.appendChild(btn);
    }
    body.appendChild(list);

    const custom = el('div', 'model-picker-custom');
    const input = el('input'); input.type = 'text'; input.placeholder = '其他模型名…';
    const prov = el('select');
    for (const p of info.providers || ['chat', 'anthropic']) {
      const opt = el('option', '', p); opt.value = p;
      if (p === info.provider) opt.selected = true;
      prov.appendChild(opt);
    }
    const use = el('button', 'btn btn-subtle', '使用'); use.type = 'button';
    use.onclick = async () => {
      const name = input.value.trim();
      if (!name) { input.focus(); return; }
      wb.closeOverlay();
      await switchModel(name, prov.value === info.provider ? '' : prov.value);
    };
    input.onkeydown = (e) => { if (e.key === 'Enter') use.click(); };
    custom.append(input, prov, use);
    body.appendChild(custom);

    const footer = el('div', 'model-picker-footer');
    footer.appendChild(el('span', '', '/model 打开选择器 · 运行中不可切换'));
    const settings = el('button', '', '修改服务与密钥…'); settings.type = 'button';
    settings.onclick = () => { wb.closeOverlay(); wb.openSettings('models'); };
    footer.appendChild(settings);
    body.appendChild(footer);
  });
}
$('model-picker').onclick = () => openModelPicker();

function connect(id) {
  if (source) source.close();
  lastError = null;
  sessionId = id;
  if (ui.wb) ui.wb.sid = id;
  if (ui.panels) ui.panels.draw();
  refreshModel().catch(console.error);
  source = new EventSource(withToken(`/events?session=${encodeURIComponent(id)}`));
  source.onmessage = (e) => {
    try {
      handleEvent(JSON.parse(e.data));
    } catch (err) {
      console.error(err);
    }
  };
}

async function refreshSessions(preferred, forceOpen = false) {
  const data = await api('/api/sessions');
  const sessions = data.sessions || [];
  const byId = new Map(sessions.map((s) => [s.id, s]));
  const select = $('session');
  select.textContent = '';
  const openGroup = el('optgroup');
  openGroup.label = '当前打开';
  const historyGroup = el('optgroup');
  historyGroup.label = '历史会话（点击继续）';
  for (const s of sessions) {
    const label = s.title || s.meta?.title || window.MyHandI18n.t('new.chat');
    const opt = el('option', '', s.open ? label : `${label} · turn ${s.turn || 0}`);
    opt.value = s.id;
    (s.open ? openGroup : historyGroup).appendChild(opt);
  }
  if (openGroup.children.length) select.appendChild(openGroup);
  if (historyGroup.children.length) select.appendChild(historyGroup);

  const target = preferred || select.value || (sessions[0] && sessions[0].id);
  if (!target) return;
  const info = byId.get(target);
  if (forceOpen || (info && !info.open)) {
    await api('/api/sessions', 'POST', { sid: target });
    await refreshSessions(target);
    return;
  }
  select.value = target;
  connect(target);
  if (ui.wb) ui.wb.refreshSidebar().catch(console.error);
  if (ui.suggestions) {
    api(`/api/state?session=${encodeURIComponent(target)}`)
      .then((s) => ui.suggestions.refresh(target, s.meta?.turn || 0)).catch(console.error);
  }
}

async function submitTask(override) {
  const text = String(typeof override === 'string' ? override : $('prompt').value).trim();
  if (!text) return;
  if (text === '/model' || text.startsWith('/model ')) {
    $('prompt').value = '';
    const arg = text.slice('/model'.length).trim();
    if (arg) await switchModel(arg);
    else await openModelPicker();
    return;
  }
  if (running) {
    $('steer').value = text;
    await $('steer-send').onclick();
    return;
  }
  $('prompt').value = '';
  lastError = null;
  clearErrorBanners();
  const pending = appendPendingUser(text);
  resetLive('正在思考…');
  setRunning(true);
  try {
    await api('/api/send', 'POST', { session: sessionId, text });
  } catch (err) {
    setRunning(false);
    clearLive();
    pending.remove();
    addNotice(`发送失败：${err.message}`);
  }
}

$('send').onclick = () => submitTask();

async function uploadImages(files) {
  for (const file of Array.from(files || [])) {
    try {
      if (file.size > 4000000) throw new Error('图片超过 4 MB');
      const data = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result).split(',')[1] || '');
        reader.onerror = () => reject(new Error('读取图片失败'));
        reader.readAsDataURL(file);
      });
      const caption = $('prompt').value.trim();
      $('prompt').value = '';
      await api('/api/image', 'POST', {
        session: sessionId,
        data,
        mime: file.type,
        text: caption || `[image: ${file.name}]`,
      });
    } catch (err) {
      addNotice(`图片上传失败：${err.message}`);
    }
  }
  refreshSessions(sessionId).catch((err) => addNotice(`刷新失败：${err.message}`));
}

$('image-btn').onclick = () => $('image-file').click();
$('image-file').onchange = (e) => {
  uploadImages(e.target.files);
  e.target.value = '';
};

$('prompt').addEventListener('keydown', (e) => {
  if (ui.wb && ui.wb.completionKey(e)) return;
  if (e.key === 'Tab' || e.key === 'ArrowRight') {
    if (ui.suggestions && ui.suggestions.accept()) { e.preventDefault(); return; }
  }
  if (e.key === 'Escape') {
    if (ui.suggestions) ui.suggestions.hide();
    return;
  }
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault();
    const text = $('prompt').value.trim();
    if (running && (e.ctrlKey || e.metaKey)) {
      if (text) { queued.push(text); $('prompt').value = ''; }
      return;
    }
    $('prompt').value = '';
    if (ui.suggestions) ui.suggestions.hide();
    submitTask(text || undefined);
  }
});

document.addEventListener('click', (e) => {
  const link = e.target.closest('.md a[href^="/"]');
  if (!link || !ui.panels) return;
  e.preventDefault();
  ui.panels.openPreview(decodeURIComponent(link.getAttribute('href').split('?')[0]));
});

document.addEventListener('scroll', (e) => {
  const box = $('messages');
  if (ui.timeline && e.target === box) {
    ui.timeline.markBottom(box.scrollHeight - box.scrollTop - box.clientHeight < 140);
  }
}, true);

$('interrupt').onclick = async () => {
  try {
    await api('/api/interrupt', 'POST', { session: sessionId });
  } catch (err) {
    addNotice(`停止失败：${err.message}`);
  }
};

$('steer-send').onclick = async () => {
  const text = $('steer').value.trim();
  if (!text) return;
  $('steer').value = '';
  try {
    await api('/api/steer', 'POST', { session: sessionId, text });
  } catch (err) {
    addNotice(`插话失败：${err.message}`);
  }
};

let rewindMenuOff = null;

function closeRewindMenu() {
  document.querySelectorAll('.rewind-menu').forEach((m) => m.remove());
  if (rewindMenuOff) {
    document.removeEventListener('mousedown', rewindMenuOff, true);
    rewindMenuOff = null;
  }
}

async function showRewindMenu(anchor, item, turn) {
  closeRewindMenu();
  if (running) return;
  const menu = el('div', 'ctx-menu rewind-menu');
  menu.appendChild(el('div', 'rewind-menu-head', `回退到这条消息之前（第 ${turn} 轮）？`));
  const conv = el('button', '');
  conv.type = 'button';
  conv.appendChild(window.MyHandIcons.ui('rewind', 'ui-i-sm'));
  conv.appendChild(el('span', '', '仅回退对话（文件改动保留）'));
  conv.onclick = () => { closeRewindMenu(); performRewind(item, turn, false); };
  const both = el('button', '');
  both.type = 'button';
  both.appendChild(window.MyHandIcons.ui('refresh', 'ui-i-sm'));
  both.appendChild(el('span', '', '对话与修改文件一起回退'));
  both.onclick = () => { closeRewindMenu(); performRewind(item, turn, true); };
  menu.appendChild(conv);
  menu.appendChild(both);
  const note = el('div', 'rewind-menu-note', '原提示词将填回输入框，可修改后重发');
  menu.appendChild(note);
  document.body.appendChild(menu);
  const r = anchor.getBoundingClientRect();
  const mw = menu.offsetWidth;
  const mh = menu.offsetHeight;
  let top = r.bottom + 6;
  if (r.bottom + mh + 10 > window.innerHeight) top = r.top - mh - 6;
  menu.style.left = `${Math.max(10, Math.min(r.left, window.innerWidth - mw - 10))}px`;
  menu.style.top = `${Math.max(10, Math.min(top, window.innerHeight - mh - 10))}px`;
  rewindMenuOff = (e) => {
    if (!menu.contains(e.target)) closeRewindMenu();
  };
  setTimeout(() => document.addEventListener('mousedown', rewindMenuOff, true), 0);
  // Tell the person what the "both" option would restore before they pick it.
  try {
    const preview = await api(
      `/api/sessions/${encodeURIComponent(sessionId)}/rewind-preview?n=${turn - 1}`
    );
    if (!menu.isConnected) return;
    if (preview && preview.entries > 0) {
      note.textContent = `将同时从文件快照恢复 ${preview.entries} 处改动；原提示词将填回输入框`;
    } else {
      both.disabled = true;
      both.title = '所选回退点之后没有文件改动记录';
      note.textContent = '该回退点之后没有文件改动记录；原提示词将填回输入框';
    }
  } catch (_err) {
    if (!menu.isConnected) return;
    both.disabled = true;
    both.title = '文件快照不可用';
  }
}

async function performRewind(item, turn, both) {
  try {
    const res = await api('/api/rewind', 'POST', { session: sessionId, turn, what: both ? 'both' : 'conversation', before: true });
    renderState(await api(`/api/state?session=${encodeURIComponent(sessionId)}`));
    const scope = `从这条消息起移除了 ${res.removed} 条对话记录`;
    addNotice(both
      ? `已回退：${scope}；文件已恢复到${turn - 1 > 0 ? `第 ${turn - 1} 轮` : '任务开始前'}的快照`
      : `已回退：${scope}；文件改动保持不变`);
    $('prompt').value = window.myhandDisplayContent(item.content);
    $('prompt').focus();
  } catch (err) {
    addNotice(`回退失败：${err.message}`);
  }
}

// Codex double-Escape: with an empty composer, press Esc twice to rewind to a previous prompt.
let lastEscapeAt = 0;
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') {
    lastEscapeAt = 0;
    return;
  }
  if (running || (ui.wb && (ui.wb.overlay || (ui.wb.pop && !ui.wb.pop.hidden)))) return;
  const now = Date.now();
  if ($('prompt').value.trim()) {
    lastEscapeAt = now;
    return;
  }
  if (now - lastEscapeAt < 700 && ui.lastUserMsg) {
    lastEscapeAt = 0;
    showRewindMenu($('prompt'), ui.lastUserMsg.item, ui.lastUserMsg.turn);
  } else {
    lastEscapeAt = now;
  }
});

$('new-session').onclick = async () => {
  try {
    const s = await api('/api/sessions', 'POST', {});
    await refreshSessions(s.id);
  } catch (err) {
    if (await ensureTrust(err)) {
      try {
        const s = await api('/api/sessions', 'POST', {});
        await refreshSessions(s.id);
      } catch (retryErr) {
        addNotice(`新建失败：${retryErr.message}`);
      }
      return;
    }
    addNotice(`新建失败：${err.message}`);
  }
};

$('session').onchange = (e) => refreshSessions(e.target.value, true).catch((err) => addNotice(`打开失败：${err.message}`));

function applyTheme(theme, persist = true) {
  document.documentElement.dataset.theme = theme;
  $('theme-toggle').replaceChildren(window.MyHandIcons.ui(theme === 'dark' ? 'sun' : 'moon'));
  if (persist) try { localStorage.setItem('myhand-theme', theme); } catch (_err) { /* ignore */ }
}

$('theme-toggle').onclick = () => {
  const current = document.documentElement.dataset.theme || 'light';
  applyTheme(current === 'dark' ? 'light' : 'dark');
};

(() => {
  let saved = null;
  try { saved = localStorage.getItem('myhand-theme'); } catch (_err) { saved = null; }
  if (saved === 'dark' || saved === 'light') { applyTheme(saved, false); return; }
  const prefersDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
  applyTheme(prefersDark ? 'dark' : 'light', false);
})();

function initWorkbench() {
  window.MyHandComposer = {
    sessionId: () => sessionId,
    refreshSessions: () => refreshSessions(),
  };
  window.MyHandState.init(api);

  const timeline = new window.MyHandTimeline($('timeline'), (index) => {
    const target = index < 0 ? $('messages') : $('messages').querySelector(`.msg[data-index="${index}"]`);
    if (target) target.scrollIntoView({ behavior: 'smooth', block: 'start' });
    else $('messages').scrollTop = $('messages').scrollHeight;
  });
  timeline.mount();
  ui.timeline = timeline;

  const suggestions = new window.MyHandSuggestions(api, $('prompt'), (msg) => addNotice(msg));
  suggestions.mount($('prompt').parentElement);
  ui.suggestions = suggestions;

  const panels = new window.MyHandPanels(api, (msg) => addNotice(msg));
  panels.mount(document.querySelector('.app'));
  ui.panels = panels;

  const wb = new window.MyHandWorkbench({
    api, panels, timeline, suggestions, prompt: $('prompt'),
    toast: (msg) => addNotice(msg),
    onSession: (sid) => refreshSessions(sid, Boolean(sid)).catch((err) => addNotice(`打开失败：${err.message}`)),
    onSend: (text) => submitTask(text),
  });
  wb.mount();
  ui.wb = wb;

  window.myhandSetMaxCost = (value) => { ui.maxCost = value; if (ui.lastMeta) renderMeter(ui.lastMeta); };
  api('/api/config').then((cfg) => {
    if (!cfg.ready) ui.wb.openSetupWizard(cfg, () => {
      refreshSessions().catch((err) => addNotice(`连接失败：${err.message}`));
    });
  }).catch(console.error);
  api('/api/workbench/settings').then((s) => {
    if (s.theme && s.theme !== 'auto') applyTheme(s.theme);
    suggestions.setEnabled(Boolean(s.next_question));
    window.myhandSetMaxCost(s.max_cost_usd);
  }).catch(console.error);

  if (window.myhandDesktop && window.myhandDesktop.onCommand) {
    window.myhandDesktop.onCommand((cmd) => {
      if (cmd === 'settings') ui.wb.openSettings('models');
    });
  }

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && running && !ui.wb.overlay && !ui.wb.pop) {
      $('interrupt').onclick();
    }
  });
}

initWorkbench();
refreshSessions().catch((err) => addNotice(`连接失败：${err.message}`));
