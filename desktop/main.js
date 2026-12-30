// Thin desktop window around `myhand web --background --json`.
// The bundled CLI starts the local service in the chosen project folder; sessions,
// settings and credentials stay in ~/.myhand, shared with the CLI.
const { app, BrowserWindow, Menu, dialog, ipcMain, shell } = require('electron');
const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');

let win = null;
let address = null;

function statePath() { return path.join(app.getPath('userData'), 'state.json'); }
function readState() {
  try {
    const data = JSON.parse(fs.readFileSync(statePath(), 'utf8'));
    return data && typeof data === 'object' ? data : {};
  } catch { return {}; }
}
function remember(changes) {
  try {
    fs.mkdirSync(path.dirname(statePath()), { recursive: true });
    fs.writeFileSync(statePath(), JSON.stringify({ ...readState(), ...changes }) + '\n');
  } catch { /* best effort */ }
}
function defaultFolder() {
  const saved = readState().folder;
  if (saved && fs.existsSync(saved)) return saved;
  return os.homedir();
}
function findCli() {
  if (process.env.MYHAND_BIN) return process.env.MYHAND_BIN;
  const exe = process.platform === 'win32' ? 'myhand.exe' : 'myhand';
  if (app.isPackaged) {
    const bundled = path.join(process.resourcesPath || __dirname, 'myhand', exe);
    if (fs.existsSync(bundled)) return bundled;
  }
  for (const candidate of [
    path.join(__dirname, '..', '.venv', 'Scripts', exe),
    path.join(__dirname, '..', '.venv', 'bin', 'myhand'),
  ]) {
    if (fs.existsSync(candidate)) return candidate;
  }
  return 'myhand';
}
function originOf(url) {
  try { return new URL(url).origin; } catch { return ''; }
}
function daemonState() {
  try {
    return JSON.parse(fs.readFileSync(path.join(process.env.MYHAND_HOME || path.join(os.homedir(), '.myhand'), 'web.json'), 'utf8'));
  } catch { return {}; }
}
function pingUrl(url) {
  return new Promise((resolve) => {
    if (!url) { resolve(false); return; }
    try {
      const target = new URL(url);
      target.pathname = '/api/ping';
      const req = http.get(target.toString(), (res) => { res.resume(); resolve(true); });
      req.on('error', () => resolve(false));
      req.setTimeout(1000, () => { req.destroy(); resolve(false); });
    } catch { resolve(false); }
  });
}
async function stopExistingDaemon() {
  const url = address || daemonState().url;
  if (!url) return;
  try {
    const target = new URL(url);
    target.pathname = '/api/shutdown';
    const req = http.get(target.toString(), () => {});
    req.on('error', () => {});
    req.setTimeout(2000, () => req.destroy());
  } catch { /* service may already be gone */ }
  for (let i = 0; i < 30 && await pingUrl(url); i++) {
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  address = null;
}

function startServer(cwd) {
  const bin = findCli();
  const res = spawnSync(bin, ['web', '--background', '--json'], {
    cwd, encoding: 'utf8', timeout: 45000, windowsHide: true,
  });
  if (res.error || res.status !== 0) {
    const detail = String(res.stderr || res.error || '').trim().split('\n').slice(-3).join('\n');
    dialog.showErrorBox('MyHand', `无法启动本地服务：\n${detail}\n\n请确认已安装 Git for Windows，或检查 %USERPROFILE%\\.myhand\\web.log。`);
    return null;
  }
  for (const line of String(res.stdout || '').trim().split('\n').reverse()) {
    try {
      const data = JSON.parse(line);
      if (data.url && /^http:\/\/127\.0\.0\.1:\d+\/\?token=/.test(data.url)) return data.url;
    } catch { /* try previous line */ }
  }
  dialog.showErrorBox('MyHand', '本地服务没有返回可用地址，请检查 %USERPROFILE%\\.myhand\\web.log。');
  return null;
}

async function restartService(folder) {
  await stopExistingDaemon();
  address = startServer(folder);
  if (address && win) win.loadURL(address);
  return Boolean(address);
}

function buildMenu() {
  const template = [{
    label: '文件',
    submenu: [
      { label: '打开文件夹…', accelerator: 'CmdOrCtrl+O', click: () => pickFolder() },
      { label: '设置…', accelerator: 'CmdOrCtrl+,', click: () => win && win.webContents.send('myhand:command', 'settings') },
      { type: 'separator' },
      { role: 'reload', label: '重新加载' },
      ...(!app.isPackaged ? [{ role: 'toggleDevTools', label: '开发者工具', accelerator: 'CmdOrCtrl+Shift+I' }] : []),
      { role: 'quit', label: '退出' },
    ],
  }];
  Menu.setApplicationMenu(process.platform === 'win32' ? Menu.buildFromTemplate(template) : null);
}

async function pickFolder() {
  const result = await dialog.showOpenDialog(win, {
    title: '选择项目文件夹', properties: ['openDirectory'], defaultPath: defaultFolder(),
  });
  if (result.canceled || !result.filePaths.length) return '';
  const folder = result.filePaths[0];
  const previous = readState().folder;
  remember({ folder });
  if (folder !== previous) await restartService(folder);
  return folder;
}

function createWindow() {
  const saved = readState();
  win = new BrowserWindow({
    width: saved.width || 1200,
    height: saved.height || 820,
    x: saved.x, y: saved.y,
    minWidth: 640, minHeight: 480,
    show: false,
    title: 'MyHand',
    backgroundColor: '#16181d',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });
  win.once('ready-to-show', () => {
    win.show();
    if (!app.isPackaged && process.env.MYHAND_DEVTOOLS === '1') {
      win.webContents.openDevTools({ mode: 'detach' });
    }
  });
  win.on('close', () => {
    const bounds = win.getBounds();
    remember({ width: bounds.width, height: bounds.height, x: bounds.x, y: bounds.y });
  });
  win.on('closed', () => { win = null; });
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https?:\/\//.test(url)) { shell.openExternal(url); return { action: 'deny' }; }
    return { action: 'deny' };
  });
  win.webContents.on('will-navigate', (event, url) => {
    if (originOf(url) !== originOf(address)) { event.preventDefault(); shell.openExternal(url); }
  });
  stopExistingDaemon().then(() => {
    address = startServer(defaultFolder());
    if (address) {
      win.loadURL(address);
      buildMenu();
    } else app.quit();
  });
}

if (!app.requestSingleInstanceLock()) { app.quit(); }
else {
  app.on('second-instance', () => {
    if (win) { if (win.isMinimized()) win.restore(); win.focus(); }
    else createWindow();
  });
  ipcMain.handle('myhand:open-external', (_e, url) => {
    if (typeof url === 'string' && /^https?:\/\//.test(url)) return shell.openExternal(url);
    return false;
  });
  ipcMain.handle('myhand:pick-folder', (event) => {
    if (!win || event.sender !== win.webContents) return '';
    return pickFolder();
  });
  ipcMain.handle('myhand:last-folder', (event) => {
    if (!win || event.sender !== win.webContents) return '';
    return readState().folder || '';
  });
  app.whenReady().then(() => {
    createWindow();
    app.on('activate', () => { if (!win) createWindow(); });
  });
  app.on('window-all-closed', () => { if (process.platform !== 'darwin') app.quit(); });
  app.on('before-quit', () => { stopExistingDaemon(); });
}
