const params = new URLSearchParams(location.search);
const token = params.get('token') || '';
let sessionId = '';
let source = null;
let running = false;
let queued = [];
const ui = {};

const $ = (id) => document.getElementById(id);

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

  const commands = toolCommands(items);
  items.forEach((item, index) => {
    const role = item.role || 'unknown';
    const content = role === 'user'
      ? window.myhandDisplayContent(item.content)
      : item.content == null ? '' : String(item.content);
    if (role === 'user' || role === 'assistant') {
      const box = el('div', `msg ${role}`);
      box.dataset.index = String(index);
      box.appendChild(el('div', 'role', role === 'user' ? '你' : '模型'));
      const body = el('div', 'body md');
      body.innerHTML = MyHandMarkdown.renderMarkdown(content);
      box.appendChild(body);
      if (item.images && item.images.length) {
        const thumbs = el('div', 'thumbs');
        for (const image of item.images) {
          if (!image.blob) continue;
          const img = document.createElement('img');
          img.className = 'thumb';
          img.alt = image.mime || 'image';
          img.src = withToken(
            `/api/blob?session=${encodeURIComponent(sessionId)}&blob=${encodeURIComponent(image.blob)}`
          );
          thumbs.appendChild(img);
        }
        box.appendChild(thumbs);
      }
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
  });

  const meta = state.meta || {};
  ui.lastMeta = meta;
  renderMeter(meta);
  if (ui.timeline) ui.timeline.update(items, false);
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
  } else if (type === 'retry') {
    // Discard the half-written text from the failed attempt so the retry is not duplicated.
    clearLive();
    addNotice(`重试中：${data.reason || '流式请求中断'}`);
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
    if (data.status === 'done' && queued.length) {
      const next = queued.shift();
      submitTask(next);
    } else if (data.status !== 'done' && queued.length) {
      $('prompt').value = [queued.join('\n'), $('prompt').value].filter(Boolean).join('\n');
      queued = [];
    }
    api(`/api/state?session=${encodeURIComponent(sessionId)}`).then((state) => {
      renderState(state);
      if (ui.wb) ui.wb.refreshSidebar();
      if (ui.panels) ui.panels.draw();
      if (ui.suggestions) ui.suggestions.refresh(sessionId, state.meta?.turn || 0);
    }).catch(console.error);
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
      btn.appendChild(el('span', 'model-check', active ? '✓ 当前' : ''));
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

$('rewind').onclick = async () => {
  const turn = Number($('turn').value);
  if (!turn) return;
  const both = $('restore-files').checked;
  try {
    const res = await api('/api/rewind', 'POST', { session: sessionId, turn, what: both ? 'both' : 'conversation' });
    if (both && res.restore) {
      addNotice(
        `已回退对话与文件到第 ${turn} 轮，移除 ${res.removed} 项；` +
        `恢复 ${res.restore.restored} 个文件、删除 ${res.restore.removed} 个新文件`
      );
    } else {
      addNotice(`已仅对话回退到第 ${turn} 轮，移除 ${res.removed} 项（文件未恢复）`);
    }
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
