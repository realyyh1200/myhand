// Package the Electron app with fast mirror defaults; set ELECTRON_MIRROR /
// ELECTRON_BUILDER_BINARIES_MIRROR to override, or ELECTRON_DIST to reuse a local
// unpacked Electron distribution and skip the Electron download entirely.
const { spawnSync } = require('node:child_process');
const path = require('node:path');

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
