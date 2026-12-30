const { contextBridge, ipcRenderer } = require('electron');

// Expose only a narrow, read-only capability set; the renderer never gets Node access.
contextBridge.exposeInMainWorld('myhandDesktop', {
  isDesktop: true,
  platform: process.platform,
  openExternal: (url) => {
    if (typeof url === 'string' && /^https?:\/\//.test(url)) {
      return ipcRenderer.invoke('myhand:open-external', url);
    }
    return Promise.resolve(false);
  },
});
