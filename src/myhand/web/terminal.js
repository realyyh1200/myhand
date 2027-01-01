/* Terminal emulator subset + interactive terminal tabs backed by PTY/ConPTY. */
(function () {
  const ANSI_COLOR = { 30: 'blk', 31: 'red', 32: 'grn', 33: 'yel', 34: 'blu', 35: 'mag', 36: 'cyn', 37: 'wht',
                       90: 'grey', 91: 'red', 92: 'grn', 93: 'yel', 94: 'blu', 95: 'mag', 96: 'cyn', 97: 'wht' };

  class Screen {
    constructor(rows = 30, cols = 100) {
      this.rows = rows; this.cols = cols;
      this.lines = [''];
      this.row = 0; this.col = 0;
      this.attr = '';
      this.buf = '';
    }
    _ensure() { while (this.lines.length <= this.row) this.lines.push(''); }
    _write(text) {
      this._ensure();
      const line = this.lines[this.row];
      const head = line.slice(0, this.col);
      const tail = line.slice(this.col + text.length);
      this.lines[this.row] = (head + text + tail).slice(0, this.cols);
      this.col = Math.min(this.cols, this.col + text.length);
    }
    feed(chunk) {
      this.buf += String(chunk || '');
      if (this.buf.length > 200000) this.buf = this.buf.slice(-100000);
      let i = 0;
      while (i < this.buf.length) {
        const c = this.buf[i];
        if (c === '\x1b') {
          if (i + 1 >= this.buf.length) break;
          const next = this.buf[i + 1];
          if (next === '[') {
            let j = i + 2;
            while (j < this.buf.length && !/[A-Za-z]/.test(this.buf[j]) && j - i < 40) j += 1;
            if (j >= this.buf.length) break;
            const seq = this.buf.slice(i + 2, j);
            const cmd = this.buf[j];
            const nums = (seq.match(/\d+/g) || []).map(Number);
            if (cmd === 'm') {
              if (!nums.length || nums.includes(0)) this.attr = '';
              else {
                const fg = nums.find((n) => ANSI_COLOR[n]);
                if (fg) this.attr = ANSI_COLOR[fg];
                if (nums.includes(1)) this.attr += ' b';
              }
            } else if (cmd === 'K') {
              this._ensure();
              const mode = nums[0] || 0;
              const line = this.lines[this.row];
              this.lines[this.row] = mode === 1 ? ' '.repeat(this.col) + line.slice(this.col)
                : mode === 2 ? '' : line.slice(0, this.col);
            } else if (cmd === 'J' && (nums[0] || 0) === 2) {
              this.lines = ['']; this.row = 0; this.col = 0;
            } else if (cmd === 'H' || cmd === 'f') {
              this.row = Math.max(0, Math.min(this.rows - 1, (nums[0] || 1) - 1));
              this.col = Math.max(0, Math.min(this.cols, (nums[1] || 1) - 1));
              this._ensure();
            }
            i = j + 1;
            continue;
          }
          if (next === ']') {
            const end = this.buf.indexOf('\x07', i + 2);
            if (end < 0) break;
            i = end + 1; continue;
          }
          i += 2; continue;
        }
        if (c === '\r') { this.col = 0; i += 1; continue; }
        if (c === '\n') {
          this.row += 1; this.col = 0; this._ensure();
          if (this.lines.length > this.rows) this.lines.shift();
          i += 1; continue;
        }
        if (c === '\b' || c === '\x7f') { this.col = Math.max(0, this.col - 1); i += 1; continue; }
        if (c === '\t') { this._write('    '); i += 1; continue; }
        if (c < ' ') { i += 1; continue; }
        this._write(c);
        i += 1;
      }
      this.buf = this.buf.slice(i);
    }
    render() {
      const esc = (s) => s.replace(/[&<>]/g, (m) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[m]));
      return this.lines.map((line) => {
        const text = esc(line);
        return this.attr ? `<span class="t-${this.attr.trim().replace(/\s+/g, ' t-')}">${text}</span>` : text;
      }).join('\n');
    }
  }

  function keyInput(event) {
    const map = {
      Enter: '\r', Backspace: '\x7f', Tab: '\t',
      ArrowUp: '\x1b[A', ArrowDown: '\x1b[B', ArrowRight: '\x1b[C', ArrowLeft: '\x1b[D',
      Home: '\x1b[H', End: '\x1b[F', Delete: '\x1b[3~',
      PageUp: '\x1b[5~', PageDown: '\x1b[6~',
    };
    if (event.ctrlKey && event.key.toLowerCase() === 'c') return '\x03';
    if (event.ctrlKey && event.key.toLowerCase() === 'd') return '\x04';
    if (event.ctrlKey && event.key.toLowerCase() === 'l') return '\x0c';
    if (event.altKey && map[event.key]) return '\x1b' + map[event.key];
    if (map[event.key]) return map[event.key];
    if (event.key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey) return event.key;
    return '';
  }

  class TerminalTabs {
    constructor(api, onToast) {
      this.api = api; this.toast = onToast || (() => {});
      this.screens = new Map();
      this.cursors = new Map();
      this.selected = '';
      this.el = null;
      this.timer = null;
    }
    mount(container, t) {
      this.t = t;
      const bar = document.createElement('div');
      bar.className = 'term-bar';
      const add = document.createElement('button');
      add.type = 'button'; add.className = 'term-add';
      add.append(window.MyHandIcons.ui('plus', 'ui-i-sm'), document.createTextNode('终端'));
      add.onclick = () => this.start();
      bar.appendChild(add);
      const tabs = document.createElement('div'); tabs.className = 'term-tabs';
      bar.appendChild(tabs);
      const close = document.createElement('button');
      close.type = 'button'; close.className = 'term-hide';
      close.title = '隐藏终端 (Ctrl+J)'; close.setAttribute('aria-label', '隐藏终端');
      close.appendChild(window.MyHandIcons.ui('close', 'ui-i-sm'));
      close.onclick = () => this.hide();
      bar.appendChild(close);
      const body = document.createElement('pre');
      body.className = 'term-screen'; body.tabIndex = 0;
      body.addEventListener('keydown', (e) => {
        const data = keyInput(e);
        if (data && this.selected) {
          e.preventDefault();
          this.api('/api/workbench/terminal', 'POST', { op: 'input', id: this.selected, data }).catch((err) => this.toast(err.message));
        }
      });
      container.appendChild(bar);
      container.appendChild(body);
      this.el = { bar, tabs, body };
      this.renderTabs([]);
    }
    show() { if (this.el) this.el.bar.parentElement.classList.add('open'); this.poll(); }
    hide() { if (this.el) this.el.bar.parentElement.classList.remove('open'); }
    toggle() { if (this.el && this.el.bar.parentElement.classList.contains('open')) this.hide(); else this.show(); }
    renderTabs(terms) {
      if (!this.el) return;
      const bar = this.el.tabs;
      bar.textContent = '';
      for (const term of terms) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'term-tab' + (term.id === this.selected ? ' active' : '');
        btn.textContent = term.name || term.id.slice(0, 8);
        btn.onclick = () => { this.selected = term.id; this.renderTabs(terms); this.render(); };
        const x = document.createElement('span'); x.className = 'term-x';
        x.title = '关闭标签'; x.setAttribute('role', 'button');
        x.appendChild(window.MyHandIcons.ui('close', 'ui-i-xs'));
        x.onclick = (e) => { e.stopPropagation(); this.close(term.id); };
        btn.appendChild(x);
        bar.appendChild(btn);
      }
    }
    render() {
      if (!this.el) return;
      const screen = this.screens.get(this.selected);
      this.el.body.innerHTML = screen ? screen.render() : '';
      this.el.body.scrollTop = this.el.body.scrollHeight;
    }
    async start(name) {
      const id = window.MyHandComposer && window.MyHandComposer.sessionId();
      const data = await this.api('/api/workbench/terminal', 'POST', {
        op: 'start', session: id || '', name: name || '', rows: 30, cols: 100,
      });
      const term = data.terminal;
      this.selected = term.id;
      const screen = new Screen(); screen.feed(term.output || '');
      this.screens.set(term.id, screen);
      this.cursors.set(term.id, term.cursor || 0);
      this.show();
      await this.poll();
      this.el.body.focus();
    }
    async close(id) {
      await this.api('/api/workbench/terminal', 'POST', { op: 'close', id });
      this.screens.delete(id); this.cursors.delete(id);
      if (this.selected === id) this.selected = '';
      await this.poll();
    }
    async poll() {
      if (!this.api) return;
      try {
        const data = await this.api('/api/workbench/terminals', 'GET', null, {
          after: Math.min(...(this.cursors.size ? [...this.cursors.values()] : [0])),
        });
        const terms = data.terminals || [];
        if (!this.selected || !terms.some((x) => x.id === this.selected)) {
          this.selected = terms.length ? terms[terms.length - 1].id : '';
        }
        for (const term of terms) {
          let screen = this.screens.get(term.id);
          const before = this.cursors.get(term.id) || 0;
          if (!screen || term.reset) { screen = new Screen(); this.screens.set(term.id, screen); }
          if (term.output) screen.feed(term.output);
          this.cursors.set(term.id, term.cursor || before + (term.output || '').length);
        }
        this.renderTabs(terms);
        this.render();
      } catch (_err) { /* server restarting */ }
    }
    startPolling() {
      if (this.timer) return;
      this.timer = setInterval(() => { if (this.el && this.el.bar.parentElement.classList.contains('open')) this.poll(); }, 700);
    }
  }

  window.MyHandTerminal = { Screen, keyInput, TerminalTabs };
})();
