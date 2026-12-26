/* 免账号应用分发中心前端模块（AppHubUI）
 * 整合能力：
 * 1. 免登录商店一键预装（Aurora Store 匿名 Google Play 客户端 / Neo Store / F-Droid / Obtainium）
 * 2. 全格式支持（.apk / .xapk / .apkm / .apks / .zip）上传、直链拉取、本地软件库缓存复用
 * 3. 从在网设备提取已装应用（pm path + adb pull，单包与 Split 多分包）并群发到选中设备
 */
(function () {
  'use strict';

  const $ = (id) => document.getElementById(id);

  let _presets = [];
  let _items = [];
  let _repoDir = '';
  let _bound = false;

  function safeEsc(s) {
    if (typeof esc === 'function') return esc(s);
    return String(s ?? '').replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
  }

  function notify(msg, type, ms) {
    if (typeof toast === 'function') toast(msg, type, ms);
  }

  function authHeaders(extra) {
    const h = Object.assign({}, extra || {});
    if (typeof AuthToken !== 'undefined' && AuthToken.get()) {
      h.Authorization = 'Bearer ' + AuthToken.get();
    }
    return h;
  }

  async function apiDelete(url) {
    const r = await fetch(url, { method: 'DELETE', headers: authHeaders() });
    if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
    return r.json();
  }

  function selectedSerials() {
    if (typeof window.appSelectedDevices === 'function') {
      return window.appSelectedDevices() || [];
    }
    return [];
  }

  function fmtSize(bytes) {
    const n = Number(bytes || 0);
    if (n >= 1024 * 1024) return `${(n / 1048576).toFixed(1)} MB`;
    if (n >= 1024) return `${(n / 1024).toFixed(0)} KB`;
    return `${n} B`;
  }

  function fmtTs(ts) {
    if (!ts) return '-';
    const d = new Date(Number(ts) * 1000);
    const pad = (x) => String(x).padStart(2, '0');
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }

  function setResult(text) {
    const box = $('batch-install-result');
    if (box) box.textContent = text;
  }

  function appendResult(line) {
    const box = $('batch-install-result');
    if (!box) return;
    box.textContent = (box.textContent ? box.textContent + '\n' : '') + line;
  }

  function findCachedPreset(presetId) {
    return _items.find((it) => it.preset_id === presetId) || null;
  }

  async function loadRepo() {
    try {
      const res = await API.get('/api/apk_repo');
      _presets = res.presets || [];
      _items = res.items || [];
      _repoDir = res.repo_dir || '';
      renderPresets();
      renderRepoTable();
    } catch (e) {
      // 忽略首次未登录前调用
    }
  }

  function renderPresets() {
    const host = $('hub-preset-grid');
    if (!host) return;
    const bundledCards = _items.filter((it) => it.bundled).map((it) => `
      <div class="hub-preset-card" data-bundled="${safeEsc(it.id)}">
        <div class="hub-preset-top">
          <div>
            <div class="hub-preset-title">${safeEsc(it.name || it.filename)}${it.version ? ` v${safeEsc(it.version)}` : ''}</div>
            <div class="hub-preset-pkg mono">${safeEsc(it.package || it.filename)}</div>
          </div>
          <div class="hub-preset-badges">
            <span class="hub-badge ok">内置离线包</span>
            <span class="hub-badge mono">${fmtSize(it.size_bytes)}</span>
          </div>
        </div>
        <div class="hub-preset-desc">${safeEsc(it.summary || '已随软件打包内置，无需联网或登录任何账号，勾选设备即可直接安装。')}</div>
        <div class="hub-row-actions">
          <button type="button" class="btn small primary" data-bundled-install="${safeEsc(it.id)}">安装到选中设备</button>
        </div>
      </div>
    `);
    const presetCards = _presets.map((p) => {
      const cached = findCachedPreset(p.id);
      const cacheBadge = cached
        ? `<span class="hub-badge ok mono">已缓存 ${safeEsc(cached.version || cached.format.toUpperCase())}</span>`
        : `<span class="hub-badge">在线直链</span>`;
      const recBadge = p.recommended ? '<span class="hub-badge accent">推荐</span>' : '';
      return `
        <div class="hub-preset-card" data-preset="${safeEsc(p.id)}">
          <div class="hub-preset-top">
            <div>
              <div class="hub-preset-title">${safeEsc(p.name)}</div>
              <div class="hub-preset-pkg mono">${safeEsc(p.package)}</div>
            </div>
            <div class="hub-preset-badges">${recBadge}${cacheBadge}</div>
          </div>
          <div class="hub-preset-desc">${safeEsc(p.summary)}</div>
          <div class="hub-row-actions">
            <button type="button" class="btn small" data-hub-dl-preset="${safeEsc(p.id)}">${cached ? '更新缓存' : '下载入库'}</button>
            <button type="button" class="btn small primary" data-hub-install-preset="${safeEsc(p.id)}">下发到选中设备</button>
          </div>
        </div>
      `;
    });
    if (!bundledCards.length && !presetCards.length) {
      host.innerHTML = '<div class="hint">暂无预置软件源</div>';
      return;
    }
    host.innerHTML = bundledCards.concat(presetCards).join('');

    host.querySelectorAll('[data-bundled-install]').forEach((btn) => {
      btn.onclick = () => installRepoItem(btn.dataset.bundledInstall);
    });
    host.querySelectorAll('[data-hub-dl-preset]').forEach((btn) => {
      btn.onclick = () => handlePresetDownload(btn.dataset.hubDlPreset, false, btn);
    });
    host.querySelectorAll('[data-hub-install-preset]').forEach((btn) => {
      btn.onclick = () => handlePresetDownload(btn.dataset.hubInstallPreset, true, btn);
    });
  }

  function renderRepoTable() {
    const tb = $('hub-repo-tbody');
    if (!tb) return;
    const dirEl = $('hub-repo-dir');
    if (dirEl) dirEl.textContent = _repoDir ? `缓存目录: ${_repoDir}` : '';

    if (!_items.length) {
      tb.innerHTML = '<tr><td colspan="6" class="hint">本地软件库暂无安装包。可点击上方「下载入库」、输入直链拉取、上传本地 .apk/.xapk/.apkm，或从已装设备提取。</td></tr>';
      return;
    }
    tb.innerHTML = _items.map((it) => {
      const fmt = String(it.format || 'apk').toUpperCase();
      const splitInfo = Number(it.split_count || 1) > 1 ? ` · ${it.split_count} splits` : '';
      const ver = it.version ? ` v${safeEsc(it.version)}` : '';
      const delBtn = it.bundled
        ? '<span class="hub-badge ok">内置</span>'
        : `<button type="button" class="btn small danger" data-repo-del="${safeEsc(it.id)}">删</button>`;
      return `
        <tr>
          <td>
            <div style="font-weight:500">${safeEsc(it.name || it.filename)}${ver}</div>
            <div class="hint mono" style="font-size:11px">${safeEsc(it.filename)}</div>
          </td>
          <td class="mono">${safeEsc(it.package || '-')}</td>
          <td><span class="hub-badge accent mono">${safeEsc(fmt)}${safeEsc(splitInfo)}</span></td>
          <td class="mono">${fmtSize(it.size_bytes)}</td>
          <td class="mono" style="font-size:11px">${safeEsc(it.source || '-')} · ${fmtTs(it.created_at)}</td>
          <td class="hub-row-actions">
            <button type="button" class="btn small primary" data-repo-install="${safeEsc(it.id)}">安装到选中设备</button>
            ${delBtn}
          </td>
        </tr>
      `;
    }).join('');

    tb.querySelectorAll('[data-repo-install]').forEach((btn) => {
      btn.onclick = () => installRepoItem(btn.dataset.repoInstall);
    });
    tb.querySelectorAll('[data-repo-del]').forEach((btn) => {
      btn.onclick = async () => {
        try {
          await apiDelete(`/api/apk_repo/${encodeURIComponent(btn.dataset.repoDel)}`);
          notify('已删除软件库条目', 'ok');
          await loadRepo();
        } catch (e) {
          notify(`删除失败: ${e.message}`, 'error');
        }
      };
    });
  }

  async function installRepoItem(itemId) {
    const serials = selectedSerials();
    if (!serials.length) {
      notify('请先在左侧设备列表勾选目标设备', 'error');
      return;
    }
    const item = _items.find((x) => x.id === itemId);
    setResult(`正在并行安装 ${item ? item.name : itemId} 到 ${serials.length} 台设备...`);
    try {
      const res = await API.post(`/api/apk_repo/${encodeURIComponent(itemId)}/install`, { serials });
      const lines = (res.results || []).map((r) => (
        r.ok ? `[${r.serial}] 成功: ${r.out || 'OK'}` : `[${r.serial}] 失败: ${r.error}`
      ));
      setResult(`完成 ${res.installed}/${res.total} 台:\n` + lines.join('\n'));
      notify(`安装完成: ${res.installed}/${res.total} 台成功`, res.ok ? 'ok' : 'warn', 5000);
    } catch (e) {
      appendResult(`请求失败: ${e.message}`);
      notify(`安装失败: ${e.message}`, 'error', 6000);
    }
  }

  async function handlePresetDownload(presetId, installAfter, btn) {
    const serials = installAfter ? selectedSerials() : [];
    if (installAfter && !serials.length) {
      notify('请先在左侧设备列表勾选要安装的设备', 'error');
      return;
    }
    const cached = findCachedPreset(presetId);
    if (installAfter && cached) {
      await installRepoItem(cached.id);
      return;
    }
    const oldText = btn ? btn.textContent : '';
    if (btn) {
      btn.disabled = true;
      btn.textContent = '拉取中...';
    }
    setResult(`正在解析并下载 ${presetId} 安装包...`);
    try {
      const res = await API.post('/api/apk_repo/download', { preset_id: presetId });
      const item = res.item;
      notify(`已入库: ${item.name} (${fmtSize(item.size_bytes)})`, 'ok');
      await loadRepo();
      if (installAfter && item && item.id) {
        await installRepoItem(item.id);
      } else {
        setResult(`已入库缓存: ${item.name} (${item.filename}, ${fmtSize(item.size_bytes)})`);
      }
    } catch (e) {
      setResult(`拉取失败: ${e.message}`);
      notify(`拉取失败: ${e.message}`, 'error', 6000);
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = oldText;
      }
    }
  }

  async function handleUrlDownload(installAfter) {
    const url = ($('hub-dl-url') ? $('hub-dl-url').value : '').trim();
    const name = ($('hub-dl-name') ? $('hub-dl-name').value : '').trim();
    if (!url) return notify('请输入 .apk / .xapk / .apkm 直链 URL', 'error');
    const serials = installAfter ? selectedSerials() : [];
    if (installAfter && !serials.length) return notify('请先勾选目标设备', 'error');

    setResult(`正在下载 ${url} ...`);
    try {
      const res = await API.post('/api/apk_repo/download', { url, name });
      const item = res.item;
      notify(`已入库: ${item.name}`, 'ok');
      await loadRepo();
      if (installAfter && item && item.id) {
        await installRepoItem(item.id);
      } else {
        setResult(`已入库: ${item.name} (${item.filename}, ${fmtSize(item.size_bytes)})`);
      }
    } catch (e) {
      setResult(`下载失败: ${e.message}`);
      notify(`下载失败: ${e.message}`, 'error', 6000);
    }
  }

  async function handleUploadToRepo() {
    const input = $('batch-apk');
    const f = input && input.files && input.files[0];
    if (!f) return notify('请先选择 .apk / .xapk / .apkm / .apks 文件', 'error');
    setResult(`正在校验并入库 ${f.name} (${fmtSize(f.size)})...`);
    try {
      const fd = new FormData();
      fd.append('apk', f);
      const res = await API.post('/api/apk_repo/upload', fd);
      notify(`已入库: ${res.item.name}`, 'ok');
      setResult(`已入库缓存: ${res.item.name} (${res.item.format.toUpperCase()}, ${fmtSize(res.item.size_bytes)})`);
      await loadRepo();
    } catch (e) {
      setResult(`入库失败: ${e.message}`);
      notify(`入库失败: ${e.message}`, 'error', 6000);
    }
  }

  async function pullFromDevice(sourceSerial, pkg, installAfter) {
    const serial = String(sourceSerial || '').trim();
    const pkgName = String(pkg || '').trim();
    if (!serial || !pkgName) {
      return notify('请选择已装该应用的源设备并填写包名', 'error');
    }
    const targets = installAfter ? selectedSerials() : [];
    if (installAfter && !targets.length) {
      return notify('请先在左侧设备列表勾选目标安装设备', 'error');
    }
    setResult(`正在从 ${serial} 提取 ${pkgName} 安装包（含 Split 分包）...`);
    try {
      const res = await API.post('/api/apk_repo/pull_from_device', { serial, package: pkgName });
      const item = res.item;
      notify(`已从 ${serial} 提取 ${pkgName} 入库`, 'ok');
      await loadRepo();
      if (installAfter && item && item.id) {
        await installRepoItem(item.id);
      } else {
        setResult(`提取入库成功: ${item.filename} (${item.format.toUpperCase()}, ${item.split_count} splits, ${fmtSize(item.size_bytes)})`);
      }
    } catch (e) {
      setResult(`提取失败: ${e.message}`);
      notify(`提取失败: ${e.message}`, 'error', 6000);
    }
  }

  function bindEvents() {
    if (_bound) return;
    _bound = true;

    if ($('hub-upload-repo')) $('hub-upload-repo').onclick = handleUploadToRepo;
    if ($('hub-dl-save')) $('hub-dl-save').onclick = () => handleUrlDownload(false);
    if ($('hub-dl-install')) $('hub-dl-install').onclick = () => handleUrlDownload(true);
    if ($('hub-repo-refresh')) $('hub-repo-refresh').onclick = loadRepo;

    if ($('hub-pull-save')) {
      $('hub-pull-save').onclick = () => pullFromDevice(
        $('hub-pull-device') ? $('hub-pull-device').value : '',
        $('hub-pull-pkg') ? $('hub-pull-pkg').value : '',
        false,
      );
    }
    if ($('hub-pull-clone')) {
      $('hub-pull-clone').onclick = () => pullFromDevice(
        $('hub-pull-device') ? $('hub-pull-device').value : '',
        $('hub-pull-pkg') ? $('hub-pull-pkg').value : '',
        true,
      );
    }

    document.querySelectorAll('[data-hub-pkg-fill]').forEach((btn) => {
      btn.onclick = () => {
        if ($('hub-pull-pkg')) $('hub-pull-pkg').value = btn.dataset.hubPkgFill || '';
      };
    });
  }

  window.AppHubUI = {
    init() {
      bindEvents();
      loadRepo();
    },
    refresh: loadRepo,
    pullAndClone(sourceSerial, pkg) {
      return pullFromDevice(sourceSerial, pkg, true);
    },
    pullToRepo(sourceSerial, pkg) {
      return pullFromDevice(sourceSerial, pkg, false);
    },
  };
})();
