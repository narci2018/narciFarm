const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('narciDesktop', {
  isElectron: true,
  minimize: () => ipcRenderer.invoke('win:minimize'),
  maximize: () => ipcRenderer.invoke('win:maximize'),
  close: () => ipcRenderer.invoke('win:close'),
  isMaximized: () => ipcRenderer.invoke('win:isMaximized'),
  toggleAlwaysOnTop: () => ipcRenderer.invoke('win:toggleAlwaysOnTop'),

  getConfig: () => ipcRenderer.invoke('desktop:getConfig'),
  saveConfig: (partial) => ipcRenderer.invoke('desktop:saveConfig', partial),
  getTheme: () => ipcRenderer.invoke('desktop:getTheme'),
  setTheme: (theme) => ipcRenderer.invoke('desktop:setTheme', theme),
  getAppInfo: () => ipcRenderer.invoke('desktop:getAppInfo'),
  connectLocal: (port) => ipcRenderer.invoke('desktop:connectLocal', port),
  connectRemote: (url) => ipcRenderer.invoke('desktop:connectRemote', url),
  restartLocalBackend: () => ipcRenderer.invoke('desktop:restartLocalBackend'),
  openLauncher: () => ipcRenderer.invoke('desktop:openLauncher'),
  getServerUrl: () => ipcRenderer.invoke('desktop:getServerUrl'),

  openMirrorWindow: (serial, quality) => ipcRenderer.invoke('desktop:openMirrorWindow', serial, quality),
  openFolder: (kind) => ipcRenderer.invoke('desktop:openFolder', kind),
  openExternal: (url) => ipcRenderer.invoke('desktop:openExternal', url),

  onBackendLog: (cb) => {
    const handler = (_e, line) => cb(line);
    ipcRenderer.on('backend:log', handler);
    return () => ipcRenderer.removeListener('backend:log', handler);
  },
  onBackendStatus: (cb) => {
    const handler = (_e, status) => cb(status);
    ipcRenderer.on('backend:status', handler);
    return () => ipcRenderer.removeListener('backend:status', handler);
  },
  onThemeChanged: (cb) => {
    const handler = (_e, theme) => cb(theme);
    ipcRenderer.on('desktop:themeChanged', handler);
    return () => ipcRenderer.removeListener('desktop:themeChanged', handler);
  },
});

window.addEventListener('DOMContentLoaded', () => {
  if (!/^https?:$/i.test(window.location.protocol) || !document.body) return;

  function ensureShutdownFallback() {
    const page = document.body.querySelector('.shutdown-page');
    if (!page) return;
    setTimeout(() => {
      const curPage = document.body.querySelector('.shutdown-page');
      if (!curPage) return;

      if (!document.getElementById('desktop-titlebar') && !document.getElementById('desktop-titlebar-fallback')) {
        const isLight = document.documentElement.dataset.theme === 'light';
        const barBg = isLight ? '#ffffff' : '#11161c';
        const barFg = isLight ? '#14181f' : '#f1f5f9';
        const barBorder = isLight ? 'rgba(15,23,42,0.1)' : 'rgba(148,163,184,0.12)';
        const btnBg = isLight ? '#eef2f6' : '#1e2630';
        const mutFg = isLight ? '#5a6577' : '#8b98a9';
        const acc = isLight ? '#0f8c7e' : '#18a999';
        const bar = document.createElement('div');
        bar.id = 'desktop-titlebar-fallback';
        bar.style.cssText = `position:fixed;top:0;left:0;right:0;height:34px;background:${barBg};border-bottom:1px solid ${barBorder};display:flex;align-items:center;padding:0 10px 0 14px;gap:8px;z-index:9999;-webkit-app-region:drag;color:${barFg};font:600 12px/1 "Geist","PingFang SC","Microsoft YaHei UI",sans-serif;user-select:none;`;
        bar.innerHTML =
          `<span style="color:${acc}">narciFarm</span>` +
          '<div style="flex:1"></div>' +
          `<button type="button" id="dt-fb-launcher" style="-webkit-app-region:no-drag;background:${btnBg};color:${barFg};border:1px solid ${barBorder};border-radius:5px;padding:3px 10px;font-size:11.5px;cursor:pointer;">返回启动台</button>` +
          `<button type="button" id="dt-fb-min" title="最小化" style="-webkit-app-region:no-drag;width:28px;height:24px;border:none;border-radius:5px;background:transparent;color:${mutFg};cursor:pointer;display:inline-flex;align-items:center;justify-content:center;"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M5 12h14"/></svg></button>` +
          `<button type="button" id="dt-fb-close" title="关闭窗口" style="-webkit-app-region:no-drag;width:28px;height:24px;border:none;border-radius:5px;background:transparent;color:${mutFg};cursor:pointer;display:inline-flex;align-items:center;justify-content:center;"><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></svg></button>`;
        document.body.insertAdjacentElement('afterbegin', bar);
        const fbLauncher = document.getElementById('dt-fb-launcher');
        const fbMin = document.getElementById('dt-fb-min');
        const fbClose = document.getElementById('dt-fb-close');
        if (fbLauncher) fbLauncher.onclick = () => ipcRenderer.invoke('desktop:openLauncher');
        if (fbMin) fbMin.onclick = () => ipcRenderer.invoke('win:minimize');
        if (fbClose) fbClose.onclick = () => ipcRenderer.invoke('win:close');
      }

      if (!curPage.querySelector('.shutdown-actions')) {
        const isLight = document.documentElement.dataset.theme === 'light';
        const btnBg = isLight ? '#eef2f6' : '#1e2630';
        const btnFg = isLight ? '#14181f' : '#f1f5f9';
        const btnBorder = isLight ? 'rgba(15,23,42,0.14)' : 'rgba(148,163,184,0.2)';
        const actions = document.createElement('div');
        actions.className = 'shutdown-actions';
        actions.style.cssText = 'display:flex;align-items:center;gap:10px;margin-top:12px;';
        actions.innerHTML =
          `<button type="button" id="fb-shutdown-launcher" style="background:${btnBg};color:${btnFg};border:1px solid ${btnBorder};border-radius:7px;padding:7px 14px;font-size:12.5px;cursor:pointer;">返回启动台</button>` +
          '<button type="button" id="fb-shutdown-close" style="background:#ef4444;color:#ffffff;border:1px solid #ef4444;border-radius:7px;padding:7px 14px;font-size:12.5px;font-weight:600;cursor:pointer;">关闭窗口</button>';
        curPage.appendChild(actions);
        const lBtn = document.getElementById('fb-shutdown-launcher');
        const cBtn = document.getElementById('fb-shutdown-close');
        if (lBtn) lBtn.onclick = () => ipcRenderer.invoke('desktop:openLauncher');
        if (cBtn) cBtn.onclick = () => ipcRenderer.invoke('win:close');
      }
    }, 120);
  }

  const obs = new MutationObserver(() => ensureShutdownFallback());
  obs.observe(document.body, { childList: true });
  ensureShutdownFallback();
});
