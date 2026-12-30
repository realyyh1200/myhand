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
  window.myhandDisplayContent = function (content) {
    const text = content == null ? '' : String(content);
    if (!text.startsWith('<context>\n<environment>\n')) return text;
    const endTag = '\n</context>\n\n';
    const end = text.indexOf(endTag);
    return end < 0 ? text : text.slice(end + endTag.length);
  };
})();
