(function () {
  'use strict';
  const desk = window.narciDesktop;
  const $ = (id) => document.getElementById(id);
  const isManualReturn = new URLSearchParams(window.location.search).get('manual') === '1';

  let currentMode = 'local';
  let isClientOnly = false;
  let autoTimer = null;
  let connecting = false;
  const THEME_MOON = '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/></svg>';
  const THEME_SUN = '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.93 4.93l1.41 1.41m11.32 11.32 1.41 1.41M2 12h2m16 0h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>';

  function applyLauncherTheme(theme, syncMain = true) {
    const clean = theme === 'light' ? 'light' : 'dark';
    document.documentElement.dataset.theme = clean;
    try { localStorage.setItem('narciFarm.theme', clean); } catch (_e) {}
    const btn = $('btn-launcher-theme');
    if (btn) {
      const isLight = clean === 'light';
      btn.innerHTML =
        `<span class="ts-seg${!isLight ? ' active' : ''}" style="pointer-events:none">${THEME_MOON}<span>深色</span></span>` +
        `<span class="ts-seg${isLight ? ' active' : ''}" style="pointer-events:none">${THEME_SUN}<span>浅白</span></span>`;
      btn.title = isLight ? '当前：浅白主题（点击切换深色）' : '当前：深色主题（点击切换浅白）';
    }
    if (syncMain && desk && typeof desk.setTheme === 'function') {
      desk.setTheme(clean).catch(() => {});
    }
  }

  function appendLog(line) {
    const el = $('boot-log');
    if (!el) return;
    el.textContent += '\n' + line;
    el.scrollTop = el.scrollHeight;
  }

  function setBanner(msg, kind = '') {
    const b = $('connect-status');
    if (!b) return;
    b.textContent = msg;
    b.className = 'status-banner' + (kind ? ' ' + kind : '');
  }

  function setTeleState(label, dotKind) {
    $('tele-state').textContent = label;
    $('tele-dot').className = 'dot' + (dotKind ? ' ' + dotKind : '');
  }

  function setMode(mode) {
    currentMode = isClientOnly || mode === 'remote' ? 'remote' : 'local';
    $('mode-local').classList.toggle('active', currentMode === 'local');
    $('mode-remote').classList.toggle('active', currentMode === 'remote');
    $('panel-local').classList.toggle('hidden', currentMode !== 'local');
    $('panel-remote').classList.toggle('hidden', currentMode !== 'remote');
    $('btn-connect').textContent = currentMode === 'local' ? '启动并进入控制台' : (isClientOnly ? '连接服务端' : '连接远程中心');
  }

  function applyRemoteUrlToInputs(rawUrl) {
    let clean = String(rawUrl || '').trim();
    if (!clean) return;
    if (!/^https?:\/\//i.test(clean)) clean = `http://${clean}`;
    try {
      const u = new URL(clean);
      $('remote-proto').value = u.protocol === 'https:' ? 'https' : 'http';
      $('remote-host').value = u.hostname || '127.0.0.1';
      $('remote-port').value = u.port || (u.protocol === 'https:' ? 443 : 8555);
    } catch (_e) {}
  }

  function maybeSplitHostInput() {
    const val = $('remote-host').value.trim();
    if (/^https?:\/\//i.test(val) || /^[^:\s]+:\d+$/.test(val)) {
      applyRemoteUrlToInputs(val);
    }
  }

  function getRemoteTargetUrl() {
    maybeSplitHostInput();
    const proto = $('remote-proto').value === 'https' ? 'https' : 'http';
    const host = $('remote-host').value.trim() || '127.0.0.1';
    const port = Math.max(1, Math.min(65535, Number($('remote-port').value) || 8555));
    return `${proto}://${host}:${port}`;
  }

  function cancelAuto() {
    if (autoTimer) {
      clearTimeout(autoTimer);
      autoTimer = null;
      $('btn-cancel-auto').classList.add('hidden');
      setBanner('已暂停自动连接，请核对配置后手动点击连接');
    }
  }

  async function doConnect() {
    if (connecting || !desk) return;
    cancelAuto();
    connecting = true;
    $('btn-connect').disabled = true;
    setTeleState('CONNECTING', 'busy');

    try {
      const remoteUrl = getRemoteTargetUrl();
      await desk.saveConfig({
        mode: currentMode,
        port: Number($('local-port').value) || 8555,
        protocol: $('remote-proto').value,
        host: $('remote-host').value.trim() || '127.0.0.1',
        remotePort: Number($('remote-port').value) || 8555,
        remoteUrl,
        autoConnect: $('auto-connect').checked,
      });

      let res;
      if (currentMode === 'local') {
        const port = Number($('local-port').value) || 8555;
        setBanner(`正在检查并启动本地服务 (127.0.0.1:${port})...`);
        res = await desk.connectLocal(port);
      } else {
        setBanner(`正在连接服务端 (${remoteUrl})...`);
        res = await desk.connectRemote(remoteUrl);
      }

      if (res && res.ok) {
        setTeleState('ONLINE', 'live');
        setBanner(`已连接: ${res.url}`, 'ok');
      } else {
        setTeleState('ERROR', 'err');
        setBanner((res && res.error) || '连接失败', 'error');
      }
    } catch (e) {
      setTeleState('ERROR', 'err');
      setBanner(e.message || String(e), 'error');
    } finally {
      connecting = false;
      $('btn-connect').disabled = false;
    }
  }

  $('win-min').onclick = () => desk && desk.minimize();
  $('win-close').onclick = () => desk && desk.close();
  const themeBtn = $('btn-launcher-theme');
  if (themeBtn) {
    applyLauncherTheme(document.documentElement.dataset.theme || 'dark', false);
    themeBtn.onclick = () => {
      cancelAuto();
      applyLauncherTheme(document.documentElement.dataset.theme === 'light' ? 'dark' : 'light', true);
    };
  }
  $('mode-local').onclick = () => { cancelAuto(); setMode('local'); };
  $('mode-remote').onclick = () => { cancelAuto(); setMode('remote'); };
  $('btn-connect').onclick = doConnect;
  $('btn-cancel-auto').onclick = cancelAuto;
  $('btn-clear-log').onclick = () => { $('boot-log').textContent = '[desktop] 日志已清空'; };
  $('btn-folder-captures').onclick = () => desk && desk.openFolder('captures');
  $('btn-folder-reports').onclick = () => desk && desk.openFolder('reports');
  $('btn-folder-data').onclick = () => desk && desk.openFolder('data');

  ['remote-proto', 'remote-host', 'remote-port', 'local-port'].forEach((id) => {
    const el = $(id);
    if (!el) return;
    el.addEventListener('focus', cancelAuto);
    el.addEventListener('input', () => {
      cancelAuto();
      if (id === 'remote-host') maybeSplitHostInput();
    });
    el.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        doConnect();
      }
    });
  });

  $('auto-connect').onchange = () => {
    if (desk) desk.saveConfig({ autoConnect: $('auto-connect').checked });
    if (!$('auto-connect').checked) cancelAuto();
  };

  if (desk) {
    desk.onBackendLog((line) => appendLog(line));
    desk.onBackendStatus((st) => {
      if (st && st.running) setTeleState('ONLINE', 'live');
      else if (st && st.running === false) setTeleState('STOPPED', 'err');
    });
    if (typeof desk.onThemeChanged === 'function') {
      desk.onThemeChanged((t) => applyLauncherTheme(t, false));
    }

    Promise.all([
      typeof desk.getAppInfo === 'function' ? desk.getAppInfo() : Promise.resolve({ isClientOnly: false }),
      desk.getConfig(),
    ]).then(([info, cfg]) => {
      applyLauncherTheme(cfg.theme || document.documentElement.dataset.theme || 'dark', false);
      isClientOnly = !!(info && info.isClientOnly);
      if (isClientOnly) {
        document.title = 'narciFarm Client';
        $('tb-app-name').textContent = 'narciFarm Client';
        $('tb-app-tag').textContent = 'CLIENT';
        $('launcher-eyebrow').textContent = 'REMOTE CLIENT CONSOLE';
        $('launcher-headline').textContent = '连接 narciFarm 服务端';
        $('launcher-subcopy').textContent = '纯桌面客户端模式（不启动本地后端服务）。默认连接 127.0.0.1:8555，可自由修改目标服务端 IP 与端口。';
        $('mode-switch').classList.add('hidden');
        $('panel-local').classList.add('hidden');
        $('quick-links').classList.add('hidden');
        $('boot-log').textContent = '[client] 纯客户端模式就绪，等待连接服务端...';
      }

      setMode(isClientOnly ? 'remote' : (cfg.mode || 'local'));
      $('local-port').value = cfg.port || 8555;
      if (cfg.remoteUrl) {
        applyRemoteUrlToInputs(cfg.remoteUrl);
      } else {
        $('remote-proto').value = cfg.protocol === 'https' ? 'https' : 'http';
        $('remote-host').value = cfg.host || '127.0.0.1';
        $('remote-port').value = cfg.remotePort || 8555;
      }
      $('auto-connect').checked = cfg.autoConnect !== false;

      const recBox = $('recent-list');
      recBox.innerHTML = '';
      const recUrls = Array.isArray(cfg.recentUrls) ? [...cfg.recentUrls] : [];
      if (isClientOnly && !recUrls.includes('http://127.0.0.1:8555')) {
        recUrls.unshift('http://127.0.0.1:8555');
      }
      recUrls.forEach((u) => {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'chip-btn';
        b.textContent = u;
        b.onclick = () => {
          cancelAuto();
          applyRemoteUrlToInputs(u);
        };
        recBox.appendChild(b);
      });

      if (cfg.autoConnect !== false && !isManualReturn) {
        $('btn-cancel-auto').classList.remove('hidden');
        setBanner('将在 1.2 秒后自动接入设备农场服务...');
        autoTimer = setTimeout(doConnect, 1200);
      } else if (isManualReturn) {
        setBanner('请核对服务端地址与端口后点击连接');
      }
    });
  } else {
    setBanner('非 Electron 环境：请通过 desktop 目录运行 npm start', 'error');
  }
})();
