/* Side panel: Changes, Files, Git and Preview; plus the interactive terminal dock. */
(function () {
  const MAX_TABS = 12;
  const el = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  };

  class Panels {
    constructor(api, toast) {
      this.api = api; this.toast = toast || (() => {});
      this.tab = 'files';
      this.path = '';
      this.previewTabs = [];
      this.activePreview = '';
      this.wrap = true;
      this.sideBySide = false;
      this.previewWidth = 'panel';
      this.suggestedTab = 'files';
      this.root = null;
      this.terminal = new window.MyHandTerminal.TerminalTabs(api, this.toast);
    }
    sessionId() { return window.MyHandComposer ? window.MyHandComposer.sessionId() : ''; }
    mount(container) {
      this.root = el('aside', 'side-panel');
      const head = el('div', 'panel-head');
      this.segment = el('div', 'segment');
      for (const name of ['changes', 'files', 'git', 'preview']) {
        const btn = el('button', 'seg', window.MyHandI18n.t(name));
        btn.type = 'button'; btn.dataset.tab = name;
        btn.onclick = () => this.open(name);
        this.segment.appendChild(btn);
      }
      head.appendChild(this.segment);
      const close = el('button', 'panel-close'); close.type = 'button';
      close.title = '关闭侧栏'; close.setAttribute('aria-label', '关闭侧栏');
      close.appendChild(window.MyHandIcons.ui('close'));
      close.onclick = () => this.hide();
      head.appendChild(close);
      this.root.appendChild(head);
      this.body = el('div', 'panel-body');
      this.root.appendChild(this.body);
      this.dock = el('section', 'terminal-dock');
      this.terminal.mount(this.dock, window.MyHandI18n.t);
      this.root.appendChild(this.dock);
      container.appendChild(this.root);
      this.terminal.startPolling();
      return this.root;
    }
    show(tab) {
      if (!this.root) return;
      this.root.classList.add('open');
      this.open(tab || this.suggestedTab);
      window.MyHandState.set('sidebar', true);
    }
    hide() {
      if (!this.root) return;
      this.root.classList.remove('open');
      window.MyHandState.set('sidebar', false);
    }
    toggle() {
      if (this.root && this.root.classList.contains('open')) this.hide();
      else this.show();
    }
    open(name) {
      this.tab = name;
      if (name !== 'preview') this.suggestedTab = name;
      for (const btn of this.segment.children) btn.classList.toggle('active', btn.dataset.tab === name);
      window.MyHandState.set('drawer', name);
      this.draw();
    }
    async draw() {
      if (!this.body) return;
      this.body.textContent = '';
      try {
        if (this.tab === 'changes') await this.drawChanges();
        else if (this.tab === 'files') await this.drawFiles();
        else if (this.tab === 'git') await this.drawGit();
        else await this.drawPreview();
      } catch (err) {
        this.body.appendChild(el('div', 'panel-empty', err.message));
      }
    }
    async drawChanges() {
      const data = await this.api(`/api/sessions/${encodeURIComponent(this.sessionId())}/changes`);
      const files = data.files || [];
      const bar = el('div', 'panel-tools');
      const side = el('button', 'btn btn-subtle', '并排'); side.type = 'button';
      side.onclick = () => { this.sideBySide = !this.sideBySide; this.draw(); };
      const wrap = el('button', 'btn btn-subtle', '换行'); wrap.type = 'button';
      wrap.onclick = () => { this.wrap = !this.wrap; this.draw(); };
      bar.append(side, wrap);
      this.body.appendChild(bar);
      if (!files.length) { this.body.appendChild(el('div', 'panel-empty', window.MyHandI18n.t('no.changes'))); return; }
      const list = el('div', 'diff-list');
      for (const f of files) {
        const card = el('details', 'diff-card');
        card.appendChild(el('summary', '', `${f.status} ${f.path}`));
        try {
          const diff = await this.api(
            `/api/workbench/git-diff?session=${encodeURIComponent(this.sessionId())}&path=${encodeURIComponent(f.path)}`);
          const pre = el('pre', `diff-text${this.wrap ? ' wrap' : ''}`);
          for (const line of String(diff.diff || '').split('\n')) {
            const row = el('span', 'diff-line ' + (line.startsWith('+') ? 'add' : line.startsWith('-') ? 'del' : 'ctx'), line + '\n');
            pre.appendChild(row);
          }
          card.appendChild(pre);
        } catch (err) { card.appendChild(el('div', 'panel-empty', err.message)); }
        list.appendChild(card);
      }
      this.body.appendChild(list);
    }
    async drawFiles() {
      const q = new URLSearchParams({ session: this.sessionId(), path: this.path });
      const data = await this.api(`/api/workbench/files?${q}`);
      const bar = el('div', 'panel-tools');
      const crumb = el('div', 'breadcrumb');
      const rootBtn = el('button', 'crumb'); rootBtn.type = 'button';
      rootBtn.title = '根目录'; rootBtn.setAttribute('aria-label', '根目录');
      rootBtn.appendChild(window.MyHandIcons.ui('home', 'ui-i-sm'));
      rootBtn.onclick = () => { this.path = ''; this.draw(); };
      crumb.appendChild(rootBtn);
      const parts = this.path.split('/').filter(Boolean);
      parts.forEach((part, i) => {
        crumb.appendChild(el('span', 'sep', '/'));
        const btn = el('button', 'crumb', part); btn.type = 'button';
        btn.onclick = () => { this.path = parts.slice(0, i + 1).join('/'); this.draw(); };
        crumb.appendChild(btn);
      });
      bar.appendChild(crumb);
      const search = el('input', 'panel-search'); search.type = 'search'; search.placeholder = '搜索文件名';
      search.onkeydown = (e) => {
        if (e.key !== 'Enter') return;
        this.api(`/api/files?session=${encodeURIComponent(this.sessionId())}&q=${encodeURIComponent(search.value)}`)
          .then((res) => this.renderFileList((res.files || []).map((p) => ({ path: p, name: p.split('/').pop(), dir: false }))))
          .catch((err) => this.toast(err.message));
      };
      bar.appendChild(search);
      this.body.appendChild(bar);
      this.renderFileList(data.items || []);
    }
    renderFileList(items) {
      const list = el('div', 'file-list');
      for (const item of items) {
        const row = el('div', 'file-row');
        row.appendChild(window.MyHandIcons.span(item.name));
        const btn = el('button', 'file-name', item.name); btn.type = 'button';
        btn.title = item.path;
        btn.onclick = () => {
          if (item.dir) { this.path = item.path; this.draw(); }
          else this.openPreview(item.path);
        };
        row.appendChild(btn);
        if (item.size) row.appendChild(el('span', 'file-size', String(item.size)));
        const more = el('button', 'file-more'); more.type = 'button';
        more.title = '文件操作'; more.setAttribute('aria-label', '文件操作');
        more.appendChild(window.MyHandIcons.ui('more'));
        more.onclick = (e) => {
          e.stopPropagation();
          this.contextMenu(e, item.path, Boolean(item.dir));
        };
        row.appendChild(more);
        row.oncontextmenu = (e) => { e.preventDefault(); this.contextMenu(e, item.path, Boolean(item.dir)); };
        list.appendChild(row);
      }
      if (!items.length) list.appendChild(el('div', 'panel-empty', window.MyHandI18n.t('no.files')));
      this.body.appendChild(list);
    }
    contextMenu(event, path, isDir) {
      const menu = el('div', 'ctx-menu');
      menu.style.left = `${Math.min(event.clientX, window.innerWidth - 200)}px`;
      menu.style.top = `${Math.min(event.clientY, window.innerHeight - 180)}px`;
      const choices = [
        ['默认程序打开', 'default'], ['显示所在文件夹', 'reveal'], ['在编辑器打开', 'editor'],
        ['复制路径', 'copy-path'], ['下载', 'download'],
      ];
      if (!isDir && /\.(html?|svg)$/i.test(path)) choices.push(['在此预览', 'browser']);
      for (const [label, action] of choices) {
        const btn = el('button', '', label); btn.type = 'button';
        btn.onclick = async () => {
          menu.remove();
          try {
            if (action === 'copy-path') { await navigator.clipboard.writeText(path); return; }
            if (action === 'download') {
              const a = document.createElement('a');
              a.href = window.myhandWithToken(
                `/api/sessions/${encodeURIComponent(this.sessionId())}/download?path=${encodeURIComponent(path)}`);
              a.download = path.split('/').pop(); a.click(); return;
            }
            await this.api('/api/workbench/file-action', 'POST', {
              session: this.sessionId(), path, action,
            });
          } catch (err) { this.toast(err.message); }
        };
        menu.appendChild(btn);
      }
      document.body.appendChild(menu);
      const off = () => { menu.remove(); document.removeEventListener('mousedown', off); };
      setTimeout(() => document.addEventListener('mousedown', off), 0);
    }
    async openPreview(path) {
      let tab = this.previewTabs.find((t) => t.path === path);
      if (!tab) {
        tab = { path, view: 'source', scroll: 0 };
        this.previewTabs.push(tab);
        if (this.previewTabs.length > MAX_TABS) this.previewTabs.shift();
      }
      this.activePreview = path;
      window.MyHandState.set('codeWrap', this.wrap);
      this.tab = 'preview';
      for (const btn of this.segment.children) btn.classList.toggle('active', btn.dataset.tab === 'preview');
      await this.drawPreview();
    }
    async drawPreview() {
      const bar = el('div', 'panel-tools');
      const reload = el('button', 'btn btn-subtle'); reload.type = 'button';
      reload.title = '刷新'; reload.setAttribute('aria-label', '刷新');
      reload.appendChild(window.MyHandIcons.ui('refresh', 'ui-i-sm'));
      reload.onclick = () => this.drawPreview();
      const folder = el('button', 'btn btn-subtle'); folder.type = 'button';
      folder.title = '返回文件列表'; folder.setAttribute('aria-label', '返回文件列表');
      folder.appendChild(window.MyHandIcons.ui('home', 'ui-i-sm'));
      folder.onclick = () => this.open('files');
      bar.append(folder, reload);
      const tabs = el('div', 'preview-tabs');
      for (const tab of this.previewTabs) {
        const btn = el('button', 'p-tab' + (tab.path === this.activePreview ? ' active' : ''), tab.path.split('/').pop());
        btn.type = 'button'; btn.title = tab.path;
        btn.onclick = () => { this.activePreview = tab.path; this.drawPreview(); };
        const x = el('span', 'term-x'); x.title = '关闭标签'; x.setAttribute('role', 'button');
        x.appendChild(window.MyHandIcons.ui('close', 'ui-i-xs'));
        x.onclick = (e) => {
          e.stopPropagation();
          this.previewTabs = this.previewTabs.filter((t) => t.path !== tab.path);
          this.activePreview = this.previewTabs.length ? this.previewTabs[this.previewTabs.length - 1].path : '';
          this.drawPreview();
        };
        btn.appendChild(x);
        tabs.appendChild(btn);
      }
      bar.appendChild(tabs);
      this.body.appendChild(bar);
      const current = this.previewTabs.find((t) => t.path === this.activePreview);
      if (!current) { this.body.appendChild(el('div', 'panel-empty', window.MyHandI18n.t('no.preview'))); return; }
      const url = `/api/sessions/${encodeURIComponent(this.sessionId())}/file-preview?path=${encodeURIComponent(current.path)}`;
      try {
        const info = await this.api(url);
        const view = el('div', 'file-view');
        if (info.kind === 'text') {
          const toggle = el('button', 'btn btn-subtle', current.view === 'rendered' ? '源码' : '渲染');
          toggle.type = 'button';
          toggle.onclick = () => { current.view = current.view === 'rendered' ? 'source' : 'rendered'; this.drawPreview(); };
          view.appendChild(toggle);
          const pre = el('pre', `code-view${this.wrap ? ' wrap' : ''}`);
          pre.textContent = info.content;
          pre.scrollTop = current.scroll || 0;
          pre.onscroll = () => { current.scroll = pre.scrollTop; };
          view.appendChild(pre);
        } else if (info.kind === 'image' && info.mime) {
          const img = document.createElement('img');
          img.className = 'preview-image';
          img.src = window.myhandWithToken(
            `/api/sessions/${encodeURIComponent(this.sessionId())}/file?path=${encodeURIComponent(current.path)}`);
          view.appendChild(img);
        } else if (info.kind === 'pdf') {
          const frame = document.createElement('iframe'); frame.className = 'preview-frame';
          frame.src = window.myhandWithToken(
            `/api/sessions/${encodeURIComponent(this.sessionId())}/pdf?path=${encodeURIComponent(current.path)}`);
          view.appendChild(frame);
        } else if (info.kind === 'html') {
          const addr = el('div', 'browser-bar');
          const input = el('input', 'addr'); input.value = info.preview_url || current.path;
          const open = el('a', 'btn btn-subtle', '在浏览器打开');
          open.href = window.myhandWithToken(info.preview_url || '#'); open.target = '_blank'; open.rel = 'noopener';
          addr.append(input, open); view.appendChild(addr);
          const frame = document.createElement('iframe'); frame.className = 'preview-frame';
          frame.src = window.myhandWithToken(info.preview_url || '#');
          view.appendChild(frame);
        } else {
          view.appendChild(el('div', 'panel-empty', info.reason || '无法预览此文件'));
        }
        this.body.appendChild(view);
      } catch (err) { this.body.appendChild(el('div', 'panel-empty', err.message)); }
    }
    async drawGit() {
      const data = await this.api(`/api/workbench/git?session=${encodeURIComponent(this.sessionId())}`);
      if (!data.repo) { this.body.appendChild(el('div', 'panel-empty', '当前目录不是 Git 仓库。')); return; }
      const bar = el('div', 'panel-tools');
      bar.appendChild(el('strong', '', data.branch || '(detached)'));
      const actions = [['stage', '暂存全部'], ['unstage', '取消暂存'], ['commit', '提交'], ['fetch', '拉取远端'], ['pull', '更新']];
      for (const [op, label] of actions) {
        const btn = el('button', 'btn btn-subtle', label); btn.type = 'button';
        btn.onclick = async () => {
          let message = '';
          if (op === 'commit') {
            message = window.prompt('提交说明');
            if (!message) return;
          }
          try {
            const res = await this.api('/api/workbench/git', 'POST', { session: this.sessionId(), op, message });
            this.toast(String(res.output || '完成').trim());
            this.draw();
          } catch (err) { this.toast(err.message); }
        };
        bar.appendChild(btn);
      }
      this.body.appendChild(bar);
      if (data.status && data.status.length) {
        const pre = el('pre', 'code-view'); pre.textContent = data.status.join('\n');
        this.body.appendChild(pre);
      }
      const log = el('div', 'git-log');
      for (const line of data.commits || []) log.appendChild(el('div', 'git-commit', line));
      this.body.appendChild(log);
    }
  }
  window.MyHandPanels = Panels;
})();
