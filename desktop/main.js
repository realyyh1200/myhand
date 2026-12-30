// Thin desktop shell around `myhand web --background --json`.
// No agent logic lives here. The server outlives the window and exits when idle;
// sessions, settings and credentials stay in ~/.myhand, shared with the CLI.
const { app, BrowserWindow, Menu, dialog, ipcMain, shell } = require('electron');
const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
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
function cli() { return process.env.MYHAND_BIN || 'myhand'; }

function startServer() {
  const attempts = [
    [cli(), ['web', '--background', '--json']],
    [process.execPath, ['-m', 'myhand', 'web', '--background', '--json']],
  ];
  for (const [command, args] of attempts) {
    const res = spawnSync(command, args, { encoding: 'utf8', timeout: 30000 });
    if (res.error || res.status !== 0) continue;
    try {
      const data = JSON.parse(String(res.stdout || '').trim().split('\n').pop());
      if (data.url) return data.url;
    } catch { /* try next */ }
  }
  dialog.showErrorBox('MyHand', '无法启动本地服务，请确认已安装 myhand CLI。');
  return null;
}

function createWindow() {
  const saved = readState();
  win = new BrowserWindow({
    width: saved.width || 1200,
    height: saved.height || 820,
    x: saved.x, y: saved.y,
    title: 'MyHand',
    webPreferences: { preload: path.join(__dirname, 'preload.js'), contextIsolation: true, nodeIntegration: false },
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
    if (address && !url.startsWith(address)) { event.preventDefault(); shell.openExternal(url); }
  });
  address = startServer();
  if (address) win.loadURL(address);
  else app.quit();
}

if (!app.requestSingleInstanceLock()) { app.quit(); }
else {
  app.on('second-instance', () => {
    if (win) { if (win.isMinimized()) win.restore(); win.focus(); }
    else createWindow();
  });
  ipcMain.handle('myhand:open-external', (_e, url) => shell.openExternal(url));
  app.whenReady().then(() => {
    Menu.setApplicationMenu(null);
    createWindow();
    app.on('activate', () => { if (!win) createWindow(); });
  });
  app.on('window-all-closed', () => { if (process.platform !== 'darwin') app.quit(); });
}
