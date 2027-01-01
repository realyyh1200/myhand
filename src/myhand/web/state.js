/* Human UI state: localStorage plus batched sync to /api/workbench/state. */
(function () {
  const boot = window.myhandSavedState || {};
  const KEY = 'myhand-ui';
  const client = (() => {
    try {
      let id = localStorage.getItem('myhand-client');
      if (!id) { id = Math.random().toString(36).slice(2) + Date.now().toString(36); localStorage.setItem('myhand-client', id); }
      return id;
    } catch (_err) { return 'anonymous'; }
  })();

  let local = {};
  try { local = JSON.parse(localStorage.getItem(KEY) || '{}') || {}; } catch (_err) { local = {}; }
  const cache = Object.assign({}, boot, local);
  let seq = 0;
  let timer = null;
  let api = null;

  function persist() {
    try { localStorage.setItem(KEY, JSON.stringify(local)); } catch (_err) { /* quota */ }
  }

  function flush() {
    timer = null;
    if (!api || !Object.keys(local).length) return;
    const changes = local;
    local = {};
    seq += 1;
    api('/api/workbench/state', 'POST', { changes, client, seq })
      .then((data) => { if (data && data.state) Object.assign(cache, data.state); })
      .catch(() => { Object.assign(local, changes); persist(); });
  }

  function set(key, value) {
    if (value === undefined) return;
    cache[key] = value;
    local[key] = value;
    persist();
    if (timer) clearTimeout(timer);
    timer = setTimeout(flush, 250);
  }

  function get(key, fallback) {
    const value = cache[key];
    return value === undefined ? fallback : value;
  }

  window.MyHandState = {
    init(fn) { api = fn; },
    get, set, flush,
    all() { return Object.assign({}, cache); },
    client: () => client,
  };

  /* The injected <context> block is for the model, not the human chat view. */
  function contentParts(content) {
    if (!Array.isArray(content)) {
      return { text: content == null ? '' : String(content), images: [] };
    }
    const texts = [];
    const images = [];
    for (const part of content) {
      if (typeof part === 'string') { texts.push(part); continue; }
      if (!part || typeof part !== 'object') continue;
      const type = part.type;
      if (type === 'text' || type === 'input_text') {
        texts.push(String(part.text || ''));
      } else if (type === 'image_url' || type === 'input_image' || type === 'image') {
        let url = '';
        let mime = 'image';
        if (type === 'image') {
          const source = part.source || {};
          if (source.type === 'base64' && source.data) {
            mime = String(source.media_type || 'image/png');
            url = `data:${mime};base64,${source.data}`;
          } else if (source.type === 'url' && source.url) {
            url = String(source.url);
          }
        } else {
          const ref = part.image_url;
          url = typeof ref === 'string' ? ref : (ref && (ref.url || ref.data)) || '';
          if (typeof url !== 'string') url = '';
        }
        if (!url) continue;
        const match = /^data:([^;]+);base64,/.exec(url);
        if (match) mime = match[1];
        else if (part.mime) mime = String(part.mime);
        images.push({ mime, url });
      }
    }
    return { text: texts.join(''), images };
  }

  window.myhandDisplayContent = function (content) {
    const text = contentParts(content).text;
    if (!text.startsWith('<context>\n<environment>\n')) return text;
    const endTag = '\n</context>\n\n';
    const end = text.indexOf(endTag);
    return end < 0 ? text : text.slice(end + endTag.length);
  };
  window.myhandContentImages = function (content) {
    return contentParts(content).images;
  };
})();
