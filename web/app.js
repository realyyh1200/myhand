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

function scrollBottom() {
  const box = $('messages');
  box.scrollTop = box.scrollHeight;
}

function addNotice(text) {
  $('messages').appendChild(el('div', 'msg notice', text));
  scrollBottom();
}

function setRunning(value) {
  running = value;
  $('status').textContent = value ? '运行中' : '就绪';
  $('status').classList.toggle('running', value);
  $('send').disabled = value;
  $('interrupt').disabled = !value;
}

function clearLive() {
  $('live').textContent = '';
}

function renderState(state) {
  const container = $('messages');
  container.textContent = '';
  for (const item of state.items || []) {
    const role = item.role || 'unknown';
    const content = item.content == null ? '' : String(item.content);
    if (role === 'user' || role === 'assistant') {
      const box = el('div', `msg ${role}`);
      box.appendChild(el('div', 'role', role === 'user' ? '你' : '模型'));
      box.appendChild(el('div', '', content));
      if (item.tool_calls && item.tool_calls.length) {
        const details = el('details');
        details.appendChild(el('summary', '', `工具调用 (${item.tool_calls.length})`));
        details.appendChild(el('pre', '', JSON.stringify(item.tool_calls, null, 2)));
        box.appendChild(details);
      }
      container.appendChild(box);
    } else if (role === 'tool') {
      const details = el('details', 'msg tool');
      details.appendChild(el('summary', '', '工具输出'));
      details.appendChild(el('pre', '', content));
      container.appendChild(details);
    } else if (role === 'harness') {
      container.appendChild(el('div', 'msg harness', content));
    }
  }
  const meta = state.meta || {};
  const cost = meta.cost_usd ? `$${Number(meta.cost_usd).toFixed(2)} · ` : '';
  $('meter').textContent =
    `turn ${meta.turn || 0} · ~${meta.input_tokens || 0} in / ${meta.output_tokens || 0} out · ` +
    `${cost}${Number(meta.elapsed_s || 0).toFixed(1)}s · edits ${meta.transcript_edits || 0}`;
  const turnInput = $('turn');
  if (!turnInput.value || Number(turnInput.value) > (meta.turn || 1)) {
    turnInput.value = String(Math.max(1, meta.turn || 1));
  }
  setRunning(Boolean(state.running));
  scrollBottom();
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
    $('live').textContent += data.delta || '';
    scrollBottom();
  } else if (type === 'tool_start') {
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

async function refreshSessions(preferred) {
  const data = await api('/api/sessions');
  const select = $('session');
  select.textContent = '';
  for (const s of data.sessions || []) {
    const opt = el('option', '', s.id);
    opt.value = s.id;
    select.appendChild(opt);
  }
  const target = preferred || select.value || (data.sessions[0] && data.sessions[0].id);
  if (target) {
    select.value = target;
    connect(target);
  }
}

$('send').onclick = async () => {
  const text = $('prompt').value.trim();
  if (!text || running) return;
  $('prompt').value = '';
  clearLive();
  setRunning(true);
  try {
    await api('/api/send', 'POST', { session: sessionId, text });
  } catch (err) {
    setRunning(false);
    addNotice(`发送失败：${err.message}`);
  }
};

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

$('session').onchange = (e) => connect(e.target.value);

refreshSessions().catch((err) => addNotice(`连接失败：${err.message}`));
