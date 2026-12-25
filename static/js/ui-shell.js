/* narciFarm Stitch UI Shell (Additive Layer)
 * - Enforces SVG icons in place of emoji strings injected by app.js
 * - Provides collapsible nav rail / fleet sidebar, fleet filter & bulk selection
 * - Segmented sub-tabs for dense workspaces (batch / devtools / ops)
 * - Global Command Palette (Ctrl+K / Cmd+K)
 * - Standalone Pop-out Mirror & Electron IPC integration
 */
(function () {
  'use strict';

  const SVG = {
    moon: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/></svg>',
    sun: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.93 4.93l1.41 1.41m11.32 11.32 1.41 1.41M2 12h2m16 0h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>',
    warn: '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3Z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>',
    edit: '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M17 3a2.85 2.83 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5Z"/></svg>',
    trash: '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M3 6h18"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6"/><path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/></svg>',
    popout: '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>',
  };

  const WORKSPACE_META = {
    overview: ['设备总览', '实时快照监控、单机投屏与设备预约管理'],
    broadcast: ['群控广播', 'MASTER 主控同步分发与快捷文本按键群发'],
    batch: ['批量与托管', '批量 APK/文件分发、快捷运维、Device Owner MDM 与弱网模拟'],
    captures: ['截图库', '服务端 captures 目录历史截屏归档'],
    scenario: ['场景编排', '多步骤自动化流程编排、变量注入、图像模板与运行控制'],
    schedule: ['定时调度', '支持 interval / daily / cron 表达式的周期性任务调度'],
    reports: ['测试报告', '自动化执行报告归档与 JSON / HTML / JUnit XML 导出'],
    console: ['ADB 控制台', '单设备交互式 ADB Shell 命令行'],
    apps: ['应用管理', '已安装第三方应用检索、启动、强停与卸载'],
    devtools: ['开发工具', '控件树拾取器、OCR 识别、步骤插件、性能采样与文件管理'],
    monitor: ['健康监控', '设备电量/温度/存储/内存巡检与企微/钉钉/飞书告警通知'],
    ops: ['运营矩阵', '账号库、内容库、错峰分发、互动情感分析、竞品采集与 A/B 测试'],
    reg: ['自动注册', '邮箱池管理、TikTok 自动填表收码与 Human-in-the-loop 人工验证接管'],
    stats: ['使用统计', '设备利用率排行、用户使用时长、CSV 导出与打印报表'],
    team: ['团队与节点', '用户权限、分布式 Agent 节点与设备分区隔离'],
    logs: ['实时日志', 'WebSocket 实时聚合服务事件流与诊断输出'],
  };

  // 1) Replace emojis injected dynamically by app.js with crisp SVGs & segmented theme pills
  function renderThemePill(btn, isLight) {
    if (!btn) return;
    const want = isLight ? 'light' : 'dark';
    if (btn.dataset.svgTheme === want && btn.querySelector('.ts-seg')) {
      return;
    }
    btn.dataset.svgTheme = want;
    btn.innerHTML =
      `<span class="ts-seg${!isLight ? ' active' : ''}" style="pointer-events:none">${SVG.moon}<span>深色</span></span>` +
      `<span class="ts-seg${isLight ? ' active' : ''}" style="pointer-events:none">${SVG.sun}<span>浅白</span></span>`;
    btn.title = isLight ? '当前：浅白主题（点击切换深色）' : '当前：深色主题（点击切换浅白）';
  }

  let themeSyncReady = !window.narciDesktop;

  function setAppTheme(theme, syncElectron = true) {
    const clean = theme === 'light' ? 'light' : 'dark';
    document.documentElement.dataset.theme = clean;
    try { localStorage.setItem('narciFarm.theme', clean); } catch (e) {}
    syncThemeIcon(syncElectron);
  }

  function syncThemeIcon(syncElectron = true) {
    const isLight = document.documentElement.dataset.theme === 'light';
    const want = isLight ? 'light' : 'dark';
    ['btn-theme', 'login-theme-btn', 'dt-theme-btn'].forEach((id) => {
      renderThemePill(document.getElementById(id), isLight);
    });
    if (syncElectron && themeSyncReady && window.narciDesktop && typeof window.narciDesktop.setTheme === 'function') {
      if (document.documentElement.dataset.electronSyncedTheme !== want) {
        document.documentElement.dataset.electronSyncedTheme = want;
        window.narciDesktop.setTheme(want).catch(() => {});
      }
    }
  }

  function installSvgObservers() {
    syncThemeIcon();
    const loginThemeBtn = document.getElementById('login-theme-btn');
    if (loginThemeBtn) {
      loginThemeBtn.onclick = () => setAppTheme(document.documentElement.dataset.theme === 'light' ? 'dark' : 'light');
    }

    const themeObs = new MutationObserver(() => syncThemeIcon(true));
    themeObs.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });

    const btnTheme = document.getElementById('btn-theme');
    if (btnTheme) {
      new MutationObserver(() => syncThemeIcon(false))
        .observe(btnTheme, { childList: true, characterData: true });
    }

    const confirmIcon = document.getElementById('confirm-icon');
    if (confirmIcon) {
      const syncWarn = () => {
        if (confirmIcon.querySelector('svg') && confirmIcon.childNodes.length === 1) return;
        confirmIcon.innerHTML = SVG.warn;
      };
      syncWarn();
      new MutationObserver(syncWarn).observe(confirmIcon, { childList: true, characterData: true });
    }

    const devList = document.getElementById('device-list');
    if (devList) {
      const upgradeList = () => {
        devList.querySelectorAll('li').forEach((li) => {
          const editBtn = li.querySelector('button:not(.btn-del-dev)');
          if (editBtn && !editBtn.querySelector('svg')) {
            editBtn.innerHTML = SVG.edit;
            editBtn.classList.add('icon-only');
          }
          const cb = li.querySelector('.device-cb');
          const serial = cb ? cb.value : '';
          if (serial && serial.startsWith('apk:') && !li.querySelector('.apk-badge')) {
            const badge = document.createElement('span');
            badge.className = 'apk-badge';
            badge.title = '免 ADB 伴侣 APK 接入';
            badge.textContent = 'APK';
            const anchor = li.querySelector('.dserial') || li.querySelector('.dmeta') || cb;
            if (anchor && anchor.parentNode) {
              anchor.parentNode.insertBefore(badge, anchor.nextSibling);
            } else {
              li.appendChild(badge);
            }
          }
          if (serial && serial.startsWith('ios:') && !li.querySelector('.ios-badge')) {
            const badge = document.createElement('span');
            badge.className = 'ios-badge';
            badge.title = 'iOS WDA / DeviceKit 接入';
            badge.textContent = 'iOS';
            const anchor = li.querySelector('.dserial') || li.querySelector('.dmeta') || cb;
            if (anchor && anchor.parentNode) {
              anchor.parentNode.insertBefore(badge, anchor.nextSibling);
            } else {
              li.appendChild(badge);
            }
          }
          if (serial && !li.querySelector('.btn-del-dev')) {
            const delBtn = document.createElement('button');
            delBtn.type = 'button';
            delBtn.className = 'btn small icon-only btn-del-dev';
            delBtn.title = '移除此设备记录';
            delBtn.innerHTML = SVG.trash;
            delBtn.onclick = async (e) => {
              e.stopPropagation();
              const isOnline = !!li.querySelector('.dstate.device');
              if (isOnline && typeof showConfirm === 'function') {
                const ok = await showConfirm({
                  title: '移除设备',
                  message: `设备 ${serial} 当前在线，确定要移除并断开连接？`,
                  okText: '确定移除',
                  danger: true,
                });
                if (!ok) return;
              }
              try {
                const headers = typeof AuthToken !== 'undefined' && AuthToken.get()
                  ? { Authorization: 'Bearer ' + AuthToken.get() }
                  : {};
                const resp = await fetch(`/api/devices/${encodeURIComponent(serial)}`, { method: 'DELETE', headers });
                if (!resp.ok) throw new Error(`${resp.status} ${await resp.text()}`);
                if (typeof toast === 'function') toast(`已移除设备 ${serial}`, 'ok');
                if (typeof refreshDevices === 'function') refreshDevices(true);
              } catch (err) {
                if (typeof toast === 'function') toast(`移除失败: ${err.message || err}`, 'error');
              }
            };
            li.appendChild(delBtn);
          }
        });
        updateSelectedBadge();
        applyFleetFilter();
      };
      new MutationObserver(upgradeList).observe(devList, { childList: true });
      devList.addEventListener('change', updateSelectedBadge);
    }

    const devGrid = document.getElementById('device-grid');
    if (devGrid) {
      const upgradeGrid = () => {
        devGrid.querySelectorAll('.device-card').forEach((card) => {
          const serial = card.dataset.serial;
          const meta = card.querySelector('.meta');
          if (!meta || !serial || meta.querySelector('.btn-popout-card')) return;
          const btn = document.createElement('button');
          btn.className = 'btn small icon-only btn-popout-card';
          btn.title = '独立窗口投屏';
          btn.innerHTML = SVG.popout;
          btn.onclick = (e) => {
            e.stopPropagation();
            openDetachedMirror(serial);
          };
          meta.appendChild(btn);
        });
      };
      new MutationObserver(upgradeGrid).observe(devGrid, { childList: true });
    }
  }

  function updateSelectedBadge() {
    const pill = document.getElementById('fleet-selected-count');
    if (!pill) return;
    const count = document.querySelectorAll('#device-list .device-cb:checked').length;
    pill.textContent = `${count} 已选`;
  }

  function applyFleetFilter() {
    const inp = document.getElementById('fleet-search');
    const q = (inp ? inp.value : '').trim().toLowerCase();
    document.querySelectorAll('#device-list li').forEach((li) => {
      const text = li.textContent.toLowerCase();
      li.style.display = !q || text.includes(q) ? '' : 'none';
    });
  }

  // 2) Workspace Header & Rail / Fleet Controls
  function bindShellControls() {
    const rail = document.getElementById('nav-rail');
    const fleet = document.getElementById('fleet-sidebar');
    const btnRail = document.getElementById('btn-toggle-rail');
    const btnFleet = document.getElementById('btn-toggle-fleet');

    if (btnRail && rail) {
      if (localStorage.getItem('narciFarm.railCollapsed') === '1') rail.classList.add('collapsed');
      btnRail.onclick = () => {
        rail.classList.toggle('collapsed');
        try { localStorage.setItem('narciFarm.railCollapsed', rail.classList.contains('collapsed') ? '1' : '0'); } catch (e) {}
      };
    }
    if (btnFleet && fleet) {
      if (localStorage.getItem('narciFarm.fleetCollapsed') === '1') fleet.classList.add('collapsed');
      btnFleet.onclick = () => {
        fleet.classList.toggle('collapsed');
        try { localStorage.setItem('narciFarm.fleetCollapsed', fleet.classList.contains('collapsed') ? '1' : '0'); } catch (e) {}
      };
    }

    const search = document.getElementById('fleet-search');
    if (search) search.addEventListener('input', applyFleetFilter);

    const selOnline = document.getElementById('fleet-sel-online');
    if (selOnline) {
      selOnline.onclick = () => {
        document.querySelectorAll('#device-list li').forEach((li) => {
          const dot = li.querySelector('.dstate.device');
          const cb = li.querySelector('.device-cb');
          if (dot && cb && !cb.checked) {
            cb.checked = true;
            cb.dispatchEvent(new Event('change', { bubbles: true }));
          }
        });
        updateSelectedBadge();
      };
    }

    const selClear = document.getElementById('fleet-sel-clear');
    if (selClear) {
      selClear.onclick = () => {
        document.querySelectorAll('#device-list .device-cb:checked').forEach((cb) => {
          cb.checked = false;
          cb.dispatchEvent(new Event('change', { bubbles: true }));
        });
        updateSelectedBadge();
      };
    }

    const pruneBtn = document.getElementById('fleet-prune-offline');
    if (pruneBtn) {
      pruneBtn.onclick = async () => {
        pruneBtn.disabled = true;
        try {
          const r = await API.post('/api/devices/prune_offline', { include_local_ghosts: true });
          const n = r.count || 0;
          if (typeof toast === 'function') {
            toast(n ? `已清理 ${n} 台离线/无效设备` : '当前没有需要清理的离线或无效设备', n ? 'ok' : 'info');
          }
          if (typeof refreshDevices === 'function') refreshDevices(true);
        } catch (err) {
          if (typeof toast === 'function') toast(`清理失败: ${err.message || err}`, 'error');
        } finally {
          pruneBtn.disabled = false;
        }
      };
    }

    const autoPruneChk = document.getElementById('fleet-auto-prune');
    if (autoPruneChk) {
      if (typeof API !== 'undefined') {
        API.get('/api/devices/lan_info')
          .then((info) => { autoPruneChk.checked = !!info.auto_prune_offline; })
          .catch(() => {});
      }
      autoPruneChk.onchange = async () => {
        const next = !!autoPruneChk.checked;
        try {
          const r = await API.put('/api/devices/lan_settings', { auto_prune_offline: next });
          autoPruneChk.checked = !!r.auto_prune_offline;
          if (typeof toast === 'function') toast(r.auto_prune_offline ? '已开启自动清理离线设备' : '已关闭自动清理离线设备', 'ok');
        } catch (err) {
          autoPruneChk.checked = !next;
          if (typeof toast === 'function') toast(`保存失败: ${err.message || err}`, 'error');
        }
      };
    }

    // Update workspace title when switching tabs
    document.querySelectorAll('.tab[data-tab]').forEach((tab) => {
      tab.addEventListener('click', () => updateWorkspaceHeader(tab.dataset.tab));
    });
  }

  function updateWorkspaceHeader(tabName) {
    const meta = WORKSPACE_META[tabName];
    if (!meta) return;
    const t = document.getElementById('ws-active-title');
    const s = document.getElementById('ws-active-sub');
    if (t) t.textContent = meta[0];
    if (s) s.textContent = meta[1];
  }

  // 3) Segmented Sub-Tabs inside dense workspaces
  function bindSubTabs() {
    document.querySelectorAll('.sub-tabs[data-subnav]').forEach((bar) => {
      const pane = bar.closest('.tabpane');
      if (!pane) return;
      bar.querySelectorAll('.sub-tab-btn').forEach((btn) => {
        btn.addEventListener('click', () => {
          const target = btn.dataset.subtarget;
          bar.querySelectorAll('.sub-tab-btn').forEach((b) => b.classList.toggle('active', b === btn));
          pane.querySelectorAll('.pane-card[data-subtab]').forEach((card) => {
            const show = target === 'all' || card.dataset.subtab === target;
            card.classList.toggle('hidden', !show);
          });
        });
      });
    });
  }

  // 4) Standalone / Electron Pop-out Mirror
  function openDetachedMirror(serial) {
    if (!serial) return;
    const qEl = document.getElementById('mm-quality');
    const quality = (qEl && qEl.value) || 'medium';
    if (window.narciDesktop && typeof window.narciDesktop.openMirrorWindow === 'function') {
      window.narciDesktop.openMirrorWindow(serial, quality);
      return;
    }
    const url = `/static/mirror-popout.html?serial=${encodeURIComponent(serial)}&quality=${encodeURIComponent(quality)}`;
    window.open(url, `narci_mirror_${serial}`, 'width=430,height=840,resizable=yes');
  }

  function bindPopoutButton() {
    const btn = document.getElementById('mm-popout');
    if (btn) {
      btn.onclick = () => {
        const title = (document.getElementById('mm-title') || {}).textContent || '';
        const serial = title.replace(/^投屏\s*/, '').trim();
        if (serial) openDetachedMirror(serial);
      };
    }

    const audioBtn = document.getElementById('mm-audio-toggle');
    if (audioBtn) {
      const syncAudioBtn = (on) => {
        const span = audioBtn.querySelector('span');
        if (span) span.textContent = on ? '声音开' : '已静音';
        audioBtn.classList.toggle('primary', !on);
      };
      const initMuted = (typeof localStorage !== 'undefined' && localStorage.getItem('narciFarm.audioMuted') === '1');
      syncAudioBtn(!initMuted);
      audioBtn.onclick = () => {
        const m = typeof Mirror !== 'undefined' ? Mirror._latest : null;
        let on;
        if (m && typeof m.toggleAudio === 'function') {
          on = m.toggleAudio();
        } else {
          const prevMuted = (typeof localStorage !== 'undefined' && localStorage.getItem('narciFarm.audioMuted') === '1');
          on = prevMuted;
          try { localStorage.setItem('narciFarm.audioMuted', on ? '0' : '1'); } catch (_e) {}
        }
        syncAudioBtn(on);
      };
    }
  }

  // 5) Command Palette (Ctrl+K)
  function bindCommandPalette() {
    const modal = document.getElementById('cmd-palette');
    const input = document.getElementById('cmd-input');
    const list = document.getElementById('cmd-list');
    const trigger = document.getElementById('btn-cmd-palette');
    if (!modal || !input || !list) return;

    let items = [];
    let selectedIdx = 0;

    function buildCommands() {
      const cmds = [];
      document.querySelectorAll('.tab[data-tab]').forEach((tab) => {
        if (tab.classList.contains('hidden')) return;
        const label = (tab.querySelector('.nav-label') || tab).textContent.trim();
        cmds.push({
          title: label,
          kind: '工作区',
          search: `${label} ${tab.dataset.tab}`.toLowerCase(),
          run: () => tab.click(),
        });
      });
      document.querySelectorAll('#device-list li').forEach((li) => {
        const cb = li.querySelector('.device-cb');
        const model = (li.querySelector('.dmodel') || {}).textContent || '';
        if (!cb) return;
        const serial = cb.value;
        cmds.push({
          title: `投屏设备 ${serial}${model ? ' · ' + model : ''}`,
          kind: '设备',
          search: `${serial} ${model} mirror`.toLowerCase(),
          run: () => {
            if (typeof window.openMirror === 'function') window.openMirror(serial);
            else openDetachedMirror(serial);
          },
        });
      });
      cmds.push(
        { title: '刷新设备列表', kind: '动作', search: 'refresh devices 刷新', run: () => document.getElementById('btn-refresh')?.click() },
        { title: '扫描局域网 ADB', kind: '动作', search: 'scan lan 扫描', run: () => document.getElementById('btn-scan')?.click() },
        { title: '局域网扫描网段与无线直连设置', kind: '动作', search: 'lan cidr wifi tcpip connect 网段 直连', run: () => document.getElementById('btn-scan-opts')?.click() },
        { title: 'USB 一键转 Wi-Fi 无线调试', kind: '动作', search: 'usb wifi tcpip 无线', run: () => window.__openLanScanTab?.('usb') },
        { title: 'Android 11+ 无线调试配对码配对', kind: '动作', search: 'pair wireless 无线 配对', run: () => window.__openLanScanTab?.('pair') },
        { title: '免 ADB 伴侣 APK 扫码接入', kind: '动作', search: 'apk companion qr mobile 无障碍 免adb 小米 扫码', run: () => window.__openLanScanTab?.('apk') },
        { title: 'iOS 设备群控接入 (WDA / DeviceKit / USB)', kind: '动作', search: 'ios iphone ipad wda devicekit apple 苹果', run: () => window.__openLanScanTab?.('ios') },
        { title: '清理离线与无效设备记录', kind: '动作', search: 'prune clean offline delete 清理 离线 移除', run: () => document.getElementById('fleet-prune-offline')?.click() },
        { title: '切换深色 / 浅白主题', kind: '动作', search: 'theme dark light 主题 浅白', run: () => document.getElementById('btn-theme')?.click() }
      );
      return cmds;
    }

    function render() {
      const q = input.value.trim().toLowerCase();
      const all = buildCommands();
      items = q ? all.filter((c) => c.search.includes(q)) : all.slice(0, 12);
      if (selectedIdx >= items.length) selectedIdx = Math.max(0, items.length - 1);
      list.innerHTML = '';
      if (!items.length) {
        list.innerHTML = '<li class="cmd-item"><span class="hint">无匹配结果</span></li>';
        return;
      }
      items.forEach((c, idx) => {
        const li = document.createElement('li');
        li.className = 'cmd-item' + (idx === selectedIdx ? ' selected' : '');
        li.innerHTML = `<span class="cmd-item-title"></span><span class="cmd-item-kind"></span>`;
        li.querySelector('.cmd-item-title').textContent = c.title;
        li.querySelector('.cmd-item-kind').textContent = c.kind;
        li.onclick = () => { close(); c.run(); };
        list.appendChild(li);
      });
    }

    function open() {
      modal.classList.remove('hidden');
      input.value = '';
      selectedIdx = 0;
      render();
      setTimeout(() => input.focus(), 10);
    }

    function close() {
      modal.classList.add('hidden');
    }

    if (trigger) trigger.onclick = open;
    modal.addEventListener('click', (e) => { if (e.target === modal) close(); });
    input.addEventListener('input', () => { selectedIdx = 0; render(); });
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') { close(); return; }
      if (e.key === 'ArrowDown') { e.preventDefault(); selectedIdx = Math.min(items.length - 1, selectedIdx + 1); render(); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); selectedIdx = Math.max(0, selectedIdx - 1); render(); }
      else if (e.key === 'Enter' && items[selectedIdx]) { e.preventDefault(); const fn = items[selectedIdx].run; close(); fn(); }
    });

    document.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        if (modal.classList.contains('hidden')) open(); else close();
      }
    });
  }

  // 6) Electron Desktop Shell Integration
  function initDesktopBridge() {
    const desk = window.narciDesktop;
    if (!desk) return;
    document.body.classList.add('is-electron');
    const bar = document.getElementById('desktop-titlebar');
    const barTemplateHtml = bar ? bar.outerHTML : '';
    const bind = (id, fn) => { const el = document.getElementById(id); if (el && fn) el.onclick = fn; };

    function bindTitlebarControls() {
      const curBar = document.getElementById('desktop-titlebar');
      if (!curBar) return;
      curBar.classList.remove('hidden');

      const urlSpan = document.getElementById('dt-server-url');
      if (urlSpan && typeof desk.getServerUrl === 'function') {
        desk.getServerUrl().then((u) => { if (u) urlSpan.textContent = u.replace(/^https?:\/\//, ''); }).catch(() => {});
      }

      if (typeof desk.getAppInfo === 'function') {
        desk.getAppInfo().then((info) => {
          if (info && info.isClientOnly) {
            const nameEl = curBar.querySelector('.dt-brand > span:first-of-type');
            const badgeEl = curBar.querySelector('.dt-badge');
            if (nameEl) nameEl.textContent = 'narciFarm Client';
            if (badgeEl) badgeEl.textContent = 'CLIENT';
            const capBtn = document.getElementById('dt-open-captures');
            const repBtn = document.getElementById('dt-open-reports');
            if (capBtn) capBtn.classList.add('hidden');
            if (repBtn) repBtn.classList.add('hidden');
          }
        }).catch(() => {});
      }

      bind('dt-min-btn', () => desk.minimize());
      bind('dt-max-btn', () => desk.maximize());
      bind('dt-close-btn', () => desk.close());
      bind('dt-switch-server', () => desk.openLauncher());
      bind('dt-theme-btn', () => setAppTheme(document.documentElement.dataset.theme === 'light' ? 'dark' : 'light'));
      bind('dt-open-web', () => {
        if (typeof desk.getServerUrl === 'function' && typeof desk.openExternal === 'function') {
          desk.getServerUrl().then((u) => { if (u) desk.openExternal(u); }).catch(() => {});
        }
      });
      bind('dt-open-captures', () => desk.openFolder('captures'));
      bind('dt-open-reports', () => desk.openFolder('reports'));
      syncThemeIcon(false);

      const pinBtn = document.getElementById('dt-pin-btn');
      if (pinBtn && typeof desk.toggleAlwaysOnTop === 'function') {
        pinBtn.onclick = async () => {
          const pinned = await desk.toggleAlwaysOnTop();
          pinBtn.classList.toggle('pinned', !!pinned);
        };
      }
    }

    function enhanceShutdownPage() {
      const page = document.body.querySelector('.shutdown-page');
      if (!page) return;
      if (!document.getElementById('desktop-titlebar') && barTemplateHtml) {
        document.body.insertAdjacentHTML('afterbegin', barTemplateHtml);
        bindTitlebarControls();
      }
      const iconEl = page.querySelector('.shutdown-icon');
      if (iconEl && !iconEl.querySelector('svg')) {
        iconEl.innerHTML = '<svg width="40" height="40" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M18.36 6.64a9 9 0 1 1-12.73 0"/><line x1="12" y1="2" x2="12" y2="12"/></svg>';
      }
      if (!page.querySelector('.shutdown-actions')) {
        const actions = document.createElement('div');
        actions.className = 'shutdown-actions';
        actions.innerHTML =
          '<button type="button" class="btn" id="shutdown-open-launcher">返回启动台</button>' +
          '<button type="button" class="btn danger" id="shutdown-close-win">关闭窗口</button>';
        page.appendChild(actions);
        bind('shutdown-open-launcher', () => desk.openLauncher());
        bind('shutdown-close-win', () => desk.close());
      }
    }

    if (typeof desk.getTheme === 'function') {
      desk.getTheme().then((t) => {
        themeSyncReady = true;
        if (t === 'light' || t === 'dark') {
          document.documentElement.dataset.electronSyncedTheme = t;
          setAppTheme(t, false);
        }
      }).catch(() => { themeSyncReady = true; });
    } else {
      themeSyncReady = true;
    }
    if (typeof desk.onThemeChanged === 'function') {
      desk.onThemeChanged((t) => {
        if (t === 'light' || t === 'dark') {
          document.documentElement.dataset.electronSyncedTheme = t;
          setAppTheme(t, false);
        }
      });
    }

    bindTitlebarControls();
    enhanceShutdownPage();
    if (typeof MutationObserver !== 'undefined') {
      const shutdownObs = new MutationObserver(() => enhanceShutdownPage());
      shutdownObs.observe(document.body, { childList: true });
    }
  }

  // 7) LAN Scan Options & Direct Wi-Fi Connect Modal
  function bindLanScanModal() {
    const trigger = document.getElementById('btn-scan-opts');
    const modal = document.getElementById('lan-scan-modal');
    if (!trigger || !modal) return;

    const chipsEl = document.getElementById('lan-detected-chips');
    const cidrInp = document.getElementById('lan-cidr-input');
    const portInp = document.getElementById('lan-port-input');
    const directInp = document.getElementById('lan-direct-addr');
    const usbSel = document.getElementById('lan-usb-select');
    const usbRefreshBtn = document.getElementById('lan-usb-refresh');
    const usbToWifiBtn = document.getElementById('lan-usb-to-wifi');
    const usbBtn = document.getElementById('lan-usb-tcpip');
    const usbHistoryList = document.getElementById('lan-usb-history-list');
    const autoChk = document.getElementById('lan-auto-usb-wifi');
    const autoBadge = document.getElementById('lan-auto-badge');
    const pairHostInp = document.getElementById('pair-host');
    const pairPortInp = document.getElementById('pair-port');
    const pairCodeInp = document.getElementById('pair-code');
    const pairConnPortInp = document.getElementById('pair-connect-port');
    const pairGoBtn = document.getElementById('lan-pair-go');
    const apkUrlSel = document.getElementById('apk-url-select');
    const apkTokenInp = document.getElementById('apk-token-val');
    const apkCopyBtn = document.getElementById('apk-copy-uri');
    const apkRotateBtn = document.getElementById('apk-rotate-token');
    const apkQrBox = document.getElementById('apk-qr-box');
    const apkDlLink = document.getElementById('apk-download-link');
    const apkConnList = document.getElementById('apk-connected-list');
    const iosToolchainChips = document.getElementById('ios-toolchain-chips');
    const iosInstallGoIosBtn = document.getElementById('ios-install-goios');
    const iosDownloadWdaBtn = document.getElementById('ios-download-wda');
    const iosUsbSel = document.getElementById('ios-usb-select');
    const iosUsbRefreshBtn = document.getElementById('ios-usb-refresh');
    const iosUsbPairBtn = document.getElementById('ios-usb-pair');
    const iosUsbPrepareBtn = document.getElementById('ios-usb-prepare');
    const iosUsbStartWdaChk = document.getElementById('ios-usb-start-wda');
    const iosUsbAttachBtn = document.getElementById('ios-usb-attach');
    const iosAppleStatus = document.getElementById('ios-apple-status');
    const iosAppleLogoutBtn = document.getElementById('ios-apple-logout');
    const iosAppleEmailInp = document.getElementById('ios-apple-email');
    const iosApplePassInp = document.getElementById('ios-apple-pass');
    const iosAppleLoginBtn = document.getElementById('ios-apple-login');
    const ios2faRow = document.getElementById('ios-2fa-row');
    const ios2faCodeInp = document.getElementById('ios-2fa-code');
    const ios2faSubmitBtn = document.getElementById('ios-2fa-submit');
    const ios2faSmsBtn = document.getElementById('ios-2fa-sms');
    const iosSignInstallBtn = document.getElementById('ios-sign-install-wda');
    let pendingAppleLoginId = null;
    const iosProtoSel = document.getElementById('ios-proto-select');
    const iosWdaUrlInp = document.getElementById('ios-wda-url');
    const iosMjpegUrlInp = document.getElementById('ios-mjpeg-url');
    const iosConnectBtn = document.getElementById('ios-connect-go');
    const iosScanLanBtn = document.getElementById('ios-scan-lan');
    const iosConnList = document.getElementById('ios-connected-list');
    const modalPanel = modal.querySelector('.lan-modal-panel');
    const modalExpandBtn = document.getElementById('lan-modal-expand');
    const modalFooter = document.getElementById('lan-modal-footer');
    const resCopyBtn = document.getElementById('lan-result-copy');
    const resClearBtn = document.getElementById('lan-result-clear');
    const resBox = document.getElementById('lan-modal-result');
    const scanBtn = document.getElementById('lan-scan-go');
    const directBtn = document.getElementById('lan-direct-go');

    function setLanTab(name) {
      const target = (name === 'usb' || name === 'pair' || name === 'apk' || name === 'ios') ? name : 'scan';
      modal.querySelectorAll('.lan-tab[data-lantab]').forEach((btn) => {
        btn.classList.toggle('active', btn.dataset.lantab === target);
      });
      modal.querySelectorAll('.lan-pane[data-lanpane]').forEach((pane) => {
        pane.classList.toggle('hidden', pane.dataset.lanpane !== target);
      });
    }

    function buildApkConnectUri() {
      const url = (apkUrlSel ? apkUrlSel.value : '').trim();
      const token = (apkTokenInp ? apkTokenInp.value : '').trim();
      if (!url || !token) return '';
      return `narcifarm://connect?url=${encodeURIComponent(url)}&token=${encodeURIComponent(token)}`;
    }

    function renderApkQr() {
      if (!apkQrBox) return;
      const uri = buildApkConnectUri();
      if (!uri) {
        apkQrBox.textContent = '暂无可用接入地址';
        return;
      }
      if (typeof window.renderQrSvg === 'function') {
        try {
          apkQrBox.innerHTML = window.renderQrSvg(uri, 168);
          return;
        } catch (_e) {}
      }
      apkQrBox.textContent = uri;
    }

    modal.querySelectorAll('.lan-tab[data-lantab]').forEach((btn) => {
      btn.onclick = () => setLanTab(btn.dataset.lantab);
    });

    function syncAutoBadge(on) {
      if (autoChk) autoChk.checked = !!on;
      if (autoBadge) {
        autoBadge.textContent = on ? '已开启' : '已关闭';
        autoBadge.style.color = on ? 'var(--accent)' : 'var(--ink-muted)';
        autoBadge.style.borderColor = on ? 'rgba(24,169,153,0.45)' : 'var(--border)';
      }
    }

    function showResult(msg) {
      if (modalFooter) modalFooter.classList.remove('hidden');
      if (!resBox) return;
      resBox.textContent = msg;
      resBox.classList.remove('hidden');
      resBox.scrollTop = 0;
    }

    function hideResult() {
      if (modalFooter) modalFooter.classList.add('hidden');
      if (resBox) resBox.textContent = '';
    }

    function renderUsbWifiHistory(items, onlineSerials) {
      if (!usbHistoryList) return;
      usbHistoryList.innerHTML = '';
      if (!Array.isArray(items) || items.length === 0) {
        const empty = document.createElement('div');
        empty.className = 'hint';
        empty.textContent = '暂无 USB 转 Wi-Fi 历史记录（转换成功后会自动持久化保存）';
        usbHistoryList.appendChild(empty);
        return;
      }
      items.forEach((item) => {
        const row = document.createElement('div');
        row.className = 'ios-dev-item';

        const left = document.createElement('span');
        const isOnline = onlineSerials && onlineSerials.has(item.wifi_serial);

        const st = document.createElement('span');
        st.textContent = isOnline ? '在线' : '离线';
        st.style.color = isOnline ? 'var(--accent)' : 'var(--ink-muted)';
        st.style.marginRight = '6px';
        st.style.fontWeight = '600';

        const modelEl = document.createElement('strong');
        modelEl.style.color = 'var(--ink)';
        modelEl.textContent = item.model || 'Android';

        const addrEl = document.createElement('span');
        addrEl.className = 'mono';
        addrEl.textContent = ` ${item.wifi_serial}`;

        const metaEl = document.createElement('span');
        metaEl.textContent = ` · USB: ${item.usb_serial}${item.last_connected_at ? ' · ' + item.last_connected_at : ''}`;

        left.append(st, modelEl, addrEl, metaEl);

        const actions = document.createElement('div');
        actions.style.display = 'flex';
        actions.style.gap = '6px';
        actions.style.flexShrink = '0';

        const reconnBtn = document.createElement('button');
        reconnBtn.type = 'button';
        reconnBtn.className = isOnline ? 'btn small' : 'btn small primary';
        reconnBtn.textContent = isOnline ? '已在线' : '重连';
        reconnBtn.disabled = !!isOnline;
        reconnBtn.onclick = async () => {
          reconnBtn.disabled = true;
          reconnBtn.textContent = '连接中...';
          try {
            const r = await API.post('/api/devices/connect', { serial: item.wifi_serial });
            showResult(`重连 ${item.wifi_serial}: ${r.out || (r.ok ? '已连接' : '未连接')}`);
            if (typeof toast === 'function') toast(r.out || (r.ok ? '已连接' : '连接失败'), r.ok ? 'ok' : 'warn');
            if (r.ok && typeof refreshDevices === 'function') refreshDevices(true);
            await refreshModalData();
          } catch (e) {
            showResult(`重连失败: ${e.message || e}`);
            reconnBtn.disabled = false;
            reconnBtn.textContent = '重连';
          }
        };

        const delBtn = document.createElement('button');
        delBtn.type = 'button';
        delBtn.className = 'btn small';
        delBtn.textContent = '删除';
        delBtn.onclick = async () => {
          delBtn.disabled = true;
          try {
            await API.del(`/api/devices/usb_wifi_history/${encodeURIComponent(item.usb_serial)}`);
            showResult(`已删除历史记录: ${item.model || item.usb_serial} (${item.wifi_serial})`);
            await refreshModalData();
          } catch (e) {
            showResult(`删除失败: ${e.message || e}`);
            delBtn.disabled = false;
          }
        };

        actions.append(reconnBtn, delBtn);
        row.append(left, actions);
        usbHistoryList.appendChild(row);
      });
    }

    async function refreshModalData() {
      let lanInfo = null;
      try {
        lanInfo = await API.get('/api/devices/lan_info');
        syncAutoBadge(!!lanInfo.auto_usb_wifi);
        if (chipsEl) {
          chipsEl.innerHTML = '';
          (lanInfo.cidrs || []).forEach((c) => {
            const b = document.createElement('button');
            b.type = 'button';
            b.className = 'lan-chip';
            b.textContent = c;
            b.title = '点击填入此网段';
            b.onclick = () => { if (cidrInp) cidrInp.value = c; };
            chipsEl.appendChild(b);
          });
          const autoChip = document.createElement('button');
          autoChip.type = 'button';
          autoChip.className = 'lan-chip';
          autoChip.textContent = 'auto (全部)';
          autoChip.onclick = () => { if (cidrInp) cidrInp.value = 'auto'; };
          chipsEl.appendChild(autoChip);
        }
      } catch (_e) {}

      let onlineSerials = new Set();
      try {
        const devs = await API.get('/api/devices');
        const list = Array.isArray(devs) ? devs : [];
        onlineSerials = new Set(list.filter((d) => d.state === 'device').map((d) => d.serial));
        const usbDevs = list.filter((d) => d.state === 'device' && !String(d.serial).includes(':'));
        if (usbSel) {
          usbSel.innerHTML = usbDevs.length
            ? usbDevs.map((d) => `<option value="${d.serial}">${d.serial}${d.model ? ' · ' + d.model : ''}</option>`).join('')
            : '<option value="">当前无已连接的 USB 设备</option>';
          usbSel.disabled = usbDevs.length === 0;
        }
        if (usbBtn) usbBtn.disabled = usbDevs.length === 0;
        if (usbToWifiBtn) usbToWifiBtn.disabled = usbDevs.length === 0;
      } catch (_e) {}

      renderUsbWifiHistory((lanInfo && lanInfo.usb_wifi_history) || [], onlineSerials);

      try {
        const mInfo = await API.get('/api/mobile/connect_info');
        if (apkUrlSel) {
          const prevUrl = apkUrlSel.value;
          const urls = Array.isArray(mInfo.urls) ? mInfo.urls : [];
          apkUrlSel.innerHTML = '';
          urls.forEach((u) => {
            const opt = document.createElement('option');
            opt.value = u;
            opt.textContent = u;
            apkUrlSel.appendChild(opt);
          });
          if (prevUrl && urls.includes(prevUrl)) apkUrlSel.value = prevUrl;
        }
        if (apkTokenInp) apkTokenInp.value = mInfo.token || '';
        if (apkDlLink && mInfo.apk_release_url) apkDlLink.href = mInfo.apk_release_url;
        if (apkConnList) {
          const conn = Array.isArray(mInfo.connected) ? mInfo.connected : [];
          apkConnList.textContent = conn.length
            ? `当前在线 APK 节点 (${conn.length}): ` + conn.map((c) => `${c.model || c.serial} (${c.serial})`).join(', ')
            : '当前暂无在线 APK 设备节点';
        }
        renderApkQr();
      } catch (_e) {}

      await refreshIosTabData();
    }

    async function refreshIosTabData() {
      try {
        const [st, usb, accts] = await Promise.all([
          API.get('/api/ios/status').catch(() => null),
          API.get('/api/ios/usb').catch(() => null),
          API.get('/api/ios/apple_accounts').catch(() => null),
        ]);
        const tc = (usb && usb.toolchains) || (st && st.toolchains) || {};
        if (iosInstallGoIosBtn) {
          iosInstallGoIosBtn.classList.toggle('hidden', !!tc.go_ios);
        }
        if (iosDownloadWdaBtn) {
          iosDownloadWdaBtn.classList.toggle('hidden', !!tc.wda_ipa);
        }
        if (iosToolchainChips) {
          const items = [
            ['go-ios', !!tc.go_ios, '可用', '未安装'],
            ['plumesign', !!tc.plumesign, '可用', '未安装'],
            ['WDA IPA', !!tc.wda_ipa, '已内置', '未下载'],
            ['iOS 17+ 隧道', !!tc.tunnel_running, '运行中', '待启动'],
          ];
          iosToolchainChips.innerHTML = items.map(([label, ok, yesTxt, noTxt]) => {
            const stStyle = ok ? 'color:var(--accent);border-color:rgba(24,169,153,0.45);' : 'color:var(--ink-muted);opacity:0.8;';
            return `<span class="lan-chip" style="cursor:default;${stStyle}">${label}: ${ok ? yesTxt : noTxt}</span>`;
          }).join('');
        }
        const usbDevs = (usb && Array.isArray(usb.devices)) ? usb.devices : [];
        if (iosUsbSel) {
          iosUsbSel.innerHTML = usbDevs.length
            ? usbDevs.map((d) => {
                const pairTag = d.paired === false ? '[待信任配对] ' : '';
                const ver = d.ios_version ? `iOS ${d.ios_version} · ` : '';
                return `<option value="${d.udid}">${pairTag}${d.name || d.model || 'iPhone'} · ${ver}${d.udid.slice(0, 14)}</option>`;
              }).join('')
            : '<option value="">未检测到 USB 连接的 iOS 设备（请检查数据线与 Apple 驱动）</option>';
          iosUsbSel.disabled = usbDevs.length === 0;
        }
        if (iosUsbPairBtn) iosUsbPairBtn.disabled = usbDevs.length === 0;
        if (iosUsbPrepareBtn) iosUsbPrepareBtn.disabled = usbDevs.length === 0;
        if (iosUsbAttachBtn) iosUsbAttachBtn.disabled = usbDevs.length === 0;
        if (iosSignInstallBtn) iosSignInstallBtn.disabled = usbDevs.length === 0;

        if (iosAppleStatus) {
          const sel = accts && accts.selected;
          if (sel) {
            iosAppleStatus.innerHTML = `已登录 Apple ID：<b style="color:var(--accent)">${sel}</b>（可直接点下方「一键签名并安装 WDA」）`;
            if (iosAppleLogoutBtn) iosAppleLogoutBtn.classList.remove('hidden');
          } else {
            iosAppleStatus.textContent = '尚未登录 Apple ID：登录后可免费签名并把 WebDriverAgent 装入当前手机（密码不落盘）';
            if (iosAppleLogoutBtn) iosAppleLogoutBtn.classList.add('hidden');
          }
        }

        const onlineIos = (st && Array.isArray(st.devices)) ? st.devices : [];
        if (iosConnList) {
          if (!onlineIos.length) {
            iosConnList.innerHTML = '<div class="hint">当前暂无已接入的 iOS 设备</div>';
          } else {
            iosConnList.innerHTML = onlineIos.map((d) => (
              `<div class="ios-dev-item">` +
              `<span><strong style="color:var(--ink)">${d.model || 'iPhone'}</strong> (${d.serial}) · <span class="mono">${d.protocol || 'wda'}</span> · ${d.base_url}</span>` +
              `<button type="button" class="btn small ios-disc-btn" data-serial="${d.serial}">断开</button>` +
              `</div>`
            )).join('');
            iosConnList.querySelectorAll('.ios-disc-btn').forEach((btn) => {
              btn.onclick = async () => {
                const ser = btn.dataset.serial;
                if (!ser) return;
                btn.disabled = true;
                try {
                  await API.post('/api/ios/disconnect', { serial: ser });
                  showResult(`已断开 iOS 设备: ${ser}`);
                  if (typeof refreshDevices === 'function') refreshDevices(true);
                  await refreshIosTabData();
                } catch (e) {
                  showResult(`断开失败: ${e.message || e}`);
                }
              };
            });
          }
        }
      } catch (_e) {}
    }

    function open(tabName = 'scan') {
      modal.classList.remove('hidden');
      hideResult();
      setLanTab(tabName);
      refreshModalData();
    }

    function close() {
      modal.classList.add('hidden');
    }

    window.__openLanScanTab = open;
    trigger.onclick = () => open('scan');
    if (modalExpandBtn && modalPanel) {
      modalExpandBtn.onclick = () => {
        modalPanel.style.width = '';
        modalPanel.style.height = '';
        modalPanel.classList.toggle('is-expanded');
      };
    }
    if (resCopyBtn) {
      resCopyBtn.onclick = async () => {
        const txt = (resBox ? resBox.textContent : '').trim();
        if (!txt) return;
        try {
          await navigator.clipboard.writeText(txt);
          if (typeof toast === 'function') toast('已复制状态/错误信息', 'ok');
        } catch (_e) {}
      };
    }
    if (resClearBtn) resClearBtn.onclick = hideResult;
    document.getElementById('lan-modal-close')?.addEventListener('click', close);
    modal.addEventListener('click', (e) => { if (e.target === modal) close(); });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && !modal.classList.contains('hidden')) close();
    });

    if (scanBtn) {
      scanBtn.onclick = async () => {
        const cidr = (cidrInp ? cidrInp.value : 'auto').trim() || 'auto';
        const port = Math.max(1, Math.min(65535, Number(portInp ? portInp.value : 5555) || 5555));
        scanBtn.disabled = true;
        scanBtn.textContent = '扫描中...';
        try {
          const r = await API.post('/api/devices/scan_lan', { cidr, port });
          const cidrsLabel = Array.isArray(r.cidrs) ? r.cidrs.join(', ') : cidr;
          const found = r.found || [];
          showResult(`已扫描网段 [${cidrsLabel}] 端口 ${r.port || port}：发现 ${found.length} 台 ${found.join(', ') || '(无)'}`);
          if (typeof toast === 'function') {
            toast(`扫描完成 (${cidrsLabel})：发现 ${found.length} 台`, found.length ? 'ok' : 'info', 5000);
          }
          if (typeof refreshDevices === 'function') refreshDevices(true);
        } catch (e) {
          showResult(`扫描失败: ${e.message || e}`);
        } finally {
          scanBtn.disabled = false;
          scanBtn.textContent = '开始扫描';
        }
      };
    }

    if (directBtn) {
      directBtn.onclick = async () => {
        const addr = (directInp ? directInp.value : '').trim();
        if (!addr) { showResult('请输入目标设备 IP:端口'); return; }
        directBtn.disabled = true;
        try {
          const r = await API.post('/api/devices/connect', { serial: addr });
          showResult(r.out || (r.ok ? `已连接 ${r.serial}` : '连接失败'));
          if (typeof toast === 'function') toast(r.out || '连接完成', r.ok ? 'ok' : 'warn');
          if (r.ok && typeof refreshDevices === 'function') refreshDevices(true);
        } catch (e) {
          showResult(`直连失败: ${e.message || e}`);
        } finally {
          directBtn.disabled = false;
        }
      };
    }

    if (autoChk) {
      autoChk.onchange = async () => {
        const next = !!autoChk.checked;
        try {
          const r = await API.put('/api/devices/lan_settings', { auto_usb_wifi: next });
          syncAutoBadge(!!r.auto_usb_wifi);
          showResult(r.auto_usb_wifi ? '已开启“USB 自动转 Wi-Fi”，新插上的 USB 设备将自动切为 5555 无线连接。' : '已关闭“USB 自动转 Wi-Fi”。');
          if (typeof toast === 'function') toast(r.auto_usb_wifi ? '已开启 USB 自动转 Wi-Fi' : '已关闭 USB 自动转 Wi-Fi', 'ok');
          if (typeof refreshDevices === 'function') refreshDevices(true);
        } catch (e) {
          syncAutoBadge(!next);
          showResult(`保存设置失败: ${e.message || e}`);
        }
      };
    }

    if (usbRefreshBtn) usbRefreshBtn.onclick = refreshModalData;

    if (usbToWifiBtn) {
      usbToWifiBtn.onclick = async () => {
        const serial = usbSel ? usbSel.value : '';
        if (!serial) return;
        usbToWifiBtn.disabled = true;
        usbToWifiBtn.textContent = '探测 IP 并转换中...';
        try {
          const r = await API.post(`/api/devices/${encodeURIComponent(serial)}/usb_to_wifi`, { port: 5555 });
          if (r.ok) {
            showResult(`转换成功: ${r.wifi_serial}（${r.connect_out || 'connected'}）。现在可以拔掉 USB 线！`);
            if (typeof toast === 'function') toast(`已转为 Wi-Fi: ${r.wifi_serial}`, 'ok', 6000);
            if (typeof refreshDevices === 'function') refreshDevices(true);
          } else {
            showResult(`已开启 5555，但自动连接 ${r.wifi_serial} 未成功: ${r.connect_out || r.tcpip_out}`);
          }
          await refreshModalData();
        } catch (e) {
          showResult(`转换失败: ${e.message || e}`);
        } finally {
          usbToWifiBtn.disabled = false;
          usbToWifiBtn.textContent = '一键转 Wi-Fi (自动连 IP:5555)';
        }
      };
    }

    if (usbBtn) {
      usbBtn.onclick = async () => {
        const serial = usbSel ? usbSel.value : '';
        if (!serial) return;
        usbBtn.disabled = true;
        try {
          const r = await API.post(`/api/devices/${encodeURIComponent(serial)}/tcpip`, { port: 5555 });
          showResult(`${serial} 已启用 tcpip 5555: ${r.out || 'OK'}。拔掉 USB 后点击“开始扫描”即可发现。`);
          if (typeof toast === 'function') toast(`已为 ${serial} 开启 5555 无线调试`, 'ok');
        } catch (e) {
          showResult(`启用失败: ${e.message || e}`);
        } finally {
          usbBtn.disabled = false;
        }
      };
    }

    if (pairHostInp) {
      pairHostInp.addEventListener('input', () => {
        const v = pairHostInp.value.trim();
        const m = v.match(/^(\d{1,3}(?:\.\d{1,3}){3}):(\d{2,5})$/);
        if (m) {
          pairHostInp.value = m[1];
          if (pairPortInp) pairPortInp.value = m[2];
          if (pairCodeInp) pairCodeInp.focus();
        }
      });
    }

    if (pairGoBtn) {
      pairGoBtn.onclick = async () => {
        const host = (pairHostInp ? pairHostInp.value : '').trim();
        const pairPort = Number(pairPortInp ? pairPortInp.value : 0);
        const code = (pairCodeInp ? pairCodeInp.value : '').trim();
        const connectPort = Number(pairConnPortInp ? pairConnPortInp.value : 0);
        if (!host || !pairPort) { showResult('请输入手机 IP 和配对端口'); return; }
        if (!code) { showResult('请输入 6 位 WLAN 配对码'); return; }
        pairGoBtn.disabled = true;
        pairGoBtn.textContent = '正在配对...';
        try {
          const payload = { host, pair_port: pairPort, code };
          if (connectPort > 0) payload.connect_port = connectPort;
          const r = await API.post('/api/devices/pair', payload);
          const msg = r.connected
            ? `配对并连接成功: ${r.connected}（${r.pair_out}）`
            : `配对完成: ${r.pair_out}${r.connect_out ? '；连接提示: ' + r.connect_out : '；请在手机查看无线调试连接端口并直连。'}`;
          showResult(msg);
          if (typeof toast === 'function') toast(r.connected ? `无线调试已上线: ${r.connected}` : '配对成功', 'ok', 6000);
          if (typeof refreshDevices === 'function') refreshDevices(true);
        } catch (e) {
          showResult(`配对失败: ${e.message || e}`);
        } finally {
          pairGoBtn.disabled = false;
          pairGoBtn.textContent = '配对并自动连接';
        }
      };
    }

    if (apkUrlSel) {
      apkUrlSel.onchange = renderApkQr;
    }

    if (apkCopyBtn) {
      apkCopyBtn.onclick = async () => {
        const uri = buildApkConnectUri();
        if (!uri) { showResult('暂无可用接入链接'); return; }
        try {
          await navigator.clipboard.writeText(uri);
          showResult(`已复制接入链接: ${uri}`);
          if (typeof toast === 'function') toast('已复制伴侣 APK 接入链接', 'ok');
        } catch (_e) {
          showResult(uri);
        }
      };
    }

    if (apkRotateBtn) {
      apkRotateBtn.onclick = async () => {
        if (typeof showConfirm === 'function') {
          const ok = await showConfirm({
            title: '重置配对口令',
            message: '重置后旧二维码将失效，新手机需使用新二维码或口令接入，是否继续？',
            okText: '确认重置',
            danger: true,
          });
          if (!ok) return;
        }
        apkRotateBtn.disabled = true;
        try {
          const r = await API.post('/api/mobile/rotate_token', {});
          if (apkTokenInp) apkTokenInp.value = r.token || '';
          renderApkQr();
          showResult(`已生成新配对口令: ${r.token}`);
          if (typeof toast === 'function') toast('配对口令已重置', 'ok');
        } catch (e) {
          showResult(`重置口令失败: ${e.message || e}`);
        } finally {
          apkRotateBtn.disabled = false;
        }
      };
    }

    if (iosUsbRefreshBtn) iosUsbRefreshBtn.onclick = refreshIosTabData;

    if (iosUsbPairBtn) {
      iosUsbPairBtn.onclick = async () => {
        const udid = iosUsbSel ? iosUsbSel.value : '';
        if (!udid) return;
        iosUsbPairBtn.disabled = true;
        iosUsbPairBtn.textContent = '配对中...';
        try {
          const r = await API.post('/api/ios/usb_pair', { udid });
          showResult(r.message || (r.ok ? '配对成功' : '配对未完成'));
          if (typeof toast === 'function') toast(r.message || '配对完成', r.ok ? 'ok' : 'warn', 6000);
          await refreshIosTabData();
        } catch (e) {
          showResult(`触发配对失败: ${e.message || e}`);
        } finally {
          iosUsbPairBtn.disabled = false;
          iosUsbPairBtn.textContent = '触发信任配对';
        }
      };
    }

    if (iosInstallGoIosBtn) {
      iosInstallGoIosBtn.onclick = async () => {
        iosInstallGoIosBtn.disabled = true;
        iosInstallGoIosBtn.textContent = '下载中...';
        try {
          const r = await API.post('/api/ios/install_go_ios', {});
          showResult(`go-ios (${r.version || ''}) 安装成功: ${r.path}`);
          if (typeof toast === 'function') toast('go-ios 已就绪', 'ok', 5000);
          await refreshIosTabData();
        } catch (e) {
          showResult(`下载 go-ios 失败: ${e.message || e}`);
        } finally {
          iosInstallGoIosBtn.disabled = false;
          iosInstallGoIosBtn.textContent = '下载 go-ios';
        }
      };
    }

    if (iosDownloadWdaBtn) {
      iosDownloadWdaBtn.onclick = async () => {
        iosDownloadWdaBtn.disabled = true;
        iosDownloadWdaBtn.textContent = '准备中...';
        try {
          const r = await API.post('/api/ios/wda_download', {});
          showResult(`WebDriverAgentRunner.ipa (${r.version || ''}) 已就绪: ${r.path}`);
          if (typeof toast === 'function') toast('WDA IPA 已准备就绪', 'ok', 5000);
          await refreshIosTabData();
        } catch (e) {
          showResult(`下载 WDA IPA 失败: ${e.message || e}`);
        } finally {
          iosDownloadWdaBtn.disabled = false;
          iosDownloadWdaBtn.textContent = '准备 WDA.ipa';
        }
      };
    }

    if (iosUsbPrepareBtn) {
      iosUsbPrepareBtn.onclick = async () => {
        const udid = iosUsbSel ? iosUsbSel.value : '';
        if (!udid) return;
        iosUsbPrepareBtn.disabled = true;
        iosUsbPrepareBtn.textContent = '准备隧道/镜像中...';
        try {
          const r = await API.post('/api/ios/prepare_device', { udid });
          showResult(r.message || '隧道与开发者镜像已就绪');
          if (typeof toast === 'function') toast(r.message || 'iOS 运行环境已就绪', 'ok', 6000);
          await refreshIosTabData();
        } catch (e) {
          showResult(`准备环境失败: ${e.message || e}`);
        } finally {
          iosUsbPrepareBtn.disabled = false;
          iosUsbPrepareBtn.textContent = '准备隧道/镜像';
        }
      };
    }

    if (iosAppleLoginBtn) {
      iosAppleLoginBtn.onclick = async () => {
        const email = (iosAppleEmailInp ? iosAppleEmailInp.value : '').trim();
        const password = iosApplePassInp ? iosApplePassInp.value : '';
        if (!email || !password) { showResult('请输入 Apple ID 邮箱和密码'); return; }
        iosAppleLoginBtn.disabled = true;
        iosAppleLoginBtn.textContent = '登录中...';
        try {
          const r = await API.post('/api/ios/apple_login', { email, password });
          showResult(r.message || '请求已发送');
          if (r.status === 'need_2fa') {
            pendingAppleLoginId = r.login_id;
            if (ios2faRow) ios2faRow.classList.remove('hidden');
            if (ios2faSmsBtn) ios2faSmsBtn.classList.toggle('hidden', !r.can_sms);
            if (ios2faCodeInp) { ios2faCodeInp.value = ''; ios2faCodeInp.focus(); }
            if (typeof toast === 'function') toast('请输入苹果双重认证 6 位验证码', 'info', 6000);
          } else if (r.status === 'logged_in') {
            pendingAppleLoginId = null;
            if (ios2faRow) ios2faRow.classList.add('hidden');
            if (iosApplePassInp) iosApplePassInp.value = '';
            if (typeof toast === 'function') toast(r.message || 'Apple ID 登录成功', 'ok', 5000);
            await refreshIosTabData();
          }
        } catch (e) {
          showResult(`Apple ID 登录失败: ${e.message || e}`);
        } finally {
          iosAppleLoginBtn.disabled = false;
          iosAppleLoginBtn.textContent = '登录 Apple ID';
        }
      };
    }

    async function submitApple2fa(codeVal) {
      if (!pendingAppleLoginId) { showResult('请先点击「登录 Apple ID」'); return; }
      const code = String(codeVal || '').trim();
      if (!code) { showResult('请输入 6 位验证码'); return; }
      if (ios2faSubmitBtn) ios2faSubmitBtn.disabled = true;
      if (ios2faSmsBtn) ios2faSmsBtn.disabled = true;
      try {
        const r = await API.post('/api/ios/apple_login_2fa', { login_id: pendingAppleLoginId, code });
        showResult(r.message || '验证完成');
        if (r.status === 'logged_in') {
          pendingAppleLoginId = null;
          if (ios2faRow) ios2faRow.classList.add('hidden');
          if (iosApplePassInp) iosApplePassInp.value = '';
          if (typeof toast === 'function') toast(r.message || 'Apple ID 登录成功', 'ok', 5000);
          await refreshIosTabData();
        } else if (r.status === 'need_2fa') {
          if (ios2faCodeInp) { ios2faCodeInp.value = ''; ios2faCodeInp.focus(); }
        }
      } catch (e) {
        showResult(`验证码提交失败: ${e.message || e}`);
      } finally {
        if (ios2faSubmitBtn) ios2faSubmitBtn.disabled = false;
        if (ios2faSmsBtn) ios2faSmsBtn.disabled = false;
      }
    }

    if (ios2faSubmitBtn) ios2faSubmitBtn.onclick = () => submitApple2fa(ios2faCodeInp ? ios2faCodeInp.value : '');
    if (ios2faSmsBtn) ios2faSmsBtn.onclick = () => submitApple2fa('sms');

    if (iosAppleLogoutBtn) {
      iosAppleLogoutBtn.onclick = async () => {
        iosAppleLogoutBtn.disabled = true;
        try {
          const r = await API.post('/api/ios/apple_logout', {});
          pendingAppleLoginId = null;
          if (ios2faRow) ios2faRow.classList.add('hidden');
          showResult(r.message || '已退出 Apple ID');
          await refreshIosTabData();
        } catch (e) {
          showResult(`退出失败: ${e.message || e}`);
        } finally {
          iosAppleLogoutBtn.disabled = false;
        }
      };
    }

    if (iosSignInstallBtn) {
      iosSignInstallBtn.onclick = async () => {
        const udid = iosUsbSel ? iosUsbSel.value : '';
        if (!udid) { showResult('请先插上 USB 并选择目标 iPhone'); return; }
        iosSignInstallBtn.disabled = true;
        iosSignInstallBtn.textContent = '签名并安装中(约15-40秒)...';
        showResult('正在向苹果申请个人开发者证书与描述文件，并重签名安装 WebDriverAgentRunner 到手机...');
        try {
          const r = await API.post('/api/ios/sign_install_wda', { udid });
          showResult(r.message || 'WDA 安装完成');
          if (typeof toast === 'function') toast('WDA 已签名安装到 iPhone！请到手机设置信任证书并开启开发者模式', 'ok', 8000);
          await refreshIosTabData();
        } catch (e) {
          showResult(`WDA 签名安装失败: ${e.message || e}`);
        } finally {
          iosSignInstallBtn.disabled = false;
          iosSignInstallBtn.textContent = '一键签名并安装 WDA';
        }
      };
    }

    if (iosUsbAttachBtn) {
      iosUsbAttachBtn.onclick = async () => {
        const udid = iosUsbSel ? iosUsbSel.value : '';
        if (!udid) return;
        iosUsbAttachBtn.disabled = true;
        iosUsbAttachBtn.textContent = '转发接入中...';
        try {
          const startWda = !!(iosUsbStartWdaChk && iosUsbStartWdaChk.checked);
          const r = await API.post('/api/ios/usb_attach', { udid, start_wda: startWda });
          const dev = r.device || {};
          showResult(`iOS USB 接入成功: ${dev.serial || udid} (${dev.model || 'iPhone'}, 协议=${dev.protocol || 'wda'})`);
          if (typeof toast === 'function') toast(`iOS 设备已上线: ${dev.serial || udid}`, 'ok', 5000);
          if (typeof refreshDevices === 'function') refreshDevices(true);
          await refreshIosTabData();
        } catch (e) {
          showResult(`iOS USB 接入失败: ${e.message || e}`);
        } finally {
          iosUsbAttachBtn.disabled = false;
          iosUsbAttachBtn.textContent = 'USB 转发并接入';
        }
      };
    }

    if (iosConnectBtn) {
      iosConnectBtn.onclick = async () => {
        const url = (iosWdaUrlInp ? iosWdaUrlInp.value : '').trim();
        const protocol = (iosProtoSel ? iosProtoSel.value : 'auto').trim() || 'auto';
        const mjpeg_url = (iosMjpegUrlInp ? iosMjpegUrlInp.value : '').trim();
        if (!url) { showResult('请输入 WDA 或 DeviceKit 服务地址'); return; }
        iosConnectBtn.disabled = true;
        iosConnectBtn.textContent = '连接中...';
        try {
          const r = await API.post('/api/ios/connect', { url, protocol, mjpeg_url });
          const dev = r.device || {};
          showResult(`iOS 设备连接成功: ${dev.serial} (${dev.model || 'iPhone'}, 协议=${dev.protocol}, ${dev.width}x${dev.height})`);
          if (typeof toast === 'function') toast(`iOS 设备已接入: ${dev.serial}`, 'ok', 5000);
          if (typeof refreshDevices === 'function') refreshDevices(true);
          await refreshIosTabData();
        } catch (e) {
          showResult(`iOS 直连失败: ${e.message || e}`);
        } finally {
          iosConnectBtn.disabled = false;
          iosConnectBtn.textContent = '直连接入';
        }
      };
    }

    if (iosScanLanBtn) {
      iosScanLanBtn.onclick = async () => {
        const cidr = (cidrInp ? cidrInp.value : 'auto').trim() || 'auto';
        iosScanLanBtn.disabled = true;
        iosScanLanBtn.textContent = '扫描中...';
        try {
          const r = await API.post('/api/ios/scan_lan', { cidr });
          const found = Array.isArray(r.found) ? r.found : [];
          showResult(`已扫描局域网 ${r.scanned || 0} 个主机：发现 iOS 设备 ${found.length} 台 ${found.map((d) => d.serial).join(', ') || '(无)'}`);
          if (typeof toast === 'function') toast(`iOS 局域网扫描完成：发现 ${found.length} 台`, found.length ? 'ok' : 'info', 5000);
          if (found.length && typeof refreshDevices === 'function') refreshDevices(true);
          await refreshIosTabData();
        } catch (e) {
          showResult(`扫描失败: ${e.message || e}`);
        } finally {
          iosScanLanBtn.disabled = false;
          iosScanLanBtn.textContent = '扫描局域网 iOS';
        }
      };
    }
  }

  document.addEventListener('DOMContentLoaded', () => {
    installSvgObservers();
    bindShellControls();
    bindSubTabs();
    bindPopoutButton();
    bindCommandPalette();
    bindLanScanModal();
    initDesktopBridge();
  });
})();
