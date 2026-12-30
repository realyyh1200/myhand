/* Human-side interface strings; never sent to the model. */
(function () {
  const ZH = {
    'app.title': 'MyHand',
    'new.chat': '新建会话', 'search': '搜索', 'activity': '动态', 'pinned': '置顶',
    'conversations': '会话', 'projects': '项目', 'settings': '设置',
    'session.menu': '会话菜单', 'overview': '工作区概览', 'side.panel': '侧栏',
    'changes': '改动', 'files': '文件', 'git': 'Git', 'preview': '预览',
    'terminal': '终端', 'tasks': '任务', 'usage': '用量', 'shortcuts': '快捷键',
    'general': '通用', 'appearance': '外观', 'models': '模型', 'context': '上下文',
    'tools': '工具', 'data': '数据', 'about': '关于', 'trash': '回收站',
    'send': '发送', 'stop': '停止', 'steer': '插话', 'attach': '附件',
    'back.latest': '回到最新', 'new.content': '有新内容',
    'no.changes': '当前会话还没有文件改动。', 'no.files': '这里还没有文件。',
    'no.preview': '打开本地文件或启动开发服务器后，在这里预览。',
    'enter.send': 'Enter 发送 · Shift+Enter 换行',
  };
  const EN = {
    'app.title': 'MyHand',
    'new.chat': 'New conversation', 'search': 'Search', 'activity': 'Activity', 'pinned': 'Pinned',
    'conversations': 'Conversations', 'projects': 'Projects', 'settings': 'Settings',
    'session.menu': 'Session menu', 'overview': 'Workspace overview', 'side.panel': 'Side panel',
    'changes': 'Changes', 'files': 'Files', 'git': 'Git', 'preview': 'Preview',
    'terminal': 'Terminal', 'tasks': 'Tasks', 'usage': 'Usage', 'shortcuts': 'Shortcuts',
    'general': 'General', 'appearance': 'Appearance', 'models': 'Models', 'context': 'Context',
    'tools': 'Tools', 'data': 'Data', 'about': 'About', 'trash': 'Trash',
    'send': 'Send', 'stop': 'Stop', 'steer': 'Steer', 'attach': 'Attach',
    'back.latest': 'Back to latest', 'new.content': 'New content',
    'no.changes': 'No file changes in this session yet.', 'no.files': 'No files here.',
    'no.preview': 'Open a file or start a dev server to preview it here.',
    'enter.send': 'Enter to send · Shift+Enter for a new line',
  };
  const lang = (navigator.language || 'zh').toLowerCase().startsWith('zh') ? 'zh' : 'en';
  const dict = lang === 'zh' ? ZH : EN;
  window.MyHandI18n = {
    lang,
    t(key, vars) {
      let text = dict[key] || EN[key] || key;
      if (vars) for (const [k, v] of Object.entries(vars)) text = text.replace(`{${k}}`, String(v));
      return text;
    },
  };
})();
