/* Extension-to-icon map; purely visual metadata, offline. */
(function () {
  const TYPES = {
    py: ['PY', 'py'], js: ['JS', 'js'], ts: ['TS', 'ts'], tsx: ['TS', 'ts'], jsx: ['JS', 'js'],
    json: ['{}', 'json'], md: ['M↓', 'md'], txt: ['≡', 'txt'], html: ['<>', 'html'],
    htm: ['<>', 'html'], css: ['#', 'css'], scss: ['#', 'css'], sh: ['$_', 'sh'],
    yml: ['Y', 'yaml'], yaml: ['Y', 'yaml'], toml: ['T', 'cfg'], ini: ['T', 'cfg'],
    sql: ['DB', 'db'], csv: ['▦', 'data'], svg: ['◇', 'img'], png: ['▣', 'img'],
    jpg: ['▣', 'img'], jpeg: ['▣', 'img'], gif: ['▣', 'img'], webp: ['▣', 'img'],
    pdf: ['PDF', 'pdf'], zip: ['ZIP', 'arch'], gz: ['GZ', 'arch'],
    rs: ['RS', 'code'], go: ['GO', 'code'], c: ['C', 'code'], cpp: ['C+', 'code'],
    java: ['JV', 'code'], rb: ['RB', 'code'], lock: ['LK', 'cfg'],
  };
  window.MyHandIcons = {
    info(name) {
      const ext = String(name || '').split('.').pop().toLowerCase();
      const hit = TYPES[ext];
      return hit ? { glyph: hit[0], kind: hit[1] } : { glyph: '•', kind: 'file' };
    },
    span(name) {
      const info = this.info(name);
      const node = document.createElement('span');
      node.className = `fi fi-${info.kind}`;
      node.textContent = info.glyph;
      node.setAttribute('aria-hidden', 'true');
      return node;
    },
  };
})();
