/* Turn timeline: jump between user messages, follow latest, show new content. */
(function () {
  class Timeline {
    constructor(container, onJump) {
      this.container = container;
      this.onJump = onJump || (() => {});
      this.anchors = [];
      this.following = true;
      this.unseen = 0;
      this.bar = null;
    }
    mount() {
      const box = document.createElement('div');
      box.className = 'timeline-bar';
      box.hidden = true;
      const label = document.createElement('span');
      label.className = 'tl-label';
      const prev = document.createElement('button'); prev.type = 'button'; prev.title = '上一条用户消息 (Alt+↑)';
      prev.setAttribute('aria-label', '上一条用户消息'); prev.appendChild(window.MyHandIcons.ui('arrow-up', 'ui-i-sm'));
      const next = document.createElement('button'); next.type = 'button'; next.title = '下一条用户消息 (Alt+↓)';
      next.setAttribute('aria-label', '下一条用户消息'); next.appendChild(window.MyHandIcons.ui('arrow-down', 'ui-i-sm'));
      const latest = document.createElement('button'); latest.type = 'button'; latest.textContent = '回到最新';
      latest.onclick = () => { this.following = true; this.unseen = 0; this.onJump(-1); this.draw(); };
      prev.onclick = () => this.step(-1);
      next.onclick = () => this.step(1);
      box.append(label, prev, next, latest);
      this.container.appendChild(box);
      this.bar = { box, label };
    }
    update(items, atBottom) {
      this.anchors = [];
      (items || []).forEach((item, index) => {
        // Only genuine human input is a jump anchor; model-written "user" items are not.
        const human = item.role === 'user' && item.content
          && (item.origin === 'user' || (item.origin === undefined && typeof item.content === 'string'));
        if (human) {
          const node = this.container.querySelector(`.msg[data-index="${index}"]`);
          if (node) this.anchors.push({ index, text: window.myhandDisplayContent(item.content).slice(0, 40), node });
        }
      });
      if (!atBottom && this.following) this.following = false;
      if (atBottom) { this.following = true; this.unseen = 0; }
      else if (!this.following) this.unseen += 1;
      this.draw();
    }
    markBottom(atBottom) {
      if (atBottom) { this.following = true; this.unseen = 0; }
      else if (this.following) this.following = false;
      this.draw();
    }
    step(delta) {
      if (!this.anchors.length) return;
      const pos = this.anchors.findIndex((a) => a.index > (this.current || -1));
      const idx = delta > 0
        ? (this.current === undefined || pos < 0 ? this.anchors.length - 1 : Math.max(0, pos))
        : (this.current === undefined ? this.anchors.length - 1
          : Math.max(0, this.anchors.map((a) => a.index).lastIndexOf(this.current) - 1));
      const anchor = this.anchors[idx];
      if (!anchor) return;
      this.current = anchor.index;
      this.following = false;
      this.onJump(anchor.index);
      this.draw();
    }
    draw() {
      if (!this.bar) return;
      const count = this.anchors.length;
      this.bar.box.hidden = count === 0;
      this.bar.label.textContent = this.following
        ? `${count} 条提问 · 跟随最新`
        : `${count} 条提问 · ${this.unseen ? `有新内容 (${this.unseen})` : '已暂停跟随'}`;
      this.bar.box.classList.toggle('unseen', this.unseen > 0);
    }
  }
  window.MyHandTimeline = Timeline;
})();
