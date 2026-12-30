// Package the Electron app with fast mirror defaults; set ELECTRON_MIRROR /
// ELECTRON_BUILDER_BINARIES_MIRROR to override, or ELECTRON_DIST to reuse a local
// unpacked Electron distribution and skip the Electron download entirely.
const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');

const root = path.join(__dirname, '..', '..');
const bundle = path.join(root, 'desktop', 'runtime', 'myhand');
const bundledExe = path.join(bundle, process.platform === 'win32' ? 'myhand.exe' : 'myhand');

function assertFreshBundle() {
  if (!fs.existsSync(bundledExe)) {
    throw new Error('缺少内置 CLI 产物：请先运行 npm run bundle:cli（或 npm run dist）');
  }
  const srcRoot = path.join(root, 'src', 'myhand');
  const dstRoot = path.join(bundle, '_internal', 'myhand');
  const stale = [];
  const extensions = new Set(['.py', '.js', '.css', '.html', '.md']);
  function walk(dir) {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const from = path.join(dir, entry.name);
      if (entry.isDirectory()) { walk(from); continue; }
      if (!extensions.has(path.extname(entry.name))) continue;
      const rel = path.relative(srcRoot, from);
      const to = path.join(dstRoot, rel);
      if (!fs.existsSync(to) || fs.statSync(from).mtimeMs > fs.statSync(to).mtimeMs + 1000) {
        stale.push(rel);
      }
    }
  }
  walk(srcRoot);
  if (stale.length) {
    throw new Error(`内置 CLI 产物已过时（${stale.slice(0, 5).join(', ')}${stale.length > 5 ? ' ...' : ''}）：`
      + '请先运行 npm run bundle:cli（或 npm run dist）再打包');
  }
}

assertFreshBundle();

const args = ['exec', 'electron-builder', '--', '--publish', 'never'];
if (process.env.ELECTRON_DIST) args.push(`--config.electronDist=${process.env.ELECTRON_DIST}`);
if (process.env.ELECTRON_VERSION) args.push(`--config.electronVersion=${process.env.ELECTRON_VERSION}`);

const env = {
  ...process.env,
  ELECTRON_MIRROR: process.env.ELECTRON_MIRROR || 'https://npmmirror.com/mirrors/electron/',
  ELECTRON_BUILDER_BINARIES_MIRROR: process.env.ELECTRON_BUILDER_BINARIES_MIRROR
    || 'https://npmmirror.com/mirrors/electron-builder-binaries/',
};
const res = spawnSync('npm', args, {
  cwd: path.join(__dirname, '..'), stdio: 'inherit', env,
  shell: process.platform === 'win32',
});
process.exit(res.status == null ? 1 : res.status);
