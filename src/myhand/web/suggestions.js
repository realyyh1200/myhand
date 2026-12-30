/* Next-question prediction hint: off by default, never sent automatically. */
(function () {
  class Suggestions {
    constructor(api, input, onToast) {
      this.api = api; this.input = input; this.toast = onToast || (() => {});
      this.enabled = false;
      this.text = '';
      this.turn = 0;
      this.dismissed = true;
      this.node = null;
    }
    mount(parent) {
      const hint = document.createElement('div');
      hint.className = 'next-hint'; hint.hidden = true;
      hint.title = '按 Tab 或 → 填入输入框（不会自动发送）';
      hint.onmousedown = (e) => { e.preventDefault(); this.input.focus(); };
      parent.appendChild(hint);
      this.node = hint;
    }
    setEnabled(on) { this.enabled = Boolean(on); if (!this.enabled) this.hide(); }
    async refresh(sessionId, turn) {
      if (!this.enabled || !sessionId) return;
      try {
        const data = await this.api(`/api/sessions/${encodeURIComponent(sessionId)}/suggestions`);
        const s = data.suggestion || {};
        if (s.turn !== turn || s.status !== 'ready' || !s.text) { this.hide(); return; }
        if (this.turn !== turn) { this.dismissed = false; this.turn = turn; }
        this.text = s.text;
        this.draw();
      } catch (_err) { this.hide(); }
    }
    draw() {
      if (!this.node) return;
      const show = this.enabled && !this.dismissed && !!this.text && !this.input.value.trim();
      this.node.hidden = !show;
      this.node.textContent = show ? this.text : '';
    }
    hide() { this.dismissed = true; if (this.node) { this.node.hidden = true; this.node.textContent = ''; } }
    accept() {
      if (!this.enabled || this.dismissed || !this.text) return false;
      this.input.value = this.text;
      this.hide();
      this.input.focus();
      return true;
    }
  }
  window.MyHandSuggestions = Suggestions;
})();
