const params = new URLSearchParams(location.search);
const token = params.get('token') || '';
let sessionId = '';
let source = null;
let running = false;

const $ = (id) => document.getElementById(id);

function withToken(path) {
  const sep = path.includes('?') ? '&' : '?';
  return `${path}${sep}token=${encodeURIComponent(token)}`;
}

async function api(path, method = 'GET', body = null) {
  const options = { method, headers: {} };
  if (body !== null) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  const resp = await fetch(withToken(path), options);
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);
  return data;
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
  wrap.appendChild(el('h1', '', '给 MyHand 一个任务'));
  wrap.appendChild(el('p', '', '它只有一个 bash 工具，会自己读写上下文，并把每一步显示在这里。'));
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

function addNotice(text) {
  removeEmptyState();
  $('messages').appendChild(el('div', 'msg notice', text));
  scrollBottom();
}

function setRunning(value) {
  running = value;
  const badge = $('status');
  badge.querySelector('.label').textContent = value ? '运行中' : '就绪';
  badge.classList.toggle('running', value);
  $('send').disabled = value;
  $('interrupt').disabled = !value;
}

function clearLive() {
  $('live').textContent = '';
  $('live-panel').classList.remove('active');
}

function showLive() {
  $('live-panel').classList.add('active');
}

function toolCommands(items) {
  const commands = {};
  for (const item of items) {
    for (const call of item.tool_calls || []) {
      if (!call.id) continue;
      try {
        const args = call.function && call.function.arguments
          ? JSON.parse(call.function.arguments)
          : {};
        commands[call.id] = args.command || '';
      } catch (_err) {
        commands[call.id] = '';
      }
    }
  }
  return commands;
}

function renderMeter(meta) {
  const parts = [
    `turn ${meta.turn || 0}`,
    `~${meta.input_tokens || 0} in / ${meta.output_tokens || 0} out`,
  ];
  if (meta.cost_usd) parts.push(`$${Number(meta.cost_usd).toFixed(2)}`);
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

  const commands = toolCommands(items);
  for (const item of items) {
    const role = item.role || 'unknown';
    const content = item.content == null ? '' : String(item.content);
    if (role === 'user' || role === 'assistant') {
      const box = el('div', `msg ${role}`);
      box.appendChild(el('div', 'role', role === 'user' ? '你' : '模型'));
      const body = el('div', 'body md');
      body.innerHTML = MyHandMarkdown.renderMarkdown(content);
      box.appendChild(body);
      if (item.tool_calls && item.tool_calls.length) {
        const details = el('details');
        details.appendChild(el('summary', '', `工具调用 (${item.tool_calls.length})`));
        details.appendChild(el('pre', '', JSON.stringify(item.tool_calls, null, 2)));
        box.appendChild(details);
      }
      container.appendChild(box);
    } else if (role === 'tool') {
      const details = el('details', 'msg tool');
      const cmd = commands[item.tool_call_id];
      details.appendChild(el('summary', '', cmd ? `$ ${cmd}` : '工具输出'));
      details.appendChild(el('pre', '', content));
      container.appendChild(details);
    } else if (role === 'harness') {
      container.appendChild(el('div', 'msg harness', content));
    }
  }

  const meta = state.meta || {};
  renderMeter(meta);
  const turnInput = $('turn');
  if (!turnInput.value || Number(turnInput.value) > (meta.turn || 1)) {
    turnInput.value = String(Math.max(1, meta.turn || 1));
  }
  setRunning(Boolean(state.running));
  if (items.length) scrollBottom(true);
  else container.scrollTop = 0;
}

function handleEvent(event) {
  const type = event.type;
  const data = event.data || {};
  if (type === 'snapshot') {
    clearLive();
    renderState(data);
  } else if (type === 'state') {
    renderState(data);
  } else if (type === 'text') {
    showLive();
    $('live').textContent += data.delta || '';
    scrollBottom();
  } else if (type === 'tool_start') {
    showLive();
    $('live').textContent += `\n$ ${data.command}\n`;
    scrollBottom();
  } else if (type === 'turn') {
    clearLive();
    api(`/api/state?session=${encodeURIComponent(sessionId)}`).then(renderState).catch(console.error);
  } else if (type === 'finished') {
    clearLive();
    if (data.status !== 'done') addNotice(`结束：${data.status} ${data.reply || ''}`);
    setRunning(false);
    api(`/api/state?session=${encodeURIComponent(sessionId)}`).then(renderState).catch(console.error);
  } else if (['repair', 'rollback', 'crash_recovery', 'compaction'].includes(type)) {
    addNotice(`[harness] ${type}: ${JSON.stringify(data)}`);
  }
}

function connect(id) {
  if (source) source.close();
  sessionId = id;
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
    const opt = el('option', '', s.open ? s.id : `${s.id} · turn ${s.turn || 0}`);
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
}

async function submitTask() {
  const text = $('prompt').value.trim();
  if (!text || running) return;
  $('prompt').value = '';
  clearLive();
  removeEmptyState();
  setRunning(true);
  try {
    await api('/api/send', 'POST', { session: sessionId, text });
  } catch (err) {
    setRunning(false);
    addNotice(`发送失败：${err.message}`);
  }
}

$('send').onclick = submitTask;

$('prompt').addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault();
    submitTask();
  }
});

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

$('rewind').onclick = async () => {
  const turn = Number($('turn').value);
  if (!turn) return;
  try {
    const res = await api('/api/rewind', 'POST', { session: sessionId, turn });
    addNotice(`已仅对话回退到第 ${turn} 轮，移除 ${res.removed} 项（文件未恢复）`);
    renderState(await api(`/api/state?session=${encodeURIComponent(sessionId)}`));
  } catch (err) {
    addNotice(`回退失败：${err.message}`);
  }
};

$('new-session').onclick = async () => {
  try {
    const s = await api('/api/sessions', 'POST', {});
    await refreshSessions(s.id);
  } catch (err) {
    addNotice(`新建失败：${err.message}`);
  }
};

$('session').onchange = (e) => refreshSessions(e.target.value, true).catch((err) => addNotice(`打开失败：${err.message}`));

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  $('theme-toggle').textContent = theme === 'dark' ? '☀' : '☾';
  try { localStorage.setItem('myhand-theme', theme); } catch (_err) { /* ignore */ }
}

$('theme-toggle').onclick = () => {
  const current = document.documentElement.dataset.theme || 'dark';
  applyTheme(current === 'dark' ? 'light' : 'dark');
};

try {
  applyTheme(localStorage.getItem('myhand-theme') || 'dark');
} catch (_err) {
  applyTheme('dark');
}

refreshSessions().catch((err) => addNotice(`连接失败：${err.message}`));
