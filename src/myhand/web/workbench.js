/* Human workbench shell: sidebar, menus, settings, search, completion, model picker. */
(function () {
  const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  };

  class Workbench {
    constructor(opts) {
      this.api = opts.api;
      this.toast = opts.toast || (() => {});
      this.onSession = opts.onSession || (() => {});
      this.onSend = opts.onSend || (() => {});
      this.panels = opts.panels;
      this.timeline = opts.timeline;
      this.suggestions = opts.suggestions;
      this.prompt = opts.prompt;
      this.state = window.MyHandState;
      this.menu = null;
      this.overlay = null;
      this.activity = new Set();
      this.seen = new Set();
      this.sessions = [];
      this.sid = '';
      this.commands = [];
      this.favorites = this.state.get('myhand.favorites', {}) || {};
      this.modelInfo = null;
    }
    sessionId() { return this.sid; }
    mount() {
      this.buildSidebar();
      this.buildHeader();
      this.buildOverlays();
      this.buildCompletion();
      this.bindShortcuts();
      this.loadCommands();
      this.refreshSidebar();
      this.restoreLayout();
    }
    buildSidebar() {
      const bar = el('nav', 'wb-sidebar');
      const top = el('div', 'wb-side-top');
      const make = (label, icon, cls, fn) => {
        const b = el('button', `wb-action ${cls || ''}`); b.type = 'button';
        b.appendChild(el('span', 'wb-ico', icon));
        b.appendChild(el('span', '', label));
        b.onclick = fn;
        top.appendChild(b);
        return b;
      };
      make(window.MyHandI18n.t('new.chat'), '＋', 'primary', () => this.onSession(null));
      make(window.MyHandI18n.t('search'), '⌕', '', () => this.openSearch());
      this.activityBtn = make(window.MyHandI18n.t('activity'), '◉', '', () => this.showActivity());
      bar.appendChild(top);
      this.nav = el('div', 'wb-nav');
      bar.appendChild(this.nav);
      const sep = el('div', 'wb-resizer'); sep.title = '拖动调整侧栏宽度';
      sep.onpointerdown = (e) => this.dragResize(sep, 'wb-sidebarWidth', 180, 420, 1);
      bar.appendChild(sep);
      document.querySelector('.app').prepend(bar);
    }
    buildHeader() {
      const right = document.querySelector('.topbar-right');
      const group = el('div', 'wb-header-actions');
      const make = (title, icon, id) => {
        const b = el('button', 'btn btn-icon', icon); b.type = 'button'; b.title = title; b.id = id;
        group.appendChild(b); return b;
      };
      this.sessionBtn = make(window.MyHandI18n.t('session.menu'), '☰', 'wb-menu-session');
      this.sessionBtn.onclick = (e) => { e.stopPropagation(); this.toggleMenu('session', this.sessionBtn); };
      this.overviewBtn = make(window.MyHandI18n.t('overview'), '▦', 'wb-menu-overview');
      this.overviewBtn.onclick = (e) => { e.stopPropagation(); this.toggleMenu('overview', this.overviewBtn); };
      this.panelBtn = make(window.MyHandI18n.t('side.panel'), '▤', 'wb-toggle-panel');
      this.panelBtn.onclick = () => this.panels.toggle();
      right.prepend(group);
    }
    buildOverlays() {
      this.toasts = el('div', 'wb-toasts');
      document.body.appendChild(this.toasts);
      document.addEventListener('click', () => this.closeMenu());
      document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') { this.closeMenu(); if (this.overlay) this.closeOverlay(); }
      });
    }
    toast(text) {
      const node = el('div', 'wb-toast', text);
      this.toasts.appendChild(node);
      setTimeout(() => node.remove(), 4500);
    }
    toggleMenu(kind, trigger) {
      if (this.menu && this.menu.kind === kind) { this.closeMenu(); return; }
      this.closeMenu();
      const box = el('div', 'wb-menu');
      const items = kind === 'session' ? this.sessionMenuItems() : this.overviewMenuItems();
      for (const item of items) {
        if (item === '-') { box.appendChild(el('div', 'wb-menu-sep')); continue; }
        const b = el('button', 'wb-menu-item', item.label); b.type = 'button';
        b.onclick = async () => { this.closeMenu(); try { await item.run(); } catch (err) { this.toast(err.message); } };
        box.appendChild(b);
      }
      document.body.appendChild(box);
      const rect = trigger.getBoundingClientRect();
      box.style.top = `${Math.min(rect.bottom + 4, window.innerHeight - box.offsetHeight - 8)}px`;
      box.style.left = `${Math.max(8, Math.min(rect.left, window.innerWidth - box.offsetWidth - 8))}px`;
      this.menu = { kind, box, trigger };
    }
    closeMenu() {
      if (!this.menu) return;
      this.menu.box.remove();
      this.menu.trigger.focus();
      this.menu = null;
    }
    sessionMenuItems() {
      return [
        { label: '新建会话', run: () => this.onSession(null) },
        { label: '导出 Markdown', run: () => this.exportSession('md') },
        { label: '导出 HTML', run: () => this.exportSession('html') },
        { label: '查看上下文', run: () => this.showContext() },
        { label: '快捷键', run: () => this.openSettings('shortcuts') },
        '-',
        { label: '置顶 / 取消置顶', run: () => this.flagCurrent('pinned') },
        { label: '归档 / 取消归档', run: () => this.flagCurrent('archived') },
        '-',
        { label: '设置', run: () => this.openSettings('general') },
      ];
    }
    overviewMenuItems() {
      return [
        { label: '文件', run: () => this.panels.show('files') },
        { label: '改动', run: () => this.panels.show('changes') },
        { label: 'Git', run: () => this.panels.show('git') },
        { label: '预览', run: () => this.panels.show('preview') },
        '-',
        { label: '打开终端 (Ctrl+J)', run: () => { this.panels.show(); this.panels.terminal.start(); } },
        { label: '任务', run: () => this.openSettings('tasks') },
        { label: '用量', run: () => this.openSettings('usage') },
        '-',
        { label: '打开回收站', run: () => this.openSettings('trash') },
      ];
    }
    exportSession(format) {
      const a = document.createElement('a');
      a.href = window.myhandWithToken(
        `/api/sessions/${encodeURIComponent(this.sid)}/export?format=${encodeURIComponent(format)}`);
      a.download = `myhand-${this.sid}.${format}`;
      a.click();
    }
    async showContext() {
      const data = await this.api(`/api/sessions/${encodeURIComponent(this.sid)}/context`);
      this.toast(`上下文 ${data.tokens} tokens / ${data.items} 项${data.context_window ? ` / 窗口 ${data.context_window}` : ''}`);
    }
    async flagCurrent(name) {
      await this.api('/api/workbench/state', 'POST', {
        changes: { [`myhand.${name}`]: { [this.sid]: true } },
        client: this.state.client(), seq: 1,
      });
      this.refreshSidebar();
    }
    isFlagged(name, sid) {
      const map = this.state.get(`myhand.${name}`, {}) || {};
      return Boolean(map[sid]);
    }
    async refreshSidebar() {
      try {
        const data = await this.api('/api/sessions');
        this.sessions = data.sessions || [];
      } catch (err) { this.toast(err.message); return; }
      this.drawSidebar();
    }
    drawSidebar() {
      const nav = this.nav;
      nav.textContent = '';
      const section = (title, rows, foldKey) => {
        const head = el('div', 'wb-sec-head');
        const label = el('button', 'wb-sec', title); label.type = 'button';
        const folded = this.state.get('sidebar', {})?.folded?.[foldKey];
        label.onclick = () => {
          const s = this.state.get('sidebar', {}) || {};
          s.folded = Object.assign({}, s.folded, { [foldKey]: !folded });
          this.state.set('sidebar', s); this.drawSidebar();
        };
        head.appendChild(label);
        nav.appendChild(head);
        if (!folded) nav.appendChild(rows);
      };
      const pinned = this.sessions.filter((s) => this.isFlagged('pinned', s.id));
      if (pinned.length) section(window.MyHandI18n.t('pinned'), this.sessionRows(pinned), 'pinned');
      const projects = this.groupProjects();
      if (projects.length) section(window.MyHandI18n.t('projects'), this.projectRows(projects), 'projects');
      const plain = this.sessions.filter((s) => !this.isFlagged('archived', s.id) && !(this.state.get('myhand.projects', {}) || {})[s.id]);
      if (plain.length) section(window.MyHandI18n.t('conversations'), this.sessionRows(plain), 'conversations');
      if (!nav.children.length) nav.appendChild(el('div', 'wb-empty', '还没有会话'));
    }
    groupProjects() {
      const map = this.state.get('myhand.projects', {}) || {};
      const groups = new Map();
      for (const s of this.sessions) {
        const project = map[s.id];
        if (!project || this.isFlagged('archived', s.id)) continue;
        if (!groups.has(project)) groups.set(project, []);
        groups.get(project).push(s);
      }
      return [...groups.entries()];
    }
    projectRows(groups) {
      const box = el('div', 'wb-rows');
      for (const [name, items] of groups) {
        const folder = el('div', 'wb-project');
        folder.appendChild(el('span', 'wb-ico', '▸'));
        folder.appendChild(el('span', '', name));
        box.appendChild(folder);
        box.appendChild(this.sessionRows(items));
      }
      return box;
    }
    sessionRows(items) {
      const box = el('div', 'wb-rows');
      for (const s of items) {
        const row = el('div', 'wb-row' + (s.id === this.sid ? ' active' : ''));
        const btn = el('button', 'wb-row-title', s.meta?.title || s.id);
        btn.type = 'button'; btn.title = s.id;
        btn.onclick = () => this.onSession(s.id);
        row.appendChild(btn);
        if (s.running) row.appendChild(el('span', 'wb-running', '●'));
        const more = el('button', 'wb-row-more', '⋯'); more.type = 'button';
        more.onclick = (e) => { e.stopPropagation(); this.rowMenu(e, s); };
        row.appendChild(more);
        row.oncontextmenu = (e) => { e.preventDefault(); this.rowMenu(e, s); };
        box.appendChild(row);
      }
      return box;
    }
    rowMenu(event, s) {
      const menu = el('div', 'wb-menu');
      menu.style.left = `${Math.min(event.clientX, window.innerWidth - 180)}px`;
      menu.style.top = `${Math.min(event.clientY, window.innerHeight - 160)}px`;
      for (const [label, fn] of [
        ['打开', () => this.onSession(s.id)],
        ['置顶 / 取消置顶', () => this.toggleFlag('pinned', s.id)],
        ['归档 / 取消归档', () => this.toggleFlag('archived', s.id)],
        ['导出 Markdown', () => this.exportOne(s.id, 'md')],
      ]) {
        const b = el('button', 'wb-menu-item', label); b.type = 'button';
        b.onclick = () => { menu.remove(); fn(); };
        menu.appendChild(b);
      }
      document.body.appendChild(menu);
      const off = () => { menu.remove(); document.removeEventListener('mousedown', off); };
      setTimeout(() => document.addEventListener('mousedown', off), 0);
    }
    async toggleFlag(name, sid) {
      const map = Object.assign({}, this.state.get(`myhand.${name}`, {}));
      map[sid] = !map[sid];
      this.state.set(`myhand.${name}`, map);
      this.state.flush();
      this.drawSidebar();
    }
    exportOne(sid, format) {
      const a = document.createElement('a');
      a.href = window.myhandWithToken(`/api/sessions/${encodeURIComponent(sid)}/export?format=${format}`);
      a.download = `myhand-${sid}.${format}`;
      a.click();
    }
    showActivity() {
      this.activityBtn.classList.remove('unseen');
      this.openOverlay('动态', (body) => {
        const list = el('div', 'wb-activity-list');
        for (const sid of this.activity) {
          const b = el('button', 'wb-menu-item', sid); b.type = 'button';
          b.onclick = () => { this.closeOverlay(); this.onSession(sid); };
          list.appendChild(b);
        }
        if (!list.children.length) list.appendChild(el('div', 'wb-empty', '还没有新动态'));
        body.appendChild(list);
      });
    }
    noteActivity(sid) {
      if (sid && sid !== this.sid) {
        this.activity.add(sid);
        this.activityBtn.classList.add('unseen');
      }
    }
    openOverlay(title, fill, wide) {
      this.closeOverlay();
      const wrap = el('div', 'wb-overlay' + (wide ? ' wide' : ''));
      const box = el('div', 'wb-dialog');
      const head = el('div', 'wb-dialog-head');
      head.appendChild(el('strong', '', title));
      const close = el('button', 'btn btn-ghost', '×'); close.type = 'button';
      close.onclick = () => this.closeOverlay();
      head.appendChild(close);
      box.appendChild(head);
      const body = el('div', 'wb-dialog-body');
      box.appendChild(body);
      wrap.appendChild(box);
      wrap.onmousedown = (e) => { if (e.target === wrap) this.closeOverlay(); };
      document.body.appendChild(wrap);
      this.overlay = wrap;
      fill(body);
      return body;
    }
    closeOverlay() { if (this.overlay) { this.overlay.remove(); this.overlay = null; } }
    openSearch() {
      const body = this.openOverlay(window.MyHandI18n.t('search'), (node) => {
        const input = el('input', 'wb-search-input'); input.type = 'search'; input.placeholder = '搜索会话、命令或内容 (Ctrl+K)';
        const hits = el('div', 'wb-search-hits');
        node.append(input, hits);
        let items = [];
        const render = (list) => {
          items = list; hits.textContent = '';
          list.forEach((item, idx) => {
            const b = el('button', 'wb-hit' + (idx === 0 ? ' active' : '')); b.type = 'button';
            b.appendChild(el('span', 'wb-hit-title', item.title));
            if (item.sub) b.appendChild(el('span', 'wb-hit-sub', item.sub));
            b.onclick = () => { item.run(); this.closeOverlay(); };
            hits.appendChild(b);
          });
          if (!list.length) hits.appendChild(el('div', 'wb-empty', '没有匹配结果'));
        };
        const search = async () => {
          const q = input.value.trim();
          const local = [
            ...this.sessions.filter((s) => !q || s.id.toLowerCase().includes(q.toLowerCase()))
              .map((s) => ({ title: s.meta?.title || s.id, sub: '会话', run: () => this.onSession(s.id) })),
            ...this.commands.filter((c) => !q || c.name.includes(q.toLowerCase()))
              .slice(0, 8).map((c) => ({ title: c.name, sub: c.about, run: () => { this.prompt.value = c.name + ' '; this.prompt.focus(); } })),
          ];
          render(local.slice(0, 25));
          if (q.length >= 2) {
            try {
              const data = await this.api(`/api/search?q=${encodeURIComponent(q)}`);
              const extra = (data.hits || []).map((h) => ({ title: h.snippet.slice(0, 80), sub: `${h.session} · ${h.role}`,
                run: () => this.onSession(h.session) }));
              if (extra.length) render([...local.slice(0, 12), ...extra]);
            } catch (_err) { /* offline search only */ }
          }
        };
        input.oninput = search;
        input.onkeydown = (e) => {
          const rows = [...hits.querySelectorAll('.wb-hit')];
          const at = rows.indexOf(document.activeElement);
          if (e.key === 'ArrowDown') { e.preventDefault(); rows[(at + 1) % rows.length]?.focus(); }
          else if (e.key === 'ArrowUp') { e.preventDefault(); rows[(at - 1 + rows.length) % rows.length]?.focus(); }
          else if (e.key === 'Enter' && document.activeElement === input) { e.preventDefault(); rows[0]?.click(); }
        };
        search(); input.focus();
      }, true);
      void body;
    }
    async loadCommands() {
      try { this.commands = (await this.api('/api/workbench/commands')).commands || []; }
      catch (_err) { this.commands = []; }
    }
    buildCompletion() {
      this.pop = el('div', 'wb-complete'); this.pop.hidden = true;
      document.body.appendChild(this.pop);
      this.popItems = [];
      this.prompt.addEventListener('keydown', (e) => this.completionKey(e));
      this.prompt.addEventListener('input', () => this.completionUpdate());
    }
    completionUpdate() {
      const text = this.prompt.value;
      const pos = this.prompt.selectionStart;
      const head = text.slice(0, pos);
      const m = head.match(/(?:^|\s)([@/])([^\s]*)$/);
      if (!m) { this.hideCompletion(); return; }
      const kind = m[1], q = m[2].toLowerCase();
      const source = kind === '/' ? this.commands.map((c) => ({ value: c.name, sub: c.about }))
        : (this.fileCache || []).map((f) => ({ value: '@' + f, sub: '文件' }));
      const items = source.filter((x) => !q || x.value.toLowerCase().includes(q)).slice(0, 12);
      if (kind === '@' && !this.fileCache) {
        this.api(`/api/files?session=${encodeURIComponent(this.sid)}&q=${encodeURIComponent(m[2])}`)
          .then((res) => { this.fileCache = res.files || []; this.completionUpdate(); })
          .catch(() => { this.fileCache = []; });
      }
      if (!items.length) { this.hideCompletion(); return; }
      this.popItems = items;
      this.popIndex = 0;
      this.pop.textContent = '';
      items.forEach((item, i) => {
        const row = el('button', 'wb-comp-row' + (i === 0 ? ' active' : '')); row.type = 'button';
        row.appendChild(el('span', '', item.value));
        row.appendChild(el('span', 'wb-comp-sub', item.sub || ''));
        row.onmousedown = (e) => { e.preventDefault(); this.acceptCompletion(i); };
        this.pop.appendChild(row);
      });
      const rect = this.prompt.getBoundingClientRect();
      this.pop.style.left = `${rect.left}px`;
      this.pop.style.bottom = `${window.innerHeight - rect.top + 4}px`;
      this.pop.hidden = false;
    }
    completionKey(e) {
      if (this.pop.hidden) return false;
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        const n = this.popItems.length;
        this.popIndex = (this.popIndex + (e.key === 'ArrowDown' ? 1 : -1) + n) % n;
        [...this.pop.children].forEach((r, i) => r.classList.toggle('active', i === this.popIndex));
        return true;
      }
      if (e.key === 'Tab' || (e.key === 'Enter' && !e.shiftKey)) {
        e.preventDefault();
        this.acceptCompletion(this.popIndex);
        return true;
      }
      if (e.key === 'Escape') { e.preventDefault(); this.hideCompletion(); return true; }
      return false;
    }
    acceptCompletion(index) {
      const item = this.popItems[index];
      if (!item) return;
      const pos = this.prompt.selectionStart;
      const head = this.prompt.value.slice(0, pos);
      const m = head.match(/(?:^|\s)([@/])([^\s]*)$/);
      if (!m) return;
      const start = pos - m[2].length;
      this.prompt.value = this.prompt.value.slice(0, start) + item.value + this.prompt.value.slice(pos);
      this.prompt.selectionStart = this.prompt.selectionEnd = start + item.value.length;
      this.hideCompletion(); this.prompt.focus();
    }
    hideCompletion() { this.pop.hidden = true; this.popItems = []; }
    bindShortcuts() {
      document.addEventListener('keydown', (e) => {
        const mod = e.ctrlKey || e.metaKey;
        if (mod && e.key.toLowerCase() === 'k') { e.preventDefault(); this.openSearch(); }
        else if (mod && e.key.toLowerCase() === 'j') { e.preventDefault(); this.panels.terminal.toggle(); }
        else if (mod && e.key.toLowerCase() === 'g') {
          const editor = window.MyHandState.get('myhand.editor', 'code');
          this.api('/api/workbench/file-action', 'POST', { session: this.sid, path: '.', action: 'editor', editor })
            .catch((err) => this.toast(err.message));
        } else if (e.altKey && e.key.toLowerCase() === 'p') {
          e.preventDefault(); this.openModelPicker();
        } else if (e.altKey && (e.key === 'ArrowUp' || e.key === 'ArrowDown')) {
          e.preventDefault(); this.timeline.step(e.key === 'ArrowDown' ? 1 : -1);
        }
      });
    }
    async openModelPicker() {
      const info = await this.api(`/api/model?session=${encodeURIComponent(this.sid)}`);
      this.modelInfo = info;
      const group = info.provider || 'chat';
      const favs = this.favorites[group] || [];
      this.openOverlay('切换模型', (node) => {
        const input = el('input', 'wb-search-input'); input.type = 'search'; input.placeholder = '搜索或输入自定义模型 ID';
        const list = el('div', 'wb-search-hits');
        node.append(input, list);
        const draw = () => {
          const q = input.value.trim().toLowerCase();
          list.textContent = '';
          const names = [...new Set([...favs, ...(this.state.get(`myhand.models.${group}`, []) || [])])];
          const shown = names.filter((n) => !q || n.toLowerCase().includes(q));
          if (q && !shown.includes(input.value.trim())) shown.unshift(input.value.trim());
          for (const name of shown) {
            const row = el('div', 'wb-model-row');
            const pick = el('button', 'wb-menu-item', name); pick.type = 'button';
            pick.onclick = async () => {
              try {
                await this.api('/api/model', 'POST', { session: this.sid, model: name });
                this.closeOverlay(); this.toast(`已切换模型：${name}`);
              } catch (err) { this.toast(err.message); }
            };
            const star = el('button', 'wb-star', favs.includes(name) ? '★' : '☆'); star.type = 'button';
            star.onclick = () => {
              this.favorites[group] = favs.includes(name) ? favs.filter((x) => x !== name) : [...favs, name];
              this.state.set('myhand.favorites', this.favorites);
              draw();
            };
            row.append(pick, star); list.appendChild(row);
          }
          if (!list.children.length) list.appendChild(el('div', 'wb-empty', '输入模型 ID 后回车'));
        };
        input.oninput = draw;
        input.onkeydown = (e) => {
          if (e.key === 'Enter' && input.value.trim()) {
            this.api('/api/model', 'POST', { session: this.sid, model: input.value.trim() })
              .then(() => { this.closeOverlay(); this.toast('已切换模型'); })
              .catch((err) => this.toast(err.message));
          }
        };
        draw(); input.focus();
      }, true);
    }
    openSettings(page) {
      const pages = [
        ['general', '通用'], ['appearance', '外观'], ['shortcuts', '快捷键'], ['models', '模型'],
        ['context', '上下文'], ['tasks', '任务'], ['usage', '用量'], ['trash', '回收站'], ['about', '关于'],
      ];
      let current = page || 'general';
      this.openOverlay(window.MyHandI18n.t('settings'), (node) => {
        const side = el('div', 'wb-settings-nav');
        const body = el('div', 'wb-settings-body');
        node.append(side, body);
        const fill = async () => {
          for (const b of side.children) b.classList.toggle('active', b.dataset.page === current);
          body.textContent = '';
          if (current === 'general' || current === 'appearance') {
            const data = await this.api('/api/workbench/settings');
            const row = (label, key, options) => {
              const wrap = el('div', 'wb-set-row');
              wrap.appendChild(el('span', '', label));
              const sel = document.createElement('select');
              for (const v of options) {
                const opt = el('option', '', v == null ? '默认' : String(v));
                opt.value = v == null ? '' : String(v);
                if (String(data[key] ?? '') === opt.value) opt.selected = true;
                sel.appendChild(opt);
              }
              sel.onchange = () => {
                const val = sel.value === '' ? null : sel.value === 'true' ? true : sel.value === 'false' ? false : sel.value;
                this.api('/api/workbench/settings', 'POST', { [key]: val })
                  .then(() => this.toast('已保存')).catch((err) => this.toast(err.message));
              };
              wrap.appendChild(sel); return wrap;
            };
            body.appendChild(el('h3', '', current === 'general' ? '通用' : '外观'));
            body.appendChild(row('主题', 'theme', ['auto', 'dark', 'light']));
            body.appendChild(row('进度描述（bash description）', 'progress_updates', ['', 'true', 'false']));
            body.appendChild(row('下一问建议（额外模型请求）', 'next_question', ['', 'true', 'false']));
            const budget = el('div', 'wb-set-row');
            budget.appendChild(el('span', '', '单次会话成本上限 (USD，留空不设置)'));
            const amount = document.createElement('input');
            amount.type = 'number'; amount.min = '0.01'; amount.step = '0.01'; amount.placeholder = '不设置';
            amount.className = 'wb-num';
            amount.value = data.max_cost_usd == null ? '' : String(data.max_cost_usd);
            amount.onchange = () => {
              const raw = amount.value.trim();
              const val = raw === '' ? null : Number(raw);
              if (val !== null && (!(val > 0) || !Number.isFinite(val))) {
                this.toast('成本上限需为正数，或留空表示不设置');
                amount.value = data.max_cost_usd == null ? '' : String(data.max_cost_usd);
                return;
              }
              this.api('/api/workbench/settings', 'POST', { max_cost_usd: val })
                .then(() => {
                  data.max_cost_usd = val;
                  if (window.myhandSetMaxCost) window.myhandSetMaxCost(val);
                  this.toast(val == null ? '已取消成本上限' : `已设置成本上限 $${val}`);
                })
                .catch((err) => this.toast(err.message));
            };
            budget.appendChild(amount);
            if (current === 'general') body.appendChild(budget);
            if (this.suggestions) this.suggestions.setEnabled(Boolean(data.next_question));
          } else if (current === 'shortcuts') {
            body.appendChild(el('h3', '', '快捷键'));
            const data = await this.api('/api/workbench/shortcuts');
            for (const s of data.shortcuts || []) {
              const r = el('div', 'wb-set-row');
              r.appendChild(el('kbd', '', s.key)); r.appendChild(el('span', '', s.description));
              body.appendChild(r);
            }
          } else if (current === 'models') {
            body.appendChild(el('h3', '', '模型'));
            const data = await this.api(`/api/model?session=${encodeURIComponent(this.sid)}`);
            body.appendChild(el('p', 'wb-muted', `当前：${data.provider} / ${data.model}`));
            const btn = el('button', 'btn btn-subtle', '打开模型选择器 (Alt+P)'); btn.type = 'button';
            btn.onclick = () => { this.closeOverlay(); this.openModelPicker(); };
            body.appendChild(btn);
          } else if (current === 'context') {
            const data = await this.api(`/api/sessions/${encodeURIComponent(this.sid)}/context`);
            body.appendChild(el('h3', '', '上下文'));
            body.appendChild(el('pre', 'code-view', JSON.stringify(data, null, 2)));
          } else if (current === 'tasks' || current === 'usage') {
            const data = await this.api(`/api/workbench/${current}`);
            body.appendChild(el('h3', '', current === 'tasks' ? '任务' : '用量'));
            body.appendChild(el('pre', 'code-view', JSON.stringify(data, null, 2)));
          } else if (current === 'trash') {
            const data = await this.api('/api/workbench/trash');
            body.appendChild(el('h3', '', '回收站'));
            for (const item of data.items || []) {
              const r = el('div', 'wb-set-row');
              r.appendChild(el('span', '', item.name));
              const back = el('button', 'btn btn-subtle', '放回'); back.type = 'button';
              back.onclick = async () => {
                const to = window.prompt('放回位置（绝对路径）');
                if (!to) return;
                try { await this.api('/api/workbench/put-back', 'POST', { path: item.path, to }); this.fill?.(); }
                catch (err) { this.toast(err.message); }
              };
              r.appendChild(back); body.appendChild(r);
            }
          } else if (current === 'about') {
            const data = await this.api('/api/workbench/health');
            body.appendChild(el('h3', '', '关于 MyHand'));
            body.appendChild(el('pre', 'code-view', JSON.stringify(data, null, 2)));
          }
        };
        this.fill = fill;
        for (const [id, label] of pages) {
          const b = el('button', 'wb-menu-item', label); b.type = 'button'; b.dataset.page = id;
          b.onclick = () => { current = id; fill().catch((err) => this.toast(err.message)); };
          side.appendChild(b);
        }
        fill().catch((err) => this.toast(err.message));
      }, true);
    }
    dragResize(handle, key, min, max, sign) {
      const start = handle.getBoundingClientRect();
      const orig = this.state.get(key, sign > 0 ? 220 : 380);
      const move = (e) => {
        const w = Math.max(min, Math.min(max, orig + sign * (e.clientX - start.left)));
        document.documentElement.style.setProperty(key === 'wb-sidebarWidth' ? '--sidebar-w' : '--panel-w', `${w}px`);
        this.state.set(key, w);
      };
      const up = () => { document.removeEventListener('pointermove', move); document.removeEventListener('pointerup', up); };
      document.addEventListener('pointermove', move);
      document.addEventListener('pointerup', up);
    }
    restoreLayout() {
      const sw = this.state.get('wb-sidebarWidth', 220);
      const pw = this.state.get('wb-panelWidth', 380);
      document.documentElement.style.setProperty('--sidebar-w', `${sw}px`);
      document.documentElement.style.setProperty('--panel-w', `${pw}px`);
      if (this.state.get('sidebar', false)) this.panels.show(this.state.get('drawer', 'files'));
    }
    async showQuestions() {
      const data = await this.api(`/api/sessions/${encodeURIComponent(this.sid)}/questions`);
      const list = data.questions || [];
      if (!list.length) return;
      this.openOverlay('问题', (node) => {
        for (const req of list) {
          const card = el('div', 'wb-question');
          const answers = {};
          for (const q of req.questions || []) {
            card.appendChild(el('strong', '', q.title));
            for (const opt of q.options || []) {
              const b = el('button', 'btn btn-subtle', opt); b.type = 'button';
              b.onclick = () => {
                answers[q.title] = opt;
                b.parentElement.querySelectorAll('button').forEach((x) => x.classList.remove('active'));
                b.classList.add('active');
              };
              card.appendChild(b);
            }
          }
          const ok = el('button', 'btn btn-primary', '提交回答'); ok.type = 'button';
          ok.onclick = async () => {
            await this.api(`/api/sessions/${encodeURIComponent(this.sid)}/questions`, 'POST', {
              key: req.id, answers,
            });
            this.closeOverlay();
          };
          const skip = el('button', 'btn btn-ghost', '跳过'); skip.type = 'button';
          skip.onclick = async () => {
            await this.api(`/api/sessions/${encodeURIComponent(this.sid)}/questions`, 'POST', { key: req.id, answers: null });
            this.closeOverlay();
          };
          card.append(ok, skip);
          node.appendChild(card);
        }
      });
    }
  }
  window.MyHandWorkbench = Workbench;
})();
