const { contextBridge, ipcRenderer } = require('electron');

// Expose only a narrow capability set; the renderer never gets Node access.
contextBridge.exposeInMainWorld('myhandDesktop', {
  isDesktop: true,
  platform: process.platform,
  openExternal: (url) => {
    if (typeof url === 'string' && /^https?:\/\//.test(url)) {
      return ipcRenderer.invoke('myhand:open-external', url);
    }
    return Promise.resolve(false);
  },
  pickFolder: () => ipcRenderer.invoke('myhand:pick-folder'),
  lastFolder: () => ipcRenderer.invoke('myhand:last-folder'),
  onCommand: (cb) => {
    if (typeof cb === 'function') ipcRenderer.on('myhand:command', (_e, cmd) => cb(cmd));
  },
});
