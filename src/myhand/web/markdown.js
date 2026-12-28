/* Minimal, dependency-free Markdown renderer with HTML escaping (browser + Node). */
(function (root) {
  'use strict';

  function escapeHtml(text) {
    return String(text).replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    })[ch]);
  }

  function inlineMarkdown(line) {
    let text = escapeHtml(line);
    const codes = [];
    text = text.replace(/`([^`]+)`/g, (_match, code) => {
      codes.push(`<code>${code}</code>`);
      return `\u0000${codes.length - 1}\u0000`;
    });
    text = text.replace(
      /\[([^\]]+)\]\((https?:\/\/[^\s)]+|\/[^\s)]*)\)/g,
      (_match, label, url) => `<a href="${url}" target="_blank" rel="noopener noreferrer">${label}</a>`
    );
    text = text.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    text = text.replace(/(^|[^*])\*([^*]+)\*/g, '$1<em>$2</em>');
    text = text.replace(/~~([^~]+)~~/g, '<del>$1</del>');
    return text.replace(/\u0000(\d+)\u0000/g, (_match, index) => codes[Number(index)]);
  }

  function renderMarkdown(text) {
    if (text === null || text === undefined || text === '') return '';
    const lines = String(text).split(/\r?\n/);
    const html = [];
    let list = null;
    let i = 0;
    const closeList = () => {
      if (list) { html.push(`</${list}>`); list = null; }
    };
    const blockStart = (line) =>
      /^```/.test(line) || /^#{1,6}\s/.test(line) || /^>\s?/.test(line) ||
      /^\s*[-*+]\s/.test(line) || /^\s*\d+\.\s/.test(line) || /^\s*$/.test(line);

    while (i < lines.length) {
      const line = lines[i];
      const fence = line.match(/^```(\w*)\s*$/);
      if (fence) {
        closeList();
        const lang = fence[1];
        const body = [];
        i += 1;
        while (i < lines.length && !/^```\s*$/.test(lines[i])) { body.push(lines[i]); i += 1; }
        if (i < lines.length) i += 1;
        const cls = lang ? ` class="lang-${escapeHtml(lang)}"` : '';
        html.push(`<pre><code${cls}>${escapeHtml(body.join('\n'))}</code></pre>`);
        continue;
      }
      if (/^\s*$/.test(line)) { closeList(); i += 1; continue; }
      const heading = line.match(/^(#{1,6})\s+(.*)$/);
      if (heading) {
        closeList();
        const level = heading[1].length;
        html.push(`<h${level}>${inlineMarkdown(heading[2])}</h${level}>`);
        i += 1;
        continue;
      }
      if (/^\s*([-*_])\1{2,}\s*$/.test(line)) { closeList(); html.push('<hr>'); i += 1; continue; }
      const quote = line.match(/^>\s?(.*)$/);
      if (quote) { closeList(); html.push(`<blockquote>${inlineMarkdown(quote[1])}</blockquote>`); i += 1; continue; }
      const ul = line.match(/^\s*[-*+]\s+(.*)$/);
      const ol = line.match(/^\s*\d+\.\s+(.*)$/);
      if (ul || ol) {
        const kind = ul ? 'ul' : 'ol';
        if (list !== kind) { closeList(); html.push(`<${kind}>`); list = kind; }
        html.push(`<li>${inlineMarkdown((ul || ol)[1])}</li>`);
        i += 1;
        continue;
      }
      closeList();
      const paragraph = [line];
      i += 1;
      while (i < lines.length && !blockStart(lines[i])) { paragraph.push(lines[i]); i += 1; }
      html.push(`<p>${paragraph.map(inlineMarkdown).join('<br>')}</p>`);
    }
    closeList();
    return html.join('');
  }

  const api = { escapeHtml, renderMarkdown };
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else root.MyHandMarkdown = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
