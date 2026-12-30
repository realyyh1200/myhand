// Bundle the stdlib-only Python CLI as a standalone directory with its own Python runtime.
// A Node script so the build works in plain PowerShell without sh.
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const root = path.join(__dirname, '..', '..');
const run = (command, args, env = {}) => execFileSync(command, args, {
  cwd: root, stdio: 'inherit', env: { ...process.env, ...env },
});

run('uv', ['run', '--with', 'pyinstaller', 'pyinstaller',
  '--noconfirm', '--clean', '--onedir', '--name', 'myhand',
  '--distpath', 'desktop/runtime',
  '--workpath', 'desktop/.pyinstaller',
  '--specpath', 'desktop/.pyinstaller',
  '--collect-all', 'myhand',
  '--hidden-import', 'myhand.__main__',
  'desktop/bundle_entry.py']);

// Smoke-test the bundle with an isolated home: never bake in the builder's settings.
const home = fs.mkdtempSync(path.join(os.tmpdir(), 'myhand-bundle-'));
try {
  const exe = path.join(root, 'desktop', 'runtime', 'myhand',
    process.platform === 'win32' ? 'myhand.exe' : 'myhand');
  run(exe, ['--version'], { MYHAND_HOME: home });
} finally {
  fs.rmSync(home, { recursive: true, force: true });
}
