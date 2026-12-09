const { app, BrowserWindow, Tray, Menu, ipcMain, shell } = require('electron');
const path = require('path');
const fs = require('fs');
const http = require('http');
const https = require('https');
const net = require('net');
const { spawn, spawnSync } = require('child_process');

const pkg = require('./package.json');
const IS_CLIENT_ONLY = pkg.narciRole === 'client' || process.argv.includes('--client') || process.env.NARCI_CLIENT_ONLY === '1';
if (IS_CLIENT_ONLY && !app.isPackaged) {
  app.setName('narcifarm-client');
  app.setPath('userData', path.join(app.getPath('appData'), 'narcifarm-client'));
}

const REPO_ROOT = path.resolve(__dirname, '..');
const ICON_PATH = path.join(__dirname, 'assets', 'icon.png');
const LAUNCHER_HTML = path.join(__dirname, 'renderer', 'launcher.html');

function getDataRoot() {
  if (app.isPackaged) {
    return process.env.PORTABLE_EXECUTABLE_DIR || path.join(app.getPath('userData'), 'farm-data');
  }
  return REPO_ROOT;
}

function findBundledBackendExe() {
  const candidates = [];
  if (app.isPackaged && process.resourcesPath) {
    candidates.push(path.join(process.resourcesPath, 'backend', 'narci-backend.exe'));
  }
  candidates.push(path.join(REPO_ROOT, 'build_stage', 'backend', 'narci-backend.exe'));
  return candidates.find((p) => fs.existsSync(p)) || null;
}

let mainWindow = null;
let tray = null;
let backendProc = null;
let isQuitting = false;
let activeServerUrl = 'http://127.0.0.1:8555';
const mirrorWindows = new Map();

function configPath() {
  return path.join(app.getPath('userData'), 'desktop-config.json');
}

function loadConfig() {
  const defaults = IS_CLIENT_ONLY
    ? {
        mode: 'remote',
        theme: 'dark',
        host: '127.0.0.1',
        port: 8555,
        remotePort: 8555,
        protocol: 'http',
        remoteUrl: 'http://127.0.0.1:8555',
        autoConnect: true,
        recentUrls: ['http://127.0.0.1:8555'],
      }
    : {
        mode: 'local',
        theme: 'dark',
        host: '127.0.0.1',
        port: 8555,
        remotePort: 8555,
        protocol: 'http',
        remoteUrl: 'http://127.0.0.1:8555',
        autoConnect: true,
        recentUrls: [],
      };
  try {
    const raw = fs.readFileSync(configPath(), 'utf-8');
    const parsed = { ...defaults, ...JSON.parse(raw) };
    if (IS_CLIENT_ONLY) parsed.mode = 'remote';
    return parsed;
  } catch (_e) {
    return defaults;
  }
}

function saveConfig(partial) {
  const next = { ...loadConfig(), ...(partial || {}) };
  try {
    fs.mkdirSync(path.dirname(configPath()), { recursive: true });
    fs.writeFileSync(configPath(), JSON.stringify(next, null, 2), 'utf-8');
  } catch (_e) {}
  return next;
}

function sendLog(line) {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send('backend:log', String(line));
  }
}

function sendStatus(payload) {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send('backend:status', payload);
  }
}

function checkServerHealth(baseUrl, timeoutMs = 1800) {
  return new Promise((resolve) => {
    let parsed;
    try {
      parsed = new URL('/api/version', baseUrl);
    } catch (_e) {
      resolve({ ok: false, error: 'URL 格式无效' });
      return;
    }
    const lib = parsed.protocol === 'https:' ? https : http;
    const req = lib.get(parsed, { timeout: timeoutMs }, (res) => {
      let body = '';
      res.on('data', (c) => { body += c; });
      res.on('end', () => {
        if (res.statusCode === 200) {
          try {
            const data = JSON.parse(body);
            resolve({ ok: true, version: data.version || '' });
          } catch (_e) {
            resolve({ ok: true, version: '' });
          }
        } else {
          resolve({ ok: false, error: `HTTP ${res.statusCode}` });
        }
      });
    });
    req.on('timeout', () => { req.destroy(); resolve({ ok: false, error: '连接超时' }); });
    req.on('error', (err) => resolve({ ok: false, error: err.message }));
  });
}

function stopLocalBackend() {
  if (!backendProc) return;
  const proc = backendProc;
  backendProc = null;
  try {
    if (process.platform === 'win32') {
      spawnSync('taskkill', ['/pid', String(proc.pid), '/f', '/t'], { windowsHide: true });
    } else {
      proc.kill('SIGTERM');
    }
  } catch (_e) {}
}

function decodeLogLine(buf) {
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(buf);
  } catch (_e) {
    try {
      return new TextDecoder('gb18030').decode(buf);
    } catch (_e2) {
      return buf.toString('utf-8');
    }
  }
}

function attachLineStream(stream, onLine) {
  if (!stream) return;
  let pending = Buffer.alloc(0);
  stream.on('data', (chunk) => {
    pending = Buffer.concat([pending, chunk]);
    let idx;
    while ((idx = pending.indexOf(0x0a)) !== -1) {
      let lineBuf = pending.subarray(0, idx);
      if (lineBuf.length > 0 && lineBuf[lineBuf.length - 1] === 0x0d) {
        lineBuf = lineBuf.subarray(0, lineBuf.length - 1);
      }
      pending = pending.subarray(idx + 1);
      const line = decodeLogLine(lineBuf).trimEnd();
      if (line) onLine(line);
    }
  });
  stream.on('close', () => {
    if (pending.length > 0) {
      const line = decodeLogLine(pending).trimEnd();
      if (line) onLine(line);
      pending = Buffer.alloc(0);
    }
  });
}

function spawnBackend(port) {
  const bundledExe = app.isPackaged ? findBundledBackendExe() : null;
  const dataRoot = getDataRoot();
  const env = {
    ...process.env,
    PYTHONUNBUFFERED: '1',
    PYTHONUTF8: '1',
    PYTHONIOENCODING: 'utf-8',
  };

  let cmd;
  let args;
  let cwd;
  if (bundledExe) {
    const dataDir = path.join(dataRoot, 'data');
    const capturesDir = path.join(dataRoot, 'captures');
    const reportsDir = path.join(dataRoot, 'reports');
    fs.mkdirSync(dataDir, { recursive: true });
    fs.mkdirSync(capturesDir, { recursive: true });
    fs.mkdirSync(reportsDir, { recursive: true });
    env.NARCI_DATA_DIR = dataDir;
    env.NARCI_CAPTURES_DIR = capturesDir;
    env.NARCI_REPORTS_DIR = reportsDir;
    cmd = bundledExe;
    args = ['--host', '127.0.0.1', '--port', String(port), '--no-browser', '--no-tray'];
    cwd = path.dirname(bundledExe);
  } else {
    const isWin = process.platform === 'win32';
    cmd = isWin ? 'py' : 'python3';
    args = isWin
      ? ['-3', '-m', 'uvicorn', 'narci.main:app', '--host', '127.0.0.1', '--port', String(port)]
      : ['-m', 'uvicorn', 'narci.main:app', '--host', '127.0.0.1', '--port', String(port)];
    cwd = REPO_ROOT;
  }

  sendLog(`[desktop] 启动本地后端: ${cmd} ${args.join(' ')}`);
  const proc = spawn(cmd, args, { cwd, windowsHide: true, env });

  attachLineStream(proc.stdout, sendLog);
  attachLineStream(proc.stderr, sendLog);
  proc.on('error', (err) => {
    sendLog(`[desktop] 进程启动错误 (${cmd}): ${err.message}`);
    if (cmd === 'py') {
      sendLog('[desktop] 尝试回退 python 命令...');
      backendProc = spawn('python', ['-m', 'uvicorn', 'narci.main:app', '--host', '127.0.0.1', '--port', String(port)], {
        cwd: REPO_ROOT,
        windowsHide: true,
        env,
      });
    }
  });
  proc.on('exit', (code) => {
    sendLog(`[desktop] 后端进程退出 (code=${code})`);
    if (backendProc === proc) backendProc = null;
    sendStatus({ running: false, code });
  });
  return proc;
}

function isPortFree(port) {
  return new Promise((resolve) => {
    const srv = net.createServer();
    srv.unref();
    srv.once('error', () => resolve(false));
    srv.listen(port, '127.0.0.1', () => {
      srv.close(() => resolve(true));
    });
  });
}

function checkStitchWebUI(baseUrl, timeoutMs = 1500) {
  return new Promise((resolve) => {
    let parsed;
    try {
      parsed = new URL('/', baseUrl);
    } catch (_e) {
      resolve(false);
      return;
    }
    const lib = parsed.protocol === 'https:' ? https : http;
    const req = lib.get(parsed, { timeout: timeoutMs }, (res) => {
      let body = '';
      res.on('data', (c) => { body += c; });
      res.on('end', () => resolve(res.statusCode === 200 && body.includes('design-tokens.css')));
    });
    req.on('timeout', () => { req.destroy(); resolve(false); });
    req.on('error', () => resolve(false));
  });
}

async function ensureLocalBackend(port) {
  const initialUrl = `http://127.0.0.1:${port}`;
  const existing = await checkServerHealth(initialUrl);
  if (existing.ok && (await checkStitchWebUI(initialUrl))) {
    sendLog(`[desktop] 检测到端口 ${port} 已有运行中的新版 narciFarm 服务 (v${existing.version || '?'})`);
    activeServerUrl = initialUrl;
    sendStatus({ running: true, external: true, url: initialUrl, version: existing.version });
    return { ok: true, url: initialUrl, port, external: true, version: existing.version };
  }

  if (!(await isPortFree(port))) {
    sendLog(`[desktop] 端口 ${port} 已被其他程序占用`);
    return { ok: false, error: `端口 ${port} 已被其他程序占用，请先关闭占用该端口的程序后再重试` };
  }

  if (backendProc) stopLocalBackend();
  backendProc = spawnBackend(port);

  for (let i = 0; i < 45; i++) {
    if (!backendProc) break;
    await new Promise((r) => setTimeout(r, 500));
    const probe = await checkServerHealth(initialUrl, 1200);
    if (probe.ok) {
      activeServerUrl = initialUrl;
      sendLog(`[desktop] 本地服务已就绪: ${initialUrl}`);
      sendStatus({ running: true, external: false, url: initialUrl, version: probe.version });
      return { ok: true, url: initialUrl, port, external: false, version: probe.version };
    }
  }
  return { ok: false, error: `本地服务在端口 ${port} 启动超时，请查看右侧日志` };
}

function loadLauncher(manual = false) {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.loadFile(LAUNCHER_HTML, manual ? { query: { manual: '1' } } : undefined);
  }
}

function getThemeBg(theme) {
  return theme === 'light' ? '#F6F8FA' : '#0B0E11';
}

function broadcastTheme(theme) {
  const clean = theme === 'light' ? 'light' : 'dark';
  const bg = getThemeBg(clean);
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.setBackgroundColor(bg);
    mainWindow.webContents.send('desktop:themeChanged', clean);
  }
  mirrorWindows.forEach((win) => {
    if (win && !win.isDestroyed()) {
      win.setBackgroundColor(bg);
      win.webContents.send('desktop:themeChanged', clean);
    }
  });
}

function createMainWindow() {
  const cfg = loadConfig();
  mainWindow = new BrowserWindow({
    width: 1440,
    height: 900,
    minWidth: 1024,
    minHeight: 680,
    title: IS_CLIENT_ONLY ? 'narciFarm Client' : 'narciFarm Desktop',
    frame: false,
    backgroundColor: getThemeBg(cfg.theme),
    icon: ICON_PATH,
    show: false,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });

  mainWindow.once('ready-to-show', () => mainWindow.show());
  loadLauncher(false);

  mainWindow.webContents.on('did-fail-load', (_e, errorCode, errorDesc, validatedURL) => {
    if (errorCode !== -3 && validatedURL && /^https?:\/\//i.test(validatedURL)) {
      sendLog(`[desktop] 页面加载失败 (${errorCode} ${errorDesc}): ${validatedURL}`);
      loadLauncher(true);
    }
  });

  mainWindow.on('closed', () => {
    mainWindow = null;
  });
}

function openMirrorWindow(serial, quality = 'medium') {
  const key = String(serial);
  const existing = mirrorWindows.get(key);
  if (existing && !existing.isDestroyed()) {
    existing.focus();
    return { ok: true, reused: true };
  }

  const cfg = loadConfig();
  const win = new BrowserWindow({
    width: 410,
    height: 820,
    minWidth: 320,
    minHeight: 520,
    frame: false,
    backgroundColor: getThemeBg(cfg.theme),
    icon: ICON_PATH,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });

  const targetUrl = `${activeServerUrl}/static/mirror-popout.html?serial=${encodeURIComponent(key)}&quality=${encodeURIComponent(quality)}&desktop=1`;
  win.loadURL(targetUrl);
  mirrorWindows.set(key, win);
  win.on('closed', () => mirrorWindows.delete(key));
  return { ok: true, reused: false };
}

function createTray() {
  try {
    tray = new Tray(ICON_PATH);
  } catch (_e) {
    return;
  }
  const template = IS_CLIENT_ONLY
    ? [
        {
          label: '显示客户端窗口',
          click: () => {
            if (!mainWindow) createMainWindow();
            else { mainWindow.show(); mainWindow.focus(); }
          },
        },
        { label: '在浏览器打开 WebUI', click: () => shell.openExternal(activeServerUrl) },
        {
          label: '切换服务端地址',
          click: () => {
            loadLauncher(true);
            if (mainWindow) mainWindow.show();
          },
        },
        { type: 'separator' },
        {
          label: '退出 narciFarm Client',
          click: () => {
            isQuitting = true;
            app.quit();
          },
        },
      ]
    : [
        {
          label: '显示主控制台',
          click: () => {
            if (!mainWindow) createMainWindow();
            else { mainWindow.show(); mainWindow.focus(); }
          },
        },
        { label: '在浏览器打开 WebUI', click: () => shell.openExternal(activeServerUrl) },
        {
          label: '切换服务 / 启动台',
          click: () => {
            loadLauncher(true);
            if (mainWindow) mainWindow.show();
          },
        },
        { type: 'separator' },
        { label: '打开截图目录', click: () => openManagedFolder('captures') },
        { label: '打开报告目录', click: () => openManagedFolder('reports') },
        { type: 'separator' },
        {
          label: '退出 narciFarm',
          click: () => {
            isQuitting = true;
            app.quit();
          },
        },
      ];
  const menu = Menu.buildFromTemplate(template);
  tray.setToolTip(IS_CLIENT_ONLY ? 'narciFarm Client' : 'narciFarm Desktop');
  tray.setContextMenu(menu);
  tray.on('double-click', () => {
    if (mainWindow) { mainWindow.show(); mainWindow.focus(); }
  });
}

function openManagedFolder(kind) {
  const root = getDataRoot();
  const allowed = {
    captures: path.join(root, 'captures'),
    reports: path.join(root, 'reports'),
    data: path.join(root, 'data'),
  };
  const dir = allowed[kind];
  if (!dir) return { ok: false, error: '未知目录' };
  fs.mkdirSync(dir, { recursive: true });
  shell.openPath(dir);
  return { ok: true, path: dir };
}

function registerIpc() {
  ipcMain.handle('win:minimize', (e) => {
    BrowserWindow.fromWebContents(e.sender)?.minimize();
  });
  ipcMain.handle('win:maximize', (e) => {
    const win = BrowserWindow.fromWebContents(e.sender);
    if (!win) return false;
    if (win.isMaximized()) win.unmaximize();
    else win.maximize();
    return win.isMaximized();
  });
  ipcMain.handle('win:close', (e) => {
    BrowserWindow.fromWebContents(e.sender)?.close();
  });
  ipcMain.handle('win:isMaximized', (e) => {
    return !!BrowserWindow.fromWebContents(e.sender)?.isMaximized();
  });
  ipcMain.handle('win:toggleAlwaysOnTop', (e) => {
    const win = BrowserWindow.fromWebContents(e.sender);
    if (!win) return false;
    const next = !win.isAlwaysOnTop();
    win.setAlwaysOnTop(next);
    return next;
  });

  ipcMain.handle('desktop:getConfig', () => loadConfig());
  ipcMain.handle('desktop:saveConfig', (_e, partial) => saveConfig(partial));
  ipcMain.handle('desktop:getTheme', () => (loadConfig().theme === 'light' ? 'light' : 'dark'));
  ipcMain.handle('desktop:setTheme', (_e, theme) => {
    const clean = theme === 'light' ? 'light' : 'dark';
    saveConfig({ theme: clean });
    broadcastTheme(clean);
    return clean;
  });
  ipcMain.handle('desktop:getServerUrl', () => activeServerUrl);
  ipcMain.handle('desktop:getAppInfo', () => ({
    isClientOnly: IS_CLIENT_ONLY,
    version: pkg.version || '0.10.0',
    appName: IS_CLIENT_ONLY ? 'narciFarm Client' : 'narciFarm Desktop',
  }));

  ipcMain.handle('desktop:connectLocal', async (_e, port) => {
    if (IS_CLIENT_ONLY) {
      return { ok: false, error: '当前为纯客户端模式，不启动本地服务端' };
    }
    const p = Math.max(1024, Math.min(65535, Number(port) || 8555));
    saveConfig({ mode: 'local', port: p });
    const res = await ensureLocalBackend(p);
    if (res.ok && mainWindow && !mainWindow.isDestroyed()) {
      const target = new URL(res.url);
      if (loadConfig().theme === 'light') target.searchParams.set('theme', 'light');
      await mainWindow.loadURL(target.toString());
    }
    return res;
  });

  ipcMain.handle('desktop:connectRemote', async (_e, rawUrl) => {
    let clean = String(rawUrl || '').trim().replace(/\/+$/, '');
    if (!clean) {
      return { ok: false, error: '请输入服务端 IP / 主机和端口' };
    }
    if (!/^https?:\/\//i.test(clean)) {
      clean = `http://${clean}`;
    }
    let parsed;
    try {
      parsed = new URL(clean);
    } catch (_e) {
      return { ok: false, error: '服务端地址格式无效，请检查 IP 和端口' };
    }
    clean = parsed.origin;
    sendLog(`[desktop] 探测服务端节点: ${clean}`);
    const probe = await checkServerHealth(clean, 3500);
    if (!probe.ok) {
      return { ok: false, error: `无法连接服务端 ${clean}：${probe.error}，请确认服务端已启动且 IP/端口正确` };
    }
    activeServerUrl = clean;
    const cfg = loadConfig();
    const recent = [clean, ...(cfg.recentUrls || []).filter((u) => u !== clean)].slice(0, 6);
    const parsedPort = Number(parsed.port) || (parsed.protocol === 'https:' ? 443 : 80);
    saveConfig({
      mode: 'remote',
      remoteUrl: clean,
      host: parsed.hostname,
      remotePort: parsedPort,
      protocol: parsed.protocol.replace(':', ''),
      recentUrls: recent,
    });
    if (mainWindow && !mainWindow.isDestroyed()) {
      const target = new URL(clean);
      if (loadConfig().theme === 'light') target.searchParams.set('theme', 'light');
      await mainWindow.loadURL(target.toString());
    }
    return { ok: true, url: clean, version: probe.version };
  });

  ipcMain.handle('desktop:restartLocalBackend', async () => {
    if (IS_CLIENT_ONLY) {
      return { ok: false, error: '当前为纯客户端模式，不托管本地服务端' };
    }
    const cfg = loadConfig();
    stopLocalBackend();
    return ensureLocalBackend(cfg.port || 8555);
  });

  ipcMain.handle('desktop:openLauncher', () => {
    loadLauncher(true);
  });

  ipcMain.handle('desktop:openMirrorWindow', (_e, serial, quality) => {
    return openMirrorWindow(serial, quality);
  });

  ipcMain.handle('desktop:openFolder', (_e, kind) => openManagedFolder(kind));

  ipcMain.handle('desktop:openExternal', (_e, url) => {
    if (/^https?:\/\//i.test(String(url || ''))) {
      shell.openExternal(String(url));
      return true;
    }
    return false;
  });
}

const gotSingleInstanceLock = app.requestSingleInstanceLock();
if (!gotSingleInstanceLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      if (mainWindow.isMinimized()) mainWindow.restore();
      mainWindow.show();
      mainWindow.focus();
    } else {
      createMainWindow();
    }
  });

  app.whenReady().then(() => {
    registerIpc();
    createTray();
    createMainWindow();

    app.on('activate', () => {
      if (BrowserWindow.getAllWindows().length === 0) createMainWindow();
    });
  });
}

app.on('before-quit', () => {
  isQuitting = true;
  stopLocalBackend();
});

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin' || isQuitting) {
    app.quit();
  }
});
