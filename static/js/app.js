/* narciFarm 主控制器：设备/分组/总览/广播/批量/场景/调度/控制台/截图/日志 */

const State = {
  devices: [],
  groups: [],
  scenarios: [],
  schedules: [],
  apps: [],
  selected: new Set(),
  settings: {},
  settingsLoaded: false,
  currentScenario: null,
  mirror: null,
  lastShotAt: {},
};

const $ = (id) => document.getElementById(id);

window.appSelectedDevices = () => State.devices.filter(d => State.selected.has(d.serial)).map(d => d.serial);

// 使用分析是 ES module（defer 执行）：等它就绪且设置已加载后再初始化
let analyticsBooted = false;
function bootAnalytics() {
  if (analyticsBooted || !window.Analytics || !State.settingsLoaded) return;
  analyticsBooted = true;
  window.Analytics.init(State.settings);
}
document.addEventListener('narci:analytics-ready', bootAnalytics);

// ---------- 初始化 ----------

async function loadSettings() {
  try { State.settings = await API.get('/api/settings'); } catch (e) { return; }
  State.settingsLoaded = true;
  bootAnalytics();
  $('st-adb').classList.toggle('on', !!State.settings.adb_ok);
  $('st-jar').classList.toggle('on', !!State.settings.server_jar_ok);
  if (!State.settings.adb_ok) toast('未找到 adb，请设置 NARCI_ADB 环境变量', 'error');
  if (!State.settings.server_jar_ok) toast('缺少 scrcpy-server.jar，运行 scripts/fetch_scrcpy_server.py', 'error', 8000);
}

async function init() {
  await initAuth();
  if (State.user) await loadSettings();

  // 同步版本号（若服务端 __version__ 已更新则会自动生效）
  try { const v = await API.get('/api/version'); State.version = String(v.version || '?'); $('st-version').textContent = State.version; } catch (e) { $('st-version').textContent = '?'; }

  applyTheme((function () { try { return localStorage.getItem('narciFarm.theme'); } catch (e) { return null; } })() || 'dark');
  $('btn-theme').onclick = () => applyTheme(document.documentElement.dataset.theme === 'light' ? 'dark' : 'light');
  bindTabs();
  bindSidebar();
  bindOverview();
  bindBroadcast();
  bindBatch();
  if (window.AppHubUI) AppHubUI.init();
  bindScenario();
  $('tpl-upload').onchange = async (e) => {
    const f = e.target.files[0];
    if (!f) return;
    const fd = new FormData();
    fd.append('file', f);
    await API.post('/api/templates/upload', fd);
    toast('模板已上传', 'ok');
    loadTemplates();
    e.target.value = '';
  };
  bindSchedule();
  bindConsole();
  bindApps();
  bindDevTools();
  bindMonitor();
  bindOps();
  bindPhase2();
  bindPhase3();
  bindPhase4();
  bindReports();
  $('login-btn').onclick = doLogin;
  $('login-pass').onkeydown = (e) => { if (e.key === 'Enter') doLogin(); };
  $('btn-logout').onclick = doLogout;
  $('bk-refresh').onclick = loadMyBookings;
  $('tu-add').onclick = async () => {
    const username = $('tu-name').value.trim();
    const password = $('tu-pass').value;
    if (!username || !password) return toast('请输入用户名和密码', 'error');
    await API.post('/api/users', { username, password, role: $('tu-role').value });
    toast('用户已创建', 'ok');
    loadTeam();
  };
  $('tp-add').onclick = async () => {
    const name = $('tp-name').value.trim();
    if (!name) return;
    await API.post('/api/partitions', { name, description: $('tp-desc').value });
    toast('分区已创建', 'ok');
    loadTeam();
  };
  bindCaptures();
  bindModal();

  // 未登录时不拉取数据，避免 401 噪声；登录后由 showMain() 触发首轮加载
  if (State.user) startDataPolling();
}

function startDataPolling() {
  if (State._polling) return;
  State._polling = true;
  connectEventStream();
  Promise.all([refreshDevices(), refreshGroups(), refreshScenarios(), refreshSchedules()]);
  if (window.Analytics) {
    window.Analytics.capture('app_loaded', {
      devices: State.devices.length,
      online: State.devices.filter(d => d.state === 'device').length,
    });
  }
  setInterval(() => refreshDevices(true), 3000);
  setInterval(refreshRuns, 5000);
  setInterval(snapshotTicker, 1000);
  setInterval(loadMyBookings, 15000);
  setInterval(pollStreamStats, 3000);
}

// ---------- 事件流 ----------

function connectEventStream() {
  const logView = $('log-view');
  const ws = new WebSocket(API.wsUrl('/ws/events'));
  ws.onmessage = (ev) => {
    const d = JSON.parse(ev.data);
    const line = document.createElement('div');
    line.className = `log-${d.level}`;
    line.textContent = `[${new Date(d.ts * 1000).toLocaleTimeString('zh-CN', { hour12: false })}] ${d.msg}`;
    logView.appendChild(line);
    while (logView.childElementCount > 500) logView.firstChild.remove();
    if ($('log-autoscroll').checked) logView.scrollTop = logView.scrollHeight;
    if (d.level === 'error') toast(d.msg.slice(0, 120), 'error');
  };
  ws.onclose = () => setTimeout(connectEventStream, 3000);
}

// ---------- 设备与分组 ----------

async function refreshDevices(quiet = false) {
  try {
    State.devices = await API.get('/api/devices');
    const online = State.devices.filter(d => d.state === 'device').length;
    $('st-online').textContent = online;
    renderDeviceList();
    renderDeviceGrid();
    fillDeviceSelects();
  } catch (e) {
    if (!quiet) toast(e.message, 'error');
  }
}

function renderDeviceList() {
  const ul = $('device-list');
  ul.innerHTML = '';
  for (const d of State.devices) {
    const li = document.createElement('li');
    li.innerHTML = `
      <input type="checkbox" class="device-cb" value="${d.serial}" ${State.selected.has(d.serial) ? 'checked' : ''}>
      <span class="dstate ${d.state}"></span>
      <span class="dserial" title="${esc(d.serial)}${d.notes ? ' · ' + esc(d.notes) : ''}">${esc(d.serial)}</span>
      <span class="dmodel">${esc(d.model || d.android_version || '')}</span>
      ${d.notes ? `<span class="dnote">${esc(d.notes)}</span>` : ''}`;
    li.querySelector('input').onchange = (e) => {
      if (e.target.checked) State.selected.add(d.serial); else State.selected.delete(d.serial);
    };
    const noteBtn = document.createElement('button');
    noteBtn.className = 'btn small';
    noteBtn.textContent = '✎';
    noteBtn.title = '编辑备注';
    noteBtn.onclick = async (e) => {
      e.stopPropagation();
      const v = await showPrompt({ title: '设备备注', message: d.serial, defaultValue: d.notes || '' });
      if (v === null) return;
      await API.put(`/api/devices/${encodeURIComponent(d.serial)}`, { notes: v });
      toast('备注已保存', 'ok');
      refreshDevices(true);
    };
    li.appendChild(noteBtn);
    ul.appendChild(li);
  }
}

function renderDeviceGrid() {
  const grid = $('device-grid');
  const existing = new Map([...grid.children].map(c => [c.dataset.serial, c]));
  for (const d of State.devices) {
    let card = existing.get(d.serial);
    if (!card) {
      card = document.createElement('div');
      card.className = 'device-card';
      card.innerHTML = `
        <img class="shot" alt="snapshot">
        <div class="meta"><span class="dstate"></span><span class="name"></span></div>`;
      card.querySelector('.shot').onclick = () => openMirror(d.serial);
      const bk = document.createElement('button');
      bk.className = 'btn small';
      bk.textContent = '预约';
      bk.style.marginLeft = '4px';
      bk.onclick = () => bookDevice(d.serial);
      card.querySelector('.meta').appendChild(bk);
      grid.appendChild(card);
    }
    card.dataset.serial = d.serial;
    card.classList.toggle('offline', d.state !== 'device');
    card.querySelector('.name').textContent = `${d.serial}${d.model ? ' · ' + d.model : ''}`;
    let agTag = card.querySelector('.agent-tag');
    if (d.agent_name) {
      if (!agTag) {
        agTag = document.createElement('span');
        agTag.className = 'agent-tag hint';
        card.querySelector('.meta').appendChild(agTag);
      }
      agTag.textContent = `⌖ ${d.agent_name}`;
    } else if (agTag) agTag.remove();
    const dot = card.querySelector('.dstate');
    dot.className = `dstate ${d.state}`;
    existing.delete(d.serial);
  }
  existing.forEach(c => c.remove());
}

async function pollStreamStats() {
  for (const d of State.devices) {
    if (d.state !== 'device') continue;
    const card = document.querySelector(`.device-card[data-serial="${CSS.escape(d.serial)}"]`);
    if (!card) continue;
    let badge = card.querySelector('.fps-badge');
    try {
      const st = await API.get(`/api/devices/${encodeURIComponent(d.serial)}/stream_stats`);
      if (st.active) {
        if (!badge) {
          badge = document.createElement('span');
          badge.className = 'fps-badge';
          card.querySelector('.meta').appendChild(badge);
        }
        badge.textContent = `▶ ${st.fps}fps`;
      } else if (badge) badge.remove();
    } catch (e) { if (badge) badge.remove(); }
  }
}

function snapshotTicker() {
  if (!$('tab-overview').classList.contains('active')) return;
  if (document.hidden) return;
  const mm = $('mirror-modal');
  if (mm && !mm.classList.contains('hidden')) return;
  if (!$('ov-autorefresh').checked) return;
  const interval = (State.settings.snapshot_interval || 4) * 1000;
  const now = Date.now();
  for (const d of State.devices) {
    if (d.state !== 'device') continue;
    if (now - (State.lastShotAt[d.serial] || 0) < interval) continue;
    State.lastShotAt[d.serial] = now + Math.random() * 600;
    const card = document.querySelector(`.device-card[data-serial="${CSS.escape(d.serial)}"] img`);
    if (card) card.src = `/api/devices/${encodeURIComponent(d.serial)}/screenshot.png?t=${Date.now()}&token=${encodeURIComponent(AuthToken.get() || '')}`;
  }
}

function bindOverview() {
  $('btn-refresh').onclick = () => refreshDevices().then(() => toast('设备已刷新', 'ok'));
  $('btn-scan').onclick = async () => {
    toast('正在扫描局域网 5555 端口...');
    try {
      const r = await API.post('/api/devices/scan_lan', {});
      toast(`扫描完成，发现 ${r.found.length} 台: ${r.found.join(', ') || '无'}`, r.found.length ? 'ok' : 'info', 6000);
      refreshDevices(true);
    } catch (e) { toast(e.message, 'error'); }
  };
  $('btn-shutdown').onclick = async () => {
    const ok = await showConfirm({
      title: '关闭服务', icon: '⏻',
      message: '确定关闭 narciFarm 服务？投屏会话与后台任务将一并停止。',
      okText: '确定关闭', danger: true,
    });
    if (!ok) return;
    try {
      await API.post('/api/shutdown');
      document.body.innerHTML = '<div class="shutdown-page">' +
        '<div class="shutdown-icon">⏻</div>' +
        '<div class="shutdown-title">服务已关闭</div>' +
        '<div class="shutdown-sub">此页面不再可用。如需再次使用，请重新运行 narciFarm.exe。</div></div>';
    } catch (e) {
      toast(e.message.replace(/^\d+ /, ''), 'error', 6000);
    }
  };
}

function fillDeviceSelects() {
  const online = State.devices.filter(d => d.state === 'device');
  for (const [selId] of [['bc-master'], ['cs-device'], ['am-device'], ['dt-device'], ['hub-pull-device']]) {
    const sel = $(selId);
    if (!sel) continue;
    const cur = sel.value;
    sel.innerHTML = online.map(d => `<option value="${esc(d.serial)}">${esc(d.serial)} ${esc(d.model || '')}</option>`).join('');
    if (cur && online.some(d => d.serial === cur)) sel.value = cur;
  }
  const sd = $('sd-group');
  if (sd) {
    const cur = sd.value;
    sd.innerHTML = State.groups.map(g => `<option value="${g.id}">${esc(g.name)} (${g.members.length})</option>`).join('');
    if (cur) sd.value = cur;
  }
}

async function refreshGroups() {
  State.groups = await API.get('/api/groups');
  const ul = $('group-list');
  ul.innerHTML = '';
  for (const g of State.groups) {
    const li = document.createElement('li');
    li.innerHTML = `<span class="gname">${esc(g.name)}</span>
      <span class="gcount">${g.members.length} 台</span>
      <button class="btn small danger">删</button>`;
    li.querySelector('button').onclick = async () => {
      await API.del(`/api/groups/${g.id}`);
      refreshGroups();
    };
    ul.appendChild(li);
  }
  const asg = $('assign-group');
  asg.innerHTML = State.groups.map(g => `<option value="${g.id}">${esc(g.name)}</option>`).join('');
}

function bindSidebar() {
  $('btn-add-group').onclick = async () => {
    const name = $('group-name').value.trim();
    if (!name) return toast('请输入分组名', 'error');
    await API.post('/api/groups', { name });
    $('group-name').value = '';
    refreshGroups();
  };
  $('btn-assign').onclick = async () => {
    const gid = $('assign-group').value;
    if (!gid) return toast('请先创建分组', 'error');
    const serials = window.appSelectedDevices();
    if (!serials.length) return toast('请先勾选设备', 'error');
    const g = State.groups.find(x => String(x.id) === String(gid));
    const merged = [...new Set([...(g ? g.members : []), ...serials])];
    await API.post(`/api/groups/${gid}/members`, { serials: merged });
    toast(`已将 ${serials.length} 台设备加入分组`, 'ok');
    refreshGroups();
  };
}

// ---------- Tabs ----------

function bindTabs() {
  document.querySelectorAll('.tab').forEach(tab => {
    tab.onclick = () => {
      document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
      document.querySelectorAll('.tabpane').forEach(p => p.classList.remove('active'));
      tab.classList.add('active');
      $(`tab-${tab.dataset.tab}`).classList.add('active');
      if (tab.dataset.tab === 'captures') loadCaptures();
      if (tab.dataset.tab === 'batch' && window.AppHubUI) AppHubUI.refresh();
      if (tab.dataset.tab === 'apps') loadApps();
      if (tab.dataset.tab === 'devtools') { refreshDevTools(); loadPlugins(); }
      if (tab.dataset.tab === 'scenario') loadTemplates();
      if (tab.dataset.tab === 'team') loadTeam();
      if (tab.dataset.tab === 'stats') loadStats();
      if (tab.dataset.tab === 'reports') loadReports();
      if (tab.dataset.tab === 'ops') loadOps();
      if (tab.dataset.tab === 'monitor') loadMonitor();
      if (tab.dataset.tab === 'overview') loadMyBookings();
      if (tab.dataset.tab === 'schedule') refreshSchedules();
      if (tab.dataset.tab === 'warmup' && window.WarmupUI) WarmupUI.load();
      if (tab.dataset.tab === 'reg' && window.RegUI) RegUI.load();
    };
  });
}

// ---------- 群控广播 ----------

function bindBroadcast() {
  $('bc-open').onclick = () => {
    const serial = $('bc-master').value;
    if (!serial) return toast('没有在线设备', 'error');
    openMirror(serial, { defaultBroadcast: true });
  };
  $('bc-send-text').onclick = () => runBroadcast('/api/broadcast', { action: 'text', params: { text: $('bc-text').value } });
  $('bc-send-key').onclick = () => runBroadcast('/api/broadcast', { action: 'key', params: { keycode: $('bc-key').value } });
  $('bc-stayon').onclick = async () => {
    const serials = window.appSelectedDevices();
    if (!serials.length) return toast('请先勾选设备', 'error');
    await Promise.all(serials.map(s => API.post(`/api/devices/${encodeURIComponent(s)}/stay_awake`, { on: true }).catch(() => {})));
    toast(`已对 ${serials.length} 台设备开启 stay awake`, 'ok');
  };
}

async function runBroadcast(url, body) {
  const serials = window.appSelectedDevices();
  if (!serials.length) return toast('请先勾选设备', 'error');
  try {
    const r = await API.post(url, { ...body, targets: serials });
    if (window.Analytics) {
      window.Analytics.capture('broadcast_sent', { action: body.action, targets: serials.length, ok: r.ok !== false });
    }
    let text = `发送 ${r.sent}/${serials.length}` + (Object.keys(r.failed).length ? `，失败: ${JSON.stringify(r.failed)}` : '');
    const notes = [...new Set(Object.values(r.notes || {}))];
    if (notes.length) text += `\n${notes.join('\n')}`;
    $('bc-result').textContent = text;
    notes.forEach(n => toast(n, 'warn', 7000));
  } catch (e) { toast(e.message, 'error'); }
}

// ---------- 批量操作 ----------

async function runBatchAction(action) {
  const targets = window.appSelectedDevices();
  if (!targets.length) return toast('请先勾选目标设备', 'error');
  const paramEl = $('batch-param');
  const needsParam = action === 'kill_app' || action === 'clear_data';
  if (needsParam && !(paramEl.value || '').trim()) {
    return toast('请填写包名', 'error');
  }
  const danger = action === 'power_off' || action === 'clear_data' || action === 'reboot';
  const label = { reboot: '重启', power_off: '关机', clear_data: '清除数据' }[action] || action;
  if (danger && !await showConfirm({
    title: '确认操作', message: `将对 ${targets.length} 台设备执行「${label}」，确定继续？`,
    okText: '执行', danger: true,
  })) return;
  const box = $('batch-action-result');
  box.textContent = '执行中…';
  try {
    const r = await API.post('/api/batch/action', {
      action, targets, package: paramEl.value.trim(),
    });
    const ok = Object.values(r.results).filter(x => x.ok).length;
    const fail = Object.values(r.results).filter(x => !x.ok).length;
    box.textContent = `${action}: 成功 ${ok} 台` + (fail ? `，失败 ${fail} 台` : '') +
      '\n' + JSON.stringify(r.results, null, 2);
    toast(`批量操作完成：成功 ${ok} / 失败 ${fail}`, fail ? 'error' : 'ok');
  } catch (e) {
    box.textContent = e.message;
    toast(e.message, 'error');
  }
}

async function runNetPolicy(command, params, label) {
  const serial = window.appSelectedDevices()[0] || $('dt-device')?.value;
  if (!serial) return toast('请先选择设备', 'error');
  if (command === 'set_wifi' && !params.ssid) return toast('请填写 Wi-Fi 名称', 'error');
  const box = $('do-result');
  box.textContent = `下发 ${label} 中…`;
  try {
    const r = await API.post(`/api/devices/${encodeURIComponent(serial)}/policy/command`,
                             { command, params });
    box.textContent = `已下发 ${command} -> ${r.owner}`;
    toast('完成', 'ok');
    loadPolicyStatus();
  } catch (e) {
    box.textContent = e.message;
    toast(e.message, 'error');
  }
}

async function installCaCert() {
  const serial = window.appSelectedDevices()[0] || $('dt-device')?.value;
  const file = $('ca-file').files[0];
  if (!serial) return toast('请先选择设备', 'error');
  if (!file) return toast('请选择证书文件(.crt/.pem)', 'error');
  const box = $('do-result');
  box.textContent = '上传证书…';
  try {
    const fd = new FormData();
    fd.append('file', file);
    const r = await API.post(`/api/devices/${encodeURIComponent(serial)}/ca-cert`, fd);
    box.textContent = `证书已安装: ${r.alias || r.path || '完成'}`;
    toast('证书已安装', 'ok');
  } catch (e) {
    box.textContent = e.message;
    toast(e.message, 'error');
  }
}

async function runNetLimit(start) {
  const targets = window.appSelectedDevices();
  if (!targets.length) return toast('请先勾选目标设备', 'error');
  const box = $('nl-result');
  box.textContent = start ? '开启中…' : '关闭中…';
  try {
    const payload = { targets };
    if (start) {
      payload.rate_kbps = parseFloat($('nl-rate').value) || 500;
      payload.latency_ms = parseInt($('nl-latency').value) || 0;
      payload.loss_pct = parseFloat($('nl-loss').value) || 0;
      if ($('nl-host').value.trim()) payload.host = $('nl-host').value.trim();
    }
    const r = await API.post(start ? '/api/netlimit/start' : '/api/netlimit/stop', payload);
    if (start) {
      $('nl-status').textContent = `已开启：${r.proxy} · ${r.rate_kbps}kbps · ${r.latency_ms}ms · ${r.loss_pct}%`;
      box.textContent = `已对 ${r.applied.length} 台设备开启弱网${r.skipped.length ? '（跳过 ' + r.skipped.length + ' 台离线）' : ''}`;
    } else {
      $('nl-status').textContent = '未开启';
      box.textContent = `已关闭 ${r.cleared.length} 台设备的代理`;
    }
  } catch (e) {
    box.textContent = e.message;
    toast(e.message, 'error');
  }
}

async function loadPolicyStatus() {
  const serial = window.appSelectedDevices()[0] || $('dt-device')?.value;
  if (!serial) return toast('请先选择设备', 'error');
  const box = $('do-detail');
  box.textContent = '读取中…';
  try {
    const st = await API.get(`/api/devices/${encodeURIComponent(serial)}/policy`);
    $('do-state').textContent = st.has_owner
      ? `已托管：${st.owner_package}` : '未托管';
    $('do-state').className = st.has_owner ? 'hint ok' : 'hint warn';
    const rows = [
      ['Device Owner', st.owner_package || '无'],
      ['管理员应用', (st.admin_packages || []).join(', ') || '无'],
      ['Kiosk 锁定', (st.lock_task_packages || []).join(', ') || '无'],
      ['相机', st.camera_disabled === null ? '未知' : st.camera_disabled ? '禁用' : '允许'],
      ['恢复出厂', st.factory_reset_allowed === null ? '未知' : st.factory_reset_allowed ? '允许' : '禁止'],
      ['截屏', st.screen_capture_disabled === null ? '未知' : st.screen_capture_disabled ? '禁止' : '允许'],
      ['dumpsys 解析', st.parsed ? '成功' : '失败（可能不支持或设备离线）'],
    ];
    box.innerHTML = '<table class="data-table"><tbody>' +
      rows.map(r => `<tr><td>${esc(r[0])}</td><td>${esc(String(r[1]))}</td></tr>`).join('') +
      '</tbody></table>';
  } catch (e) {
    box.textContent = e.message;
    toast(e.message, 'error');
  }
}

async function provisionDeviceOwner(set) {
  const serial = window.appSelectedDevices()[0] || $('dt-device')?.value;
  if (!serial) return toast('请先选择设备', 'error');
  const component = $('do-component').value.trim();
  if (!component) return toast('请填写 DPC 组件名', 'error');
  if (!component.includes('/')) return toast('格式应为 包名/DeviceAdminReceiver', 'error');
  const box = $('do-result');
  box.textContent = (set ? '设置' : '移除') + '中…';
  try {
    await API.post(`/api/devices/${encodeURIComponent(serial)}/policy/${set ? 'provision' : 'deprovision'}`,
                   { component });
    box.textContent = (set ? '已设置 ' : '已移除 ') + component;
    toast('完成', 'ok');
    loadPolicyStatus();
  } catch (e) {
    box.textContent = e.message;
    toast(e.message, 'error');
  }
}

async function runPolicyCommand() {
  const serial = window.appSelectedDevices()[0] || $('dt-device')?.value;
  if (!serial) return toast('请先选择设备', 'error');
  const command = $('do-command').value;
  const k = $('do-param-key').value.trim();
  const v = $('do-param-value').value.trim();
  const danger = command === 'wipe';
  if (danger && !await showConfirm({
    title: '确认操作', message: `将对 ${serial} 执行「远程擦除」，数据将不可恢复。`,
    okText: '执行', danger: true,
  })) return;
  const box = $('do-result');
  box.textContent = '执行中…';
  try {
    const params = {};
    if (k) {
      params[k] = v === 'true' ? true : v === 'false' ? false : v;
    }
    const r = await API.post(`/api/devices/${encodeURIComponent(serial)}/policy/command`,
                             { command, params });
    box.textContent = `已下发 ${r.command} -> ${r.owner}`;
    toast('命令已下发', 'ok');
    loadPolicyStatus();
  } catch (e) {
    box.textContent = e.message;
    toast(e.message, 'error');
  }
}

function bindBatch() {
  $('batch-install').onclick = async () => {
    const f = $('batch-apk').files[0];
    if (!f) return toast('请选择 .apk / .xapk / .apkm / .apks 文件', 'error');
    const serials = window.appSelectedDevices();
    if (!serials.length) return toast('请先勾选设备', 'error');
    const box = $('batch-install-result');
    box.textContent = `上传 ${f.name} (${(f.size / 1048576).toFixed(1)}MB)...`;
    await Promise.all(serials.map(async (s) => {
      const fd = new FormData();
      fd.append('apk', f);
      try {
        const r = await API.post(`/api/devices/${encodeURIComponent(s)}/install`, fd);
        box.textContent += `\n[${s}] ${r.out || 'OK'}`;
      } catch (e) { box.textContent += `\n[${s}] 失败: ${e.message}`; }
    }));
  };
  $('batch-push').onclick = async () => {
    const f = $('batch-file').files[0];
    const remote = $('batch-remote').value.trim();
    if (!f || !remote) return toast('请选择文件并填写远端路径', 'error');
    const serials = window.appSelectedDevices();
    if (!serials.length) return toast('请先勾选设备', 'error');
    const box = $('batch-push-result');
    box.textContent = '推送中...';
    for (const s of serials) {
      const fd = new FormData();
      fd.append('file', f);
      fd.append('remote', remote.endsWith('/') ? remote + f.name : remote + '/' + f.name);
      try {
        await API.post(`/api/devices/${encodeURIComponent(s)}/push`, fd);
        box.textContent += `\n[${s}] OK`;
      } catch (e) { box.textContent += `\n[${s}] 失败: ${e.message}`; }
    }
  };
  $('batch-shell').onclick = async () => {
    const cmd = $('batch-shell-cmd').value.trim();
    if (!cmd) return;
    const serials = window.appSelectedDevices();
    if (!serials.length) return toast('请先勾选设备', 'error');
    const box = $('batch-shell-result');
    box.textContent = '执行中...';
    await Promise.all(serials.map(async (s) => {
      try {
        const r = await API.post(`/api/devices/${encodeURIComponent(s)}/shell`, { cmd });
        box.textContent += `\n===== [${s}] rc=${r.rc}\n${r.out.slice(0, 800)}`;
      } catch (e) { box.textContent += `\n[${s}] 失败: ${e.message}`; }
    }));
  };
  $('do-status').onclick = loadPolicyStatus;
  $('do-provision').onclick = () => provisionDeviceOwner(true);
  $('do-deprovision').onclick = () => provisionDeviceOwner(false);
  $('do-run').onclick = runPolicyCommand;
  $('wifi-set').onclick = () => runNetPolicy('set_wifi', {
    ssid: $('wifi-ssid').value.trim(),
    password: $('wifi-pass').value,
    hidden: $('wifi-hidden').checked,
  }, 'Wi-Fi');
  $('vpn-set').onclick = () => runNetPolicy('set_always_on_vpn', {
    package: $('vpn-pkg').value.trim(),
  }, '始终开启 VPN');
  $('ca-push').onclick = installCaCert;
  $('nl-start').onclick = () => runNetLimit(true);
  $('nl-stop').onclick = () => runNetLimit(false);
  document.querySelectorAll('#batch-actions [data-act], [data-act="kill_app"], [data-act="clear_data"]').forEach(btn => {
    btn.onclick = () => runBatchAction(btn.dataset.act);
  });
  $('batch-shot').onclick = async () => {
    const serials = window.appSelectedDevices();
    if (!serials.length) return toast('请先勾选设备', 'error');
    const ok = await Promise.all(serials.map(s =>
      API.post(`/api/devices/${encodeURIComponent(s)}/screenshot`).then(() => s).catch(() => null)));
    const done = ok.filter(Boolean);
    toast(`截图完成 ${done.length}/${serials.length}，已存入截图库`, 'ok');
  };
}

// ---------- 场景 ----------

async function refreshScenarios() {
  State.scenarios = await ScenarioEditor.loadList();
  const ul = $('sc-list');
  ul.innerHTML = '';
  for (const sc of State.scenarios) {
    const li = document.createElement('li');
    if (State.currentScenario && State.currentScenario.id === sc.id) li.classList.add('active');
    li.innerHTML = `<span>#${sc.id} ${esc(sc.name)}</span><span class="spacer"></span><button class="btn small danger">删</button>`;
    li.onclick = async (e) => {
      if (e.target.tagName === 'BUTTON') {
        await API.del(`/api/scenarios/${sc.id}`);
        if (State.currentScenario && State.currentScenario.id === sc.id) State.currentScenario = null;
        refreshScenarios();
        return;
      }
      State.currentScenario = sc;
      ScenarioEditor.open(sc);
      refreshScenarios();
    };
    ul.appendChild(li);
  }
  const sdSel = $('sd-scenario');
  if (sdSel) {
    const cur = sdSel.value;
    sdSel.innerHTML = State.scenarios.map(s => `<option value="${s.id}">#${s.id} ${esc(s.name)}</option>`).join('');
    if (cur) sdSel.value = cur;
  }
}
window.appRefreshScenarios = refreshScenarios;

// ---------- 图像模板管理 ----------

async function loadTemplates() {
  try {
    const r = await API.get('/api/templates');
    const ul = $('tpl-list');
    ul.innerHTML = '';
    for (const t of r.templates) {
      const li = document.createElement('li');
      li.innerHTML = `<a href="/api/templates/${encodeURIComponent(t.name)}/preview" target="_blank" style="flex:1">${esc(t.name)}</a>
        <span class="hint">${t.width}x${t.height}</span>
        <button class="btn small danger">删</button>`;
      li.querySelector('button').onclick = async () => {
        await API.del(`/api/templates/${encodeURIComponent(t.name)}`);
        loadTemplates();
      };
      ul.appendChild(li);
    }
    if (r.templates.length === 0) {
      ul.innerHTML = '<li class="hint">暂无模板(上传截图区域作为匹配目标)</li>';
    }
    ul.innerHTML += r.ocr_available
      ? '<li class="hint">OCR 可用</li>'
      : '<li class="hint" style="color:var(--warn)">OCR 需系统安装 Tesseract</li>';
  } catch (e) { toast(e.message, 'error'); }
}

function parseVars(text) {
  const vars = {};
  for (const line of (text || '').split(String.fromCharCode(10))) {
    const m = line.match(/^\s*([\w一-龥]+)\s*=\s*(.+)$/);
    if (m) vars[m[1]] = m[2].trim();
  }
  return vars;
}

function bindScenario() {
  $('sc-new').onclick = () => { State.currentScenario = null; ScenarioEditor.open(null); };
  $('sc-add').onclick = () => ScenarioEditor.addStep($('sc-add-type').value);
  $('sc-save').onclick = () => ScenarioEditor.save().then(refreshScenarios).catch(e => toast(e.message, 'error'));
  $('sc-run').onclick = () => ScenarioEditor.run();
  $('sc-apply-raw').onclick = () => ScenarioEditor.applyRaw();
  $('sc-abort').onclick = async () => {
    const runs = await API.get('/api/runs');
    const active = runs.filter(r => r.status === 'running');
    for (const r of active) await API.post(`/api/runs/${r.run_id}/abort`);
    toast(active.length ? `已请求中止 ${active.length} 个运行` : '没有进行中的运行', 'ok');
  };
  $('sc-import').onchange = async (e) => {
    const f = e.target.files[0];
    if (!f) return;
    try {
      const arr = JSON.parse(await f.text());
      if (!Array.isArray(arr)) throw new Error('必须是步骤数组');
      $('sc-editor-raw').value = JSON.stringify(arr, null, 2);
      ScenarioEditor.applyRaw();
    } catch (err) { toast(`导入失败: ${err.message}`, 'error'); }
    e.target.value = '';
  };
  $('sc-export').onclick = () => {
    const blob = new Blob([JSON.stringify(ScenarioEditor.steps, null, 2)], { type: 'application/json' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `narci_scenario_${Date.now()}.json`;
    a.click();
  };
}

async function refreshRuns() {
  if (!$('tab-scenario').classList.contains('active')) return;
  try {
    const runs = await API.get('/api/runs');
    const box = $('sc-runs');
    if (!runs.length) { box.textContent = '暂无运行'; return; }
    box.textContent = runs.map(r => {
      const devs = Object.entries(r.devices).map(([s, v]) => `${s}:${v.status}(${v.done || 0})`).join('  ');
      return `[${r.run_id.slice(0, 8)}] ${r.status} r${r.repeat}  ${devs}`;
    }).join('\n');
  } catch (e) {}
}

// ---------- 调度 ----------

async function refreshSchedules() {
  try {
    State.schedules = await API.get('/api/schedules');
  } catch (e) { return; }
  const tb = $('sd-table').querySelector('tbody');
  tb.innerHTML = '';
  const scen = Object.fromEntries(State.scenarios.map(s => [s.id, s.name]));
  for (const s of State.schedules) {
    const tr = document.createElement('tr');
    const target = JSON.parse(s.target || '{}');
    const g = State.groups.find(x => x.id === target.group_id);
    tr.innerHTML = `
      <td>${s.id}</td><td>${esc(s.name)}</td><td>${esc(scen[s.scenario_id] || s.scenario_id)}</td>
      <td>${g ? esc(g.name) : (target.serials || []).length + ' 台'}</td>
      <td>${s.kind === 'daily' ? '每天' : '间隔'}</td><td>${esc(s.value)}</td>
      <td>${esc(s.last_run || '-')}</td>
      <td>${s.enabled ? '✅启用' : '⏸停用'}</td>
      <td>
        <button class="btn small" data-act="toggle">${s.enabled ? '停用' : '启用'}</button>
        <button class="btn small danger" data-act="del">删</button>
      </td>`;
    tr.querySelector('[data-act="toggle"]').onclick = async () => {
      await API.put(`/api/schedules/${s.id}`, { enabled: s.enabled ? 0 : 1 });
      refreshSchedules();
    };
    tr.querySelector('[data-act="del"]').onclick = async () => {
      await API.del(`/api/schedules/${s.id}`);
      refreshSchedules();
    };
    tb.appendChild(tr);
  }
}

function bindSchedule() {
  $('sd-kind').onchange = () => {
    const k = $('sd-kind').value;
    $('sd-value').placeholder = k === 'cron' ? '*/5 * * * *' : (k === 'daily' ? '09:30' : '3600');
  };
  $('sd-add').onclick = async () => {
    const scenarioId = parseInt($('sd-scenario').value);
    if (!scenarioId) return toast('请先创建场景', 'error');
    const gid = $('sd-group').value;
    if (!gid) return toast('请先创建分组作为调度目标', 'error');
    try {
      await API.post('/api/schedules', {
        name: $('sd-name').value.trim() || `调度${Date.now() % 10000}`,
        scenario_id: scenarioId,
        target: { group_id: parseInt(gid) },
        kind: $('sd-kind').value,
        value: $('sd-value').value.trim() || '3600',
        enabled: $('sd-enabled').checked ? 1 : 0,
      });
      toast('调度已添加', 'ok');
      refreshSchedules();
    } catch (e) { toast(e.message, 'error'); }
  };
}

// ---------- 控制台 ----------

function bindConsole() {
  const out = $('cs-out');
  const run = async () => {
    const serial = $('cs-device').value;
    const cmd = $('cs-cmd').value.trim();
    if (!serial || !cmd) return;
    out.textContent += `\n$ ${cmd}\n`;
    try {
      const r = await API.post(`/api/devices/${encodeURIComponent(serial)}/shell`, { cmd, timeout: 30 });
      out.textContent += (r.out || '(无输出)') + `\n[rc=${r.rc}]\n`;
    } catch (e) { out.textContent += `错误: ${e.message}\n`; }
    out.scrollTop = out.scrollHeight;
  };
  $('cs-run').onclick = run;
  $('cs-cmd').onkeydown = (e) => { if (e.key === 'Enter') run(); };
}

// ---------- 应用管理 ----------

function bindApps() {
  $('am-reload').onclick = loadApps;
  $('am-search').oninput = renderApps;
  $('am-device').onchange = loadApps;
}

async function loadApps() {
  const serial = $('am-device').value;
  if (!serial) return;
  const tb = $('am-table').querySelector('tbody');
  tb.innerHTML = '<tr><td colspan="3" class="hint">加载中…（首次约 3~5 秒）</td></tr>';
  try {
    const r = await API.get(`/api/devices/${encodeURIComponent(serial)}/apps`);
    State.apps = r.apps;
    renderApps();
  } catch (e) {
    tb.innerHTML = `<tr><td colspan="3" class="hint">加载失败: ${esc(e.message)}</td></tr>`;
  }
}

function renderApps() {
  const tb = $('am-table').querySelector('tbody');
  const q = ($('am-search').value || '').toLowerCase();
  const list = (State.apps || []).filter(a => a.toLowerCase().includes(q));
  if (!list.length) {
    tb.innerHTML = '<tr><td colspan="3" class="hint">无应用（先加载列表）</td></tr>';
    return;
  }
  tb.innerHTML = list.map((p, i) =>
    `<tr><td>${i + 1}</td><td class="dserial">${esc(p)}</td>
     <td style="white-space:nowrap">
       <button class="btn small" data-act="launch" data-pkg="${esc(p)}">启动</button>
       <button class="btn small" data-act="stop" data-pkg="${esc(p)}">停止</button>
       <button class="btn small" data-act="pull_repo" data-pkg="${esc(p)}">提取入库</button>
       <button class="btn small primary" data-act="clone_selected" data-pkg="${esc(p)}">分发给选中设备</button>
       <button class="btn small danger" data-act="uninstall" data-pkg="${esc(p)}">卸载</button>
     </td></tr>`).join('');
  tb.querySelectorAll('button[data-act]').forEach(btn => {
    btn.onclick = async () => {
      const pkg = btn.dataset.pkg, act = btn.dataset.act;
      const serial = $('am-device').value;
      if (act === 'pull_repo' && window.AppHubUI) {
        return AppHubUI.pullToRepo(serial, pkg);
      }
      if (act === 'clone_selected' && window.AppHubUI) {
        return AppHubUI.pullAndClone(serial, pkg);
      }
      if (act === 'uninstall' && !confirm(`确认在 ${serial} 上卸载 ${pkg}？`)) return;
      try {
        const r = await API.post(`/api/devices/${encodeURIComponent(serial)}/apps/${encodeURIComponent(pkg)}/${act}`);
        toast(`[${pkg}] ${act} 成功${r.out ? ': ' + r.out : ''}`, 'ok');
      } catch (e) { toast(`${pkg} ${act} 失败: ${e.message}`, 'error', 6000); }
    };
  });
}

// ---------- 截图库 ----------

async function loadCaptures() {
  try {
    const files = await API.get('/api/captures');
    const grid = $('capture-grid');
    grid.innerHTML = files.map(f =>
      `<div><a href="${f.url}" target="_blank"><img loading="lazy" src="${f.url}"></a>
       <div class="cap">${esc(f.file)} (${(f.size / 1024).toFixed(0)}KB)</div></div>`).join('')
      || '<span class="hint">还没有截图</span>';
  } catch (e) { toast(e.message, 'error'); }
}

function bindCaptures() {
  $('cp-reload').onclick = loadCaptures;
}

// 把坐标点击步骤解析为控件定位步骤（依赖设备当前界面状态，故在录制时调用）
async function resolveStepToElement(serial, step, onChanged) {
  try {
    const r = await API.post(`/api/devices/${encodeURIComponent(serial)}/resolve-at`,
      { x_pct: step.x_pct, y_pct: step.y_pct });
    if (!r.found || !r.selector) return false;
    delete step.x_pct; delete step.y_pct;
    delete step.x; delete step.y;
    step.type = 'tap_el';
    Object.assign(step, r.selector);
    if (onChanged) onChanged();
    return true;
  } catch (e) {
    return false;
  }
}

// 框选屏幕区域存为图像模板（用于 tap_image / assert_image）
function captureRegionAsTemplate(rect) {
  const m = State.mirror;
  if (!m || !m.canvas) { toast('请先打开投屏', 'error'); return; }
  const src = m.canvas;
  const scaleX = (m.width || src.videoWidth || src.width) / (src.clientWidth || src.width || 1);
  const scaleY = (m.height || src.videoHeight || src.height) / (src.clientHeight || src.height || 1);
  const sx = Math.max(0, Math.round(rect.x * scaleX));
  const sy = Math.max(0, Math.round(rect.y * scaleY));
  const sw = Math.max(2, Math.round(rect.w * scaleX));
  const sh = Math.max(2, Math.round(rect.h * scaleY));
  const off = document.createElement('canvas');
  off.width = sw; off.height = sh;
  off.getContext('2d').drawImage(src, sx, sy, sw, sh, 0, 0, sw, sh);
  off.toBlob(async (blob) => {
    if (!blob) { toast('截取失败', 'error'); return; }
    const name = `region_${Date.now()}.png`;
    const fd = new FormData();
    fd.append('file', blob, name);
    try {
      await API.post('/api/templates/upload', fd);
      toast(`模板已保存: ${name} (${sw}x${sh})`, 'ok');
      if (typeof loadTemplates === 'function') loadTemplates();
    } catch (e) { toast(e.message, 'error'); }
  }, 'image/png');
}

// 录制时插入断言 / 截图步骤
function insertAssertStep() {
  if (!window.ScenarioEditor) { toast('请先打开场景编排页', 'error'); return; }
  showPrompt({
    title: '插入断言', message: '要断言的界面文本',
    defaultValue: '', okText: '插入',
  }).then((text) => {
    if (!text) return;
    ScenarioEditor.steps.push({ type: 'assert_text', text, expect: 'exists' });
    ScenarioEditor._syncRaw(); ScenarioEditor.render();
    toast('已插入断言步骤', 'ok');
  }).catch(() => {});
}

function insertScreenshotStep() {
  if (!window.ScenarioEditor) { toast('请先打开场景编排页', 'error'); return; }
  ScenarioEditor.steps.push({ type: 'screenshot', name: `rec_${Date.now()}` });
  ScenarioEditor._syncRaw(); ScenarioEditor.render();
  toast('已插入截图步骤', 'ok');
}

// ---------- 投屏模态窗口 ----------

function openMirror(serial, opts = {}) {
  if (window.Analytics) {
    // 关键旅程起点：回放里可直接定位“打开投屏 → 出画面”这段耗时
    window.Analytics.capture('mirror_opened', {
      broadcast: !!opts.defaultBroadcast,
      selected: window.appSelectedDevices().length,
    });
  }
  $('mirror-modal').classList.remove('hidden');
  $('mm-title').textContent = `投屏 ${serial}`;
  $('mm-broadcast').checked = !!opts.defaultBroadcast;
  $('mm-inject-status').textContent = '就绪';
  $('mm-inject-status').className = 'hint';
  const canvas = $('mm-canvas');
  const recInd = $('mm-record-ind');
  if (recInd) recInd.textContent = '';
  const mbInit = $('mm-mode');
  if (mbInit) { mbInit.textContent = '实时'; mbInit.className = 'hint ok'; }
  try {
    const ctx = canvas && canvas.getContext('2d');
    if (ctx) ctx.clearRect(0, 0, canvas.width, canvas.height);
  } catch (_e) {}
  const recorded = [];
  let videoRecorder = null;
  let videoChunks = [];

  const getTargets = () => {
    if (!$('mm-broadcast').checked) return [serial];
    const sel = window.appSelectedDevices();
    return [...new Set([serial, ...sel])];
  };
  const recording = () => $('mm-record').checked;

  const quality = $('mm-quality').value || localStorage.getItem(`narciFarm.quality.${serial}`) || 'medium';
  localStorage.setItem(`narciFarm.quality.${serial}`, quality);
  State.mirror = new Mirror(serial, canvas, {
    quality,
    getTargets,
    recording,
    onGesture: (step) => {
      recorded.push(step);
      recInd.textContent = `已录制 ${recorded.length} 步`;
      ScenarioEditor.steps.push(step);
      ScenarioEditor._syncRaw();
      ScenarioEditor.render();
      // 控件级录制：把坐标点击升级为控件定位（跨分辨率可回放）
      if (step.type === 'tap' && step.x_pct != null) {
        resolveStepToElement(serial, step, () => {
          ScenarioEditor._syncRaw();
          ScenarioEditor.render();
        });
      }
    },
    onFallback: (reason) => {
      hideLoading();
      recInd.textContent = `快照模式(${reason.slice(0, 20)})`;
      const mb = $('mm-mode');
      if (mb) { mb.textContent = '快照模式（延迟高）'; mb.className = 'hint warn'; }
    },
    onReady: () => {
      hideLoading();
      const mb = $('mm-mode');
      if (mb) { mb.textContent = '实时'; mb.className = 'hint ok'; }
    },
    onCrop: (rect) => {
      captureRegionAsTemplate(rect);
    },
    onInjectFeedback: (action, targets, results) => {
      const st = $('mm-inject-status');
      if (!st) return;
      const notes = Object.values((results && results.results) || {}).map(v => v && v.note).filter(Boolean);
      if (results && results.ok) {
        st.textContent = `✓ ${action} → ${targets.length} 台` + (notes.length ? '（已自动唤醒熄屏设备）' : '');
        st.className = notes.length ? 'hint warn' : 'hint ok';
      } else {
        st.textContent = `✗ ${action} 失败（详见日志页）`;
        st.className = 'hint bad';
      }
    },
  });
  State.mirror.connect();

  // ===== 弹窗加载遮罩（连接中可见：旋转指示 + 秒表 + 取消） =====
  const loadingEl = $('mm-loading');
  const loadingText = $('mm-loading-text');
  const openAt = performance.now();
  loadingEl.classList.remove('hidden');
  loadingText.textContent = '正在连接投屏… 0.0s';
  const elapsedTimer = setInterval(() => {
    loadingText.textContent = `正在连接投屏… 已等待 ${((performance.now() - openAt) / 1000).toFixed(1)}s`;
  }, 200);
  const hideLoading = () => { clearInterval(elapsedTimer); loadingEl.classList.add('hidden'); };
  $('mm-loading-cancel').onclick = () => {
    hideLoading();
    if (State.mirror) { State.mirror.close(); State.mirror = null; }
    $('mirror-modal').classList.add('hidden');
  };

  // ===== 弹窗移动/缩放（document 级 mouse 事件 + 专用手柄，全环境可靠） =====
  const mv = $('mirror-modal');
  const bar = mv.querySelector('.mirror-bar');
  const rz = $('mm-resize-handle');
  let winDrag = null;
  bar.addEventListener('mousedown', (e) => {
    if (e.button !== 0) return;
    if (e.target.closest('button, input, select, label, a, textarea')) return;
    const r = mv.getBoundingClientRect();
    winDrag = { mode: 'move', dx: e.clientX - r.left, dy: e.clientY - r.top };
    e.preventDefault();
  });
  rz.addEventListener('mousedown', (e) => {
    if (e.button !== 0) return;
    const r = mv.getBoundingClientRect();
    winDrag = { mode: 'resize', sx: e.clientX, sy: e.clientY, sw: r.width, sh: r.height };
    e.preventDefault();
  });
  document.addEventListener('mousemove', (e) => {
    if (!winDrag) return;
    if (winDrag.mode === 'move') {
      const x = Math.min(Math.max(e.clientX - winDrag.dx, 0), window.innerWidth - 60);
      const y = Math.min(Math.max(e.clientY - winDrag.dy, 0), window.innerHeight - 40);
      mv.style.left = x + 'px';
      mv.style.top = y + 'px';
      mv.style.transform = 'none';
    } else {
      const w = Math.min(Math.max(winDrag.sw + (e.clientX - winDrag.sx), 380), window.innerWidth * 0.96);
      const h = Math.min(Math.max(winDrag.sh + (e.clientY - winDrag.sy), 260), window.innerHeight * 0.92);
      mv.style.width = w + 'px';
      mv.style.height = h + 'px';
    }
  });
  document.addEventListener('mouseup', () => { winDrag = null; });

  // ===== 拖拽 APK 到投屏窗口直接安装 =====
  const dropTarget = $('mirror-modal');
  dropTarget.addEventListener('dragover', (e) => { e.preventDefault(); dropTarget.classList.add('drop-hint'); });
  dropTarget.addEventListener('dragleave', () => dropTarget.classList.remove('drop-hint'));
  dropTarget.addEventListener('drop', async (e) => {
    e.preventDefault();
    dropTarget.classList.remove('drop-hint');
    const f = e.dataTransfer.files && e.dataTransfer.files[0];
    if (!f) return;
    if (!f.name.toLowerCase().endsWith('.apk')) return toast('仅支持拖入 APK 文件', 'error');
    const fd = new FormData();
    fd.append('apk', f);
    toast(`正在安装 ${f.name} …`, 'info');
    try {
      const r = await API.post(`/api/devices/${encodeURIComponent(serial)}/install`, fd);
      toast(`安装完成: ${(r.out || 'OK').trim()}`, 'ok', 6000);
    } catch (err) { toast(`安装失败: ${err.message}`, 'error', 6000); }
  });

  // ===== 其余工具条绑定（含关闭/加载遮罩收口） =====
  const closeMirror = () => {
    hideLoading();
    if (videoRecorder && videoRecorder.state !== 'inactive') videoRecorder.stop();
    if (State.mirror) { State.mirror.close(); State.mirror = null; }
    if (recInd) recInd.textContent = '';
    $('mirror-modal').classList.add('hidden');
  };
  $('mm-close').onclick = closeMirror;
  $('mm-quality').onchange = () => {
    const q = $('mm-quality').value;
    localStorage.setItem(`narciFarm.quality.${serial}`, q);
    if (String(serial || '').startsWith('ios:')) {
      if (State.mirror && State.mirror.ws && State.mirror.ws.readyState === 1) {
        State.mirror.ws.send(JSON.stringify({ action: 'quality', quality: q }));
      }
      return;
    }
    // Android ADB / APK 画质切换需要重新下发流参数并重连实时流
    const bc = $('mm-broadcast').checked;
    closeMirror();
    openMirror(serial, { defaultBroadcast: bc });
  };
  $('mm-direct').checked = localStorage.getItem('narciFarm.direct') !== '0';
  $('mm-direct').onchange = () => localStorage.setItem('narciFarm.direct', $('mm-direct').checked ? '1' : '0');
  $('mm-screen-on').onclick = () => State.mirror && State.mirror.send({ action: 'screen_power', on: true });
  $('mm-screen-off').onclick = () => State.mirror && State.mirror.send({ action: 'screen_power', on: false });

  // ===== 窗口控制: 最小化 / 最大化 =====
  const pill = $('mm-minimized-pill');
  $('mm-min').onclick = () => {
    pill.querySelector('#mm-pill-title').textContent = `投屏 ${serial}`;
    pill.classList.remove('hidden');
    $('mirror-modal').classList.add('hidden');
  };
  $('mm-pill-restore').onclick = () => {
    pill.classList.add('hidden');
    $('mirror-modal').classList.remove('hidden');
    mv.classList.remove('maximized');
  };
  $('mm-max').onclick = () => {
    mv.classList.toggle('maximized');
    $('mm-max').textContent = mv.classList.contains('maximized') ? '❐' : '▢';
  };
  // pill 帧率同步
  setInterval(() => {
    const pf = $('mm-pill-fps');
    if (pf && !pill.classList.contains('hidden') && State.mirror) {
      pf.textContent = State.mirror.fallback ? '快照模式' : `${State.mirror.fps} fps`;
    }
  }, 2000);
  document.querySelectorAll('.mirror-subbar [data-key]').forEach(btn => {
    btn.onclick = () => State.mirror && State.mirror.key(btn.dataset.key);
  });
  $('mm-send-text').onclick = async () => {
    const t = $('mm-text').value;
    if (!t || !State.mirror) return;
    if (/[^ -]/.test(t)) {
      if (!State.mirror.pasteText(t)) return toast('粘贴需要实时投屏模式', 'error');
      toast('中文文本已通过剪贴板粘贴（需焦点在手机输入框）', 'ok');
    } else {
      State.mirror.sendText(t);
      toast(`已发送到 ${getTargets().length} 台设备`, 'ok');
    }
  };
  $('mm-paste').onclick = async () => {
    if (!State.mirror) return;
    let text = $('mm-text').value;
    if (!text) { try { text = await navigator.clipboard.readText(); } catch (e) {} }
    if (!text) return toast('请先填写文本或复制内容到 PC 剪贴板', 'error');
    if (State.mirror.fallback) return toast('粘贴需要实时投屏模式（快照模式无控制通道）', 'error');
    if (State.mirror.pasteText(text)) toast('已写入手机剪贴板并执行粘贴（需焦点在输入框）', 'ok');
  };

  $('mm-clipboard').onclick = () => {
    const t = $('mm-text').value;
    if (t && State.mirror) State.mirror.setClipboard(t);
  };
  $('mm-shot').onclick = async () => {
    try {
      const r = await API.post(`/api/devices/${encodeURIComponent(serial)}/screenshot`);
      toast(`截图已保存: ${r.file}`, 'ok');
    } catch (e) { toast(e.message, 'error'); }
  };
  $('mm-crop-tpl').onclick = () => {
    if (!State.mirror) return;
    State.mirror.cropMode = !State.mirror.cropMode;
    $('mm-crop-tpl').classList.toggle('primary', State.mirror.cropMode);
    toast(State.mirror.cropMode ? '框选模式：在画面上拖出区域作为图像模板' : '已退出框选模式', 'info');
  };
  $('mm-add-assert').onclick = insertAssertStep;
  $('mm-add-shot').onclick = insertScreenshotStep;
  $('mm-record-video').onclick = () => {
    if (videoRecorder) { videoRecorder.stop(); return; }
    if (!canvas.captureStream) return toast('浏览器不支持录像', 'error');
    const stream = canvas.captureStream(30);
    const mime = ['video/webm;codecs=vp9', 'video/webm;codecs=vp8', 'video/webm']
      .find(m => window.MediaRecorder && MediaRecorder.isTypeSupported(m));
    if (!mime) return toast('浏览器不支持 MediaRecorder', 'error');
    videoChunks = [];
    videoRecorder = new MediaRecorder(stream, { mimeType: mime, videoBitsPerSecond: 8000000 });
    videoRecorder.ondataavailable = (e) => { if (e.data.size) videoChunks.push(e.data); };
    videoRecorder.onstop = () => {
      const blob = new Blob(videoChunks, { type: 'video/webm' });
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = `narci_${serial}_${new Date().toISOString().replace(/[:.]/g, '-')}.webm`;
      a.click();
      videoRecorder = null;
      $('mm-record-video').textContent = '⏺ 录像';
      toast('录像已保存为 webm', 'ok');
    };
    videoRecorder.start(1000);
    $('mm-record-video').textContent = '⏹ 停止录像';
    toast('录像中…再次点击停止', 'info');
  };
}

function bindModal() {
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !$('mirror-modal').classList.contains('hidden')) {
      $('mm-close').click();
    }
  });
}


/* ---------- 主题(默认深色科技风, 可切浅色) ---------- */
function applyTheme(t) {
  document.documentElement.dataset.theme = t;
  try { localStorage.setItem('narciFarm.theme', t); } catch (e) {}
  const btn = $('btn-theme');
  if (btn) {
    btn.textContent = t === 'light' ? '☀️' : '🌙';
    btn.title = t === 'light' ? '切换为深色主题' : '切换为浅色主题';
  }
}

/* ---------- 自定义确认对话框(替代原生 confirm) ---------- */
function showConfirm(opts) {
  const { title = '确认操作', message = '', okText = '确定', cancelText = '取消', danger = false, icon = '⚠️' } = opts || {};
  return new Promise((resolve) => {
    const modal = $('confirm-modal');
    $('confirm-icon').textContent = icon;
    $('confirm-title').textContent = title;
    $('confirm-msg').textContent = message;
    $('confirm-ok').textContent = okText;
    $('confirm-cancel').textContent = cancelText;
    $('confirm-ok').className = 'btn ' + (danger ? 'danger-solid' : 'primary');
    modal.classList.remove('hidden');
    const done = (v) => { modal.classList.add('hidden'); resolve(v); };
    $('confirm-ok').onclick = () => done(true);
    $('confirm-cancel').onclick = () => done(false);
    modal.onclick = (e) => { if (e.target === modal) done(false); };
  });
}


/* ---------- 输入对话框 ---------- */
function showPrompt(opts) {
  const { title = '输入', message = '', defaultValue = '', okText = '确定' } = opts || {};
  return new Promise((resolve) => {
    const modal = $('prompt-modal');
    $('prompt-title').textContent = title;
    $('prompt-msg').textContent = message;
    $('prompt-ok').textContent = okText;
    const inp = $('prompt-input');
    inp.value = defaultValue || '';
    modal.classList.remove('hidden');
    inp.focus();
    const done = (v) => { modal.classList.add('hidden'); resolve(v); };
    $('prompt-ok').onclick = () => done(inp.value);
    $('prompt-cancel').onclick = () => done(null);
    inp.onkeydown = (e) => { if (e.key === 'Enter') done(inp.value); };
    modal.onclick = (e) => { if (e.target === modal) done(null); };
  });
}


// ---------- 开发工具 ----------

const PerfHistory = { cpu: [], mem: [], temp: [], fps: [] };
const PERF_MAX = 60;

State._treeNodes = [];
State._selectedNode = null;

function renderTree(nodes) {
  State._treeNodes = nodes || [];
  const box = $('dt-tree');
  if (!nodes || !nodes.length) { box.className = 'tree-view hint'; box.textContent = '无数据'; return; }
  box.className = 'tree-view';
  const expandAll = $('dt-tree-expand').checked;
  let html = '';
  for (const n of nodes) {
    if (n.depth > 12) continue;
    const open = expandAll || n.depth === 0;
    const label = n.text || n.desc || n.id || n.class || '(无文本)';
    const cls = n.clickable ? 'clickable' : '';
    html += `<div class="tree-node ${cls}" data-i="${State._treeNodes.indexOf(n)}" style="padding-left:${n.depth * 14}px">` +
      `<span class="tree-toggle">${open ? '▾' : '▸'}</span>` +
      `<span class="tree-label" title="${esc(n.id || n.class || '')}">${esc(label.slice(0, 40))}</span>` +
      `<span class="hint">${esc(n.id || '')}</span></div>`;
    if (!open) break;   // 折叠：遇到非展开层即停止渲染其后代
  }
  box.innerHTML = html || '<span class="hint">无节点</span>';
  box.querySelectorAll('.tree-node').forEach(el => {
    el.onclick = () => selectTreeNode(parseInt(el.dataset.i, 10));
  });
  box.querySelectorAll('.tree-toggle').forEach(el => {
    el.onclick = (e) => {
      e.stopPropagation();
      const i = parseInt(el.parentElement.dataset.i, 10);
      const n = State._treeNodes[i];
      $('dt-tree-expand').checked = false;
      selectTreeNode(i);
      const nd = State._treeNodes[i];
      nd._collapsed = !nd._collapsed;
      renderTree(State._treeNodes.filter(x => !x._collapsed));
    };
  });
}

function selectTreeNode(i) {
  const n = State._treeNodes[i];
  State._selectedNode = n;
  document.querySelectorAll('#dt-tree .tree-node').forEach(el =>
    el.classList.toggle('active', parseInt(el.dataset.i, 10) === i));
  if (!n) { $('dt-node-detail').textContent = '未选中节点'; return; }
  $('dt-node-detail').innerHTML =
    `<div class="form-row"><b>${esc(n.text || n.desc || '(无文本)')}</b></div>` +
    `<table class="data-table"><tbody>` +
    `<tr><td>文本</td><td>${esc(n.text || '')}</td></tr>` +
    `<tr><td>资源ID</td><td>${esc(n.id || '')}</td></tr>` +
    `<tr><td>描述</td><td>${esc(n.desc || '')}</td></tr>` +
    `<tr><td>类名</td><td>${esc(n.class || '')}</td></tr>` +
    `<tr><td>包名</td><td>${esc(n.package || '')}</td></tr>` +
    `<tr><td>中心</td><td>${n.center ? n.center.join(', ') : '—'}</td></tr>` +
    `<tr><td>边界</td><td>${esc(n.bounds || '')}</td></tr>` +
    `<tr><td>属性</td><td>${n.clickable ? '可点击 ' : ''}${n.scrollable ? '可滚动 ' : ''}` +
    `${n.enabled ? '启用 ' : ''}${n.checked ? '已选中' : ''}</td></tr>` +
    `</tbody></table>`;
}

function selectedNodeSelector() {
  const n = State._selectedNode;
  if (!n) return null;
  const rid = (n.id || '').trim();
  if (rid) return { kind: 'id', value: rid, contains: false, index: 0 };
  const desc = (n.desc || '').trim();
  if (desc) return { kind: 'desc', value: desc, contains: false, index: 0 };
  const text = (n.text || '').trim();
  if (text) return { kind: 'text', value: text, contains: false, index: 0 };
  const cls = (n.class || '').trim();
  if (cls) return { kind: 'class', value: cls, contains: false, index: 0 };
  return null;
}

async function refreshHierarchy() {
  const serial = $('dt-device').value;
  if (!serial) { $('dt-el-count').textContent = '请先选择设备'; return; }
  $('dt-el-count').textContent = '读取中…';
  try {
    const r = await API.get(`/api/devices/${encodeURIComponent(serial)}/hierarchy`);
    renderElementRows(r.nodes || []);
    $('dt-el-count').textContent = `${r.count} 个节点`;
  } catch (e) {
    $('dt-el-count').textContent = '';
    toast(e.message, 'error');
  }
}

async function findElements() {
  const serial = $('dt-device').value;
  const kind = $('dt-el-kind').value;
  const value = $('dt-el-value').value.trim();
  if (!serial) { toast('请先选择设备', 'error'); return; }
  if (kind !== 'xpath' && !value) { toast('请填写匹配值', 'error'); return; }
  $('dt-el-count').textContent = '查找中…';
  try {
    const r = await API.get(`/api/devices/${encodeURIComponent(serial)}/elements`, { kind, value, contains: $('dt-el-contains').checked });
    renderElementRows(r.elements || []);
    $('dt-el-count').textContent = `${r.count} 个匹配`;
    $('dt-el-hint').textContent = r.count ? '点击"点击"可在场景里生成 tap_el 步骤' : '';
  } catch (e) {
    $('dt-el-count').textContent = '';
    toast(e.message, 'error');
  }
}

function renderElementRows(nodes) {
  renderTree(nodes);
  const tb = $('dt-el-table').querySelector('tbody');
  tb.innerHTML = nodes.length ? '' : '<tr><td colspan="6" class="hint">无结果</td></tr>';
  for (const n of nodes.slice(0, 200)) {
    const tr = document.createElement('tr');
    const c = n.center ? `${n.center[0]},${n.center[1]}` : '—';
    tr.innerHTML = `<td>${esc(n.text || '')}</td><td>${esc(n.id || n.resource_id || '')}</td>` +
      `<td>${esc(n.class || '')}</td><td class="hint">${c}</td>` +
      `<td>${n.clickable ? '✔' : ''}</td>` +
      `<td><button class="btn small" data-k="${esc(n.id || n.text || '')}" data-t="${esc(n.text || '')}">点击</button></td>`;
    tr.querySelector('button').onclick = async () => {
      const serial = $('dt-device').value;
      try {
        await API.post(`/api/input`, { serials: [serial], action: 'tap',
          params: { x: n.center[0], y: n.center[1] } });
        toast(`已点击 ${n.text || n.id || ''}`, 'ok');
      } catch (e) { toast(e.message, 'error'); }
    };
    tb.appendChild(tr);
  }
}

async function loadPlugins() {
  try {
    const r = await API.get('/api/plugins');
    $('pg-dir').textContent = r.plugin_dir;
    const list = $('pg-list');
    const names = (r.plugins || []).map(p => p.name);
    list.className = 'hint';
    list.innerHTML = names.length
      ? '<b>已注册步骤类型：</b>' + names.map(esc).join(', ') +
        '<br><span class="hint">这些类型可直接在场景步骤中使用（例如 ' +
        names.slice(0, 3).map(n => '{ "type": "' + esc(n) + '" }').join('、') + '）。</span>'
      : '暂无插件。把 .py 插件放到上面的目录并重启服务即可扩展步骤类型。';
  } catch (e) { toast(e.message, 'error'); }
}

async function runOcr() {
  const serial = $('dt-device').value;
  if (!serial) { toast('请先选择设备', 'error'); return; }
  const target = $('dt-ocr-target').value.trim() || null;
  $('dt-ocr-count').textContent = '识别中…';
  try {
    const r = await API.post(`/api/devices/${encodeURIComponent(serial)}/ocr`, { target });
    const tb = $('dt-ocr-table').querySelector('tbody');
    tb.innerHTML = r.matches.length ? '' : '<tr><td colspan="5" class="hint">无识别结果(需安装 Tesseract)</td></tr>';
    for (const m of r.matches.slice(0, 200)) {
      const tr = document.createElement('tr');
      tr.innerHTML = `<td>${esc(m.text)}</td><td class="hint">${m.bounds.join(',')}</td>` +
        `<td class="hint">${m.center.join(',')}</td><td>${m.confidence}</td>` +
        `<td><button class="btn small">点击</button></td>`;
      tr.querySelector('button').onclick = async () => {
        try {
          await API.post(`/api/input`, { serials: [serial], action: 'tap',
            params: { x: m.center[0], y: m.center[1] } });
          toast(`已点击 OCR "${m.text}"`, 'ok');
        } catch (e) { toast(e.message, 'error'); }
      };
      tb.appendChild(tr);
    }
    $('dt-ocr-count').textContent = `${r.count} 个结果`;
  } catch (e) {
    $('dt-ocr-count').textContent = '';
    toast(e.message, 'error');
  }
}

function bindDevTools() {
  $('dt-device').onchange = () => refreshDevTools();
  $('dt-file-refresh').onclick = loadDeviceFiles;
  $('dt-file-mkdir').onclick = async () => {
    const serial = $('dt-device').value;
    const name = await showPrompt({ title: '新建文件夹', message: $('dt-path').value, defaultValue: 'NewFolder' });
    if (name) {
      await API.post(`/api/devices/${encodeURIComponent(serial)}/files/mkdir`, { path: $('dt-path').value.replace(/\/$/, '') + '/' + name });
      loadDeviceFiles();
    }
  };
  $('dt-file-upload').onchange = async (e) => {
    const f = e.target.files[0];
    if (!f) return;
    const serial = $('dt-device').value;
    const fd = new FormData();
    fd.append('path', $('dt-path').value);
    fd.append('file', f);
    await API.post(`/api/devices/${encodeURIComponent(serial)}/files/upload`, fd);
    toast('上传完成', 'ok');
    loadDeviceFiles();
    e.target.value = '';
  };
  $('dt-log-refresh').onclick = loadLogcat;
  $('dt-log-live').onchange = (e) => { State._logcatTimer && clearInterval(State._logcatTimer); if (e.target.checked) State._logcatTimer = setInterval(loadLogcat, 3000); };
  $('dt-startup-cold').onclick = () => measureStartup(true);
  $('dt-startup-warm').onclick = () => measureStartup(false);
  $('dt-el-find').onclick = findElements;
  $('dt-node-tap').onclick = () => {
    const sel = selectedNodeSelector();
    if (!sel) return toast('请先选中一个节点', 'error');
    ScenarioEditor.steps.push(Object.assign({ type: 'tap_el' }, sel));
    ScenarioEditor._syncRaw(); ScenarioEditor.render();
    toast('已插入 tap_el 步骤', 'ok');
  };
  $('dt-node-assert').onclick = () => {
    const sel = selectedNodeSelector();
    if (!sel) return toast('请先选中一个节点', 'error');
    ScenarioEditor.steps.push(Object.assign({ type: 'assert_el', expect: 'exists' }, sel));
    ScenarioEditor._syncRaw(); ScenarioEditor.render();
    toast('已插入 assert_el 步骤', 'ok');
  };
  $('dt-node-press').onclick = async () => {
    const n = State._selectedNode;
    const serial = $('dt-device').value;
    if (!n || !serial) return toast('请先选中节点与设备', 'error');
    try {
      await API.post('/api/input', { serials: [serial], action: 'tap', params: { x: n.center[0], y: n.center[1] } });
      toast('已点击该控件', 'ok');
    } catch (e) { toast(e.message, 'error'); }
  };
  $('dt-el-tree').onclick = refreshHierarchy;
  $('dt-el-value').onkeydown = (e) => { if (e.key === 'Enter') findElements(); };
  $('dt-ocr-run').onclick = runOcr;
  $('pg-refresh').onclick = loadPlugins;
  document.querySelectorAll('#tab-devtools [data-cmd]').forEach(btn => {
    btn.onclick = () => {
      const serial = $('dt-device').value;
      const templates = {
        shell: `adb -s ${serial} shell`,
        install: `adb -s ${serial} install xxx.apk`,
        logcat: `adb -s ${serial} logcat`,
        forward: `adb -s ${serial} forward tcp:8080 tcp:8080`,
      };
      navigator.clipboard && navigator.clipboard.writeText(templates[btn.dataset.cmd]);
      toast(`已复制: ${templates[btn.dataset.cmd]}`, 'ok');
    };
  });
  setInterval(pollMetrics, 2000);
}

async function refreshDevTools() {
  const serial = $('dt-device').value;
  if (!serial) return;
  $('dt-serial').textContent = serial;
  $('dt-serial-hint').textContent = 'PC 端任意 adb 工具可直接使用';
  loadDeviceFiles();
  loadLogcat();
}

async function measureStartup(cold) {
  const serial = $('dt-device').value;
  const pkg = $('dt-package').value.trim();
  if (!pkg) return toast('请输入包名', 'error');
  $('dt-startup-result').textContent = '测量中…';
  try {
    const r = await API.post(`/api/devices/${encodeURIComponent(serial)}/startup_time`, { package: pkg, cold });
    $('dt-startup-result').textContent =
      `${cold ? '冷' : '热'}启动: ${r.wait_ms >= 0 ? r.wait_ms + 'ms' : '-'}${r.total_ms > 0 ? ' (Total ' + r.total_ms + 'ms)' : ''} @ ${r.component}`;
  } catch (e) { toast(e.message, 'error'); }
}

async function loadLogcat() {
  const serial = $('dt-device').value;
  if (!serial) return;
  try {
    const r = await API.get(`/api/devices/${encodeURIComponent(serial)}/logcat?lines=300&level=${$('dt-log-level').value}&filter=${encodeURIComponent($('dt-log-filter').value || '')}`);
    $('dt-logcat').textContent = r.lines.join(String.fromCharCode(10)) || '(无日志)';
  } catch (e) {}
}

async function loadDeviceFiles() {
  const serial = $('dt-device').value;
  if (!serial) return;
  const path = $('dt-path').value || '/sdcard';
  try {
    const r = await API.get(`/api/devices/${encodeURIComponent(serial)}/files?path=${encodeURIComponent(path)}`);
    $('dt-path').value = r.path.replace(/\/$/, '') || '/';
    const tb = $('dt-files').querySelector('tbody');
    tb.innerHTML = '';
    for (const e of r.entries) {
      const tr = document.createElement('tr');
      const size = e.dir ? '—' : e.size > 1048576 ? (e.size / 1048576).toFixed(1) + 'MB' : (e.size / 1024).toFixed(0) + 'KB';
      tr.innerHTML = `<td class="${e.dir ? '' : 'dserial'}">${e.dir ? '📁 ' : ''}${esc(e.name)}</td><td>${size}</td><td class="hint">${esc(e.mtime)}</td>
        <td style="white-space:nowrap">${e.dir ? '' : `<button class="btn small" data-dl="${esc(e.name)}">下载</button>`}<button class="btn small danger" data-del="${esc(e.name)}">删</button></td>`;
      tb.appendChild(tr);
    }
    tb.querySelectorAll('[data-dl]').forEach(b => b.onclick = () => {
      window.open(`/api/devices/${encodeURIComponent(serial)}/files/download?path=${encodeURIComponent($('dt-path').value.replace(/\/$/, '') + '/' + b.dataset.dl)}`);
    });
    tb.querySelectorAll('[data-del]').forEach(b => b.onclick = async () => {
      const ok = await showConfirm({ title: '删除', message: `确认删除 ${b.dataset.del}？`, okText: '删除', danger: true });
      if (!ok) return;
      await API.del(`/api/devices/${encodeURIComponent(serial)}/files?path=${encodeURIComponent($('dt-path').value.replace(/\/$/, '') + '/' + b.dataset.del)}`);
      loadDeviceFiles();
    });
  } catch (e) { toast(e.message, 'error'); }
}

async function pollMetrics() {
  const serial = $('dt-device').value;
  if (!serial || !$('tab-devtools').classList.contains('active')) return;
  try {
    const m = await API.get(`/api/devices/${encodeURIComponent(serial)}/metrics`);
    const cpu = m.cpu_total_pct ?? 0;
    const memUsed = m.mem_total_kb ? Math.round((1 - (m.mem_free_kb || 0) / m.mem_total_kb) * 100) : 0;
    const temp = m.battery && m.battery.temperature ? (parseInt(m.battery.temperature) / 10).toFixed(1) : '—';
    const fps = m.fps ?? 0;
    pushPerf('cpu', cpu); pushPerf('mem', memUsed);
    pushPerf('temp', parseFloat(temp) || 0); pushPerf('fps', fps);
    $('dt-metrics').innerHTML = [
      `CPU <b>${cpu}%</b>`, `内存 <b>${memUsed}%</b>`, `电池 <b>${m.battery ? m.battery.level : '—'}%</b>`,
      `温度 <b>${temp}°C</b>`, `帧率 <b>${fps}</b>`, `充电 <b>${m.battery && m.battery.status === '2' ? '是' : '否'}</b>`,
    ].map(x => `<span>${x}</span>`).join('');
    renderPerf();
  } catch (e) {}
}

function pushPerf(k, v) {
  const arr = PerfHistory[k];
  arr.push(v);
  if (arr.length > PERF_MAX) arr.shift();
}

function sparkline(values, color, w = 120, h = 28) {
  if (values.length < 2) return '';
  const max = Math.max(...values, 1);
  const pts = values.map((v, i) => `${(i / (values.length - 1)) * w},${h - (v / max) * h}`).join(' ');
  return `<svg width="${w}" height="${h}" style="background:var(--panel2);border-radius:4px"><polyline points="${pts}" fill="none" stroke="${color}" stroke-width="1.5"/></svg>`;
}

function renderPerf() {
  const box = $('dt-perf');
  box.innerHTML = [
    ['CPU %', PerfHistory.cpu, 'var(--acc)'], ['内存 %', PerfHistory.mem, 'var(--warn)'],
    ['温度 °C', PerfHistory.temp, 'var(--bad)'], ['帧率', PerfHistory.fps, 'var(--ok)'],
  ].map(([label, vals, color]) => `<div class="perf-card"><div class="perf-label">${label}</div>${sparkline(vals, color)}</div>`).join('');
}


/* ---------- 认证 ---------- */

async function initAuth() {
  const token = AuthToken.get();
  if (!token) return showLogin();
  try {
    const r = await API.get("/api/me");
    State.user = r.user;
    showMain();
  } catch (e) {
    AuthToken.clear();
    showLogin();
  }
}

function showLogin() {
  $('login-view').classList.remove('hidden');
  $('main-header').classList.add('hidden');
  $('main-layout').classList.add('hidden');
}

function showMain() {
  $('login-view').classList.add('hidden');
  $('main-header').classList.remove('hidden');
  $('main-layout').classList.remove('hidden');
  const badge = $('user-badge');
  if (badge) {
    badge.textContent = `${State.user.username} · ${State.user.role === 'admin' ? '管理员' : '成员'}`;
    badge.className = 'hint ' + (State.user.role === 'admin' ? 'ok' : '');
  }
  $('tab-team-btn').classList.toggle('hidden', State.user.role !== 'admin');
  loadSettings();
  if (!State._inited) {
    State._inited = true;
    startDataPolling();
    loadOps();
  }
}

async function doLogin() {
  const username = $('login-user').value.trim();
  const password = $('login-pass').value;
  $('login-err').textContent = '';
  if (!username || !password) { $('login-err').textContent = '请输入用户名和密码'; return; }
  try {
    const r = await API.post('/api/login', { username, password });
    AuthToken.set(r.token);
    State.user = r.user;
    showMain();
  } catch (e) {
    $('login-err').textContent = e.message.replace(/^\d+ /, '').replace('用户名或密码错误', '用户名或密码错误');
  }
}

async function doLogout() {
  try { await API.post('/api/logout'); } catch (e) {}
  AuthToken.clear();
  State.user = null;
  showLogin();
}

/* ---------- 预约 ---------- */

async function loadMyBookings() {
  try {
    const list = await API.get('/api/bookings');
    const box = $('booking-list');
    if (!box) return;
    box.innerHTML = list.length ? '' : '<span class="hint">暂无预约</span>';
    for (const b of list) {
      const div = document.createElement('div');
      div.className = 'hint';
      const st = new Date(b.start_ts * 1000).toLocaleString('zh-CN', { hour12: false });
      const en = new Date(b.end_ts * 1000).toLocaleString('zh-CN', { hour12: false });
      div.innerHTML = `<span class="dserial">${esc(b.serial)}</span> ${st} ~ ${en}
        <button class="btn small danger" data-bid="${b.id}">取消</button>`;
      box.appendChild(div);
    }
    box.querySelectorAll('[data-bid]').forEach(btn => btn.onclick = async () => {
      await API.del(`/api/bookings/${btn.dataset.bid}`);
      loadMyBookings();
    });
  } catch (e) {}
}

async function bookDevice(serial) {
  const ok = await showConfirm({
    title: '预约设备', icon: '📅',
    message: `${serial}
将从现在起预约 1 小时(可在“设备总览”查看/取消)。预约期间他人无法控制该设备。`,
    okText: '预约 1 小时', cancelText: '取消',
  });
  if (!ok) return;
  const now = Date.now() / 1000;
  try {
    await API.post('/api/bookings', { serial, start_ts: now, end_ts: now + 3600, note: '' });
    toast('预约成功', 'ok');
    loadMyBookings();
    refreshDevices(true);
  } catch (e) { toast(e.message.replace(/^\d+ /, ''), 'error', 6000); }
}

/* ---------- 团队管理(管理员) ---------- */

async function loadAgents() {
  try {
    const agents = await API.get('/api/agents');
    const tb = $('team-agents').querySelector('tbody');
    tb.innerHTML = agents.length ? '' : '<tr><td colspan="6" class="hint">暂无 Agent 接入</td></tr>';
    for (const a of agents) {
      const tr = document.createElement('tr');
      tr.innerHTML = `<td>${esc(a.agent_id)}</td><td>${esc(a.name)}</td><td class="hint">${esc(a.url)}</td>
        <td>${a.device_count}</td><td>${a.online ? '🟢在线' : '🔴离线'}</td>
        <td><button class="btn small danger" data-del-agent="${esc(a.agent_id)}">移除</button></td>`;
      tb.appendChild(tr);
    }
    tb.querySelectorAll('[data-del-agent]').forEach(b => b.onclick = async () => {
      await API.del(`/api/agents/${encodeURIComponent(b.dataset.delAgent)}`);
      loadAgents();
    });
  } catch (e) {}
}

async function loadTeam() {
  if (!State.user || State.user.role !== 'admin') return;
  loadAgents();
  const [users, parts] = await Promise.all([API.get('/api/users'), API.get('/api/partitions')]);
  // 用户表
  const utb = $('team-users').querySelector('tbody');
  utb.innerHTML = '';
  for (const u of users) {
    const tr = document.createElement('tr');
    tr.innerHTML = `<td>${u.id}</td><td>${esc(u.username)}</td><td>${u.role === 'admin' ? '管理员' : '成员'}</td>
      <td><button class="btn small danger" data-del-user="${u.id}">删除</button></td>`;
    utb.appendChild(tr);
  }
  utb.querySelectorAll('[data-del-user]').forEach(b => b.onclick = async () => {
    const ok = await showConfirm({ title: '删除用户', message: `确认删除用户 #${b.dataset.delUser}？`, okText: '删除', danger: true });
    if (!ok) return;
    await API.del(`/api/users/${b.dataset.delUser}`);
    loadTeam();
  });
  // 分区表
  const ptb = $('team-parts').querySelector('tbody');
  ptb.innerHTML = '';
  for (const p of parts) {
    const tr = document.createElement('tr');
    tr.innerHTML = `<td>${esc(p.name)}</td><td class="hint">${(p.members || []).length} 成员 / ${(p.devices || []).length} 设备</td>
      <td><button class="btn small" data-edit-part="${p.id}">配置</button>
          <button class="btn small danger" data-del-part="${p.id}">删除</button></td>`;
    ptb.appendChild(tr);
  }
  ptb.querySelectorAll('[data-del-part]').forEach(b => b.onclick = async () => {
    await API.del(`/api/partitions/${b.dataset.delPart}`);
    loadTeam();
  });
  ptb.querySelectorAll('[data-edit-part]').forEach(b => b.onclick = () => editPartition(b.dataset.editPart));
}

async function editPartition(pid) {
  const parts = await API.get('/api/partitions');
  const p = parts.find(x => String(x.id) === String(pid));
  if (!p) return;
  const users = await API.get('/api/users');
  const devices = State.devices.map(d => d.serial);
  const memberStr = await showPrompt({ title: '分区成员', message: '用户ID(逗号分隔)', defaultValue: (p.members || []).join(',') });
  if (memberStr === null) return;
  const deviceStr = await showPrompt({ title: '分区设备', message: '设备序列号(逗号分隔)', defaultValue: (p.devices || []).join(',') });
  if (deviceStr === null) return;
  await API.post(`/api/partitions/${pid}/members`, { user_ids: memberStr.split(',').map(x => parseInt(x)).filter(Boolean) });
  await API.post(`/api/partitions/${pid}/devices`, { serials: deviceStr.split(',').map(x => x.trim()).filter(Boolean) });
  toast('分区已更新', 'ok');
  loadTeam();
}



// ---------- 使用统计 ----------

function fmtDur(sec) {
  if (!sec) return '0分钟';
  if (sec < 3600) return Math.round(sec / 60) + '分钟';
  return (sec / 3600).toFixed(1) + '小时';
}

async function loadStats() {
  const bar = $('stat-actions');
  if (bar && !bar.innerHTML) {
    bar.innerHTML = '<button class="btn small" id="stat-csv">导出 CSV</button>' +
      '<button class="btn small" id="stat-print">打印报表(PDF)</button>';
    $('stat-csv').onclick = () => {
      const a = document.createElement('a');
      a.href = '/api/usage/export.csv?token=' + encodeURIComponent(AuthToken.get() || '');
      a.download = '';
      a.click();
    };
    $('stat-print').onclick = () => { document.body.classList.add('printing'); window.print(); };
    window.onafterprint = () => document.body.classList.remove('printing');
  }
  try {
    const s = await API.get('/api/usage/summary');
    const recent = await API.get('/api/usage/recent?limit=30');
    $('stat-cards').innerHTML = [
      ['总会话', s.total_sessions], ['总使用时长', fmtDur(s.total_sec)],
      ['今日会话', s.today_sessions], ['今日时长', fmtDur(s.today_sec)],
    ].map(([k, v]) => `<div class="stat-card"><div class="stat-num">${v}</div><div class="stat-label">${k}</div></div>`).join('');
    // 设备排行(横向条)
    const maxSec = Math.max(...s.per_device.map(d => d.total_sec), 1);
    $('stat-devices').innerHTML = s.per_device.length ? s.per_device.map(d => {
      const pct = Math.round(d.total_sec / maxSec * 100);
      const last = d.last_used ? new Date(d.last_used * 1000).toLocaleString('zh-CN', { hour12: false }) : '—';
      return `<div class="bar-row"><span class="bar-name dserial">${esc(d.serial)}</span>
        <div class="bar-track"><div class="bar-fill" style="width:${pct}%"></div></div>
        <span class="bar-val">${fmtDur(d.total_sec)} · ${d.control_count}次操作 · 最近 ${last}${d.top_user ? ' · 主要 ' + esc(d.top_user) : ''}</span></div>`;
    }).join('') : '<span class="hint">暂无使用记录</span>';
    // 用户表
    const tb = $('stat-users').querySelector('tbody');
    tb.innerHTML = s.per_user.length ? s.per_user.map(u =>
      `<tr><td>${esc(u.username)}</td><td>${u.role === 'admin' ? '管理员' : '成员'}</td>
       <td>${u.devices}</td><td>${fmtDur(u.total_sec)}</td>
       <td class="hint">${u.total_sec ? '使用中' : '—'}</td></tr>`).join('')
      : '<tr><td colspan="5" class="hint">暂无数据</td></tr>';
    // 动态
    $('stat-recent').innerHTML = recent.events.length ? recent.events.map(e => {
      const t = new Date(e.started_at * 1000).toLocaleString('zh-CN', { hour12: false });
      const dur = e.duration_sec ? ` · ${fmtDur(e.duration_sec)}` : '';
      return `<div>[${t}] ${esc(e.username)} → ${esc(e.serial)} (${esc(e.kind || 'mirror')}${dur})</div>`;
    }).join('') : '<span class="hint">暂无动态</span>';
  } catch (e) {}
}


// ---------- 运营: 账号 / 内容 / 分发 / 数据 / 标签 / 反向转发 ----------

async function loadOps() {
  await Promise.all([
    loadAccounts(), loadContents(), loadDistTasks(), loadMetrics(), loadTags(),
    loadReplyRules(), loadTemplates(), loadInteractions(),
    loadPublishTemplates(), loadRiskStatus(),
    loadCompetitorSources(), loadCompetitorContents(),
    loadAbTests(), loadSentimentSummary(), loadSentimentMessages(),
    loadRelayFlows()
  ]);
  fillOpsDeviceSelects();
}

function fillOpsDeviceSelects() {
  const online = State.devices.filter(d => d.state === 'device');
  for (const selId of ['ac-device-bind', 'tg-device']) {
    const sel = $(selId);
    if (!sel) continue;
    const cur = sel.value;
    sel.innerHTML = online.map(d => `<option value="${esc(d.serial)}">${esc(d.serial)}</option>`).join('');
    if (cur) sel.value = cur;
  }
}

async function loadAccounts() {
  try {
    const accounts = await API.get('/api/accounts');
    State._accounts = accounts;  // 缓存供批量分发使用
    const tb = $('ac-table').querySelector('tbody');
    tb.innerHTML = accounts.length ? '' : '<tr><td colspan="7" class="hint">暂无账号</td></tr>';
    for (const a of accounts) {
      const tr = document.createElement('tr');
      tr.innerHTML = `<td>${a.id}</td><td>${esc(a.platform)}</td><td>${esc(a.name)}</td>
        <td>${esc(a.username || '—')}</td>
        <td>${esc((a.devices || []).map(d => d.slice(0, 12)).join(', ') || '—')}</td>
        <td>${a.status === 'active' ? '✅' : '⏸'}</td>
        <td>
          <button class="btn small" data-edit-ac="${a.id}">编辑</button>
          <button class="btn small danger" data-del="${a.id}">删</button>
        </td>`;
      tb.appendChild(tr);
    }
    tb.querySelectorAll('[data-del]').forEach(b => b.onclick = async () => {
      await API.del(`/api/accounts/${b.dataset.del}`);
      loadAccounts();
    });
    tb.querySelectorAll('[data-edit-ac]').forEach(b => b.onclick = () => editAccount(
      accounts.find(a => a.id === parseInt(b.dataset.editAc))));
    // 填充分发选择器
    const dt = $('dt-account');
    const cur = dt.value;
    dt.innerHTML = accounts.map(a => `<option value="${a.id}">#${a.id} ${esc(a.name)} (${esc(a.platform)})</option>`).join('');
    if (cur) dt.value = cur;
    // 批量分发选择器
    fillBatchAccountCheckboxes(accounts);
    // 互动管理账号选择器
    const iaSel = $('ia-account');
    if (iaSel) {
      const iacur = iaSel.value;
      iaSel.innerHTML = '<option value="0">全部账号</option>' +
        accounts.map(a => `<option value="${a.id}">${esc(a.name)} (${esc(a.platform)})</option>`).join('');
      if (iacur) iaSel.value = iacur;
    }
  } catch (e) {}
}

function fillBatchAccountCheckboxes(accounts) {
  const box = $('dt-batch-selected');
  if (!box) return;
  box.innerHTML = accounts.map(a =>
    `<label class="hint" style="margin-right:8px"><input type="checkbox" class="dt-batch-ac" value="${a.id}" checked> ${esc(a.name)}</label>`
  ).join('');
}

function editAccount(a) {
  if (!a) return;
  $('ac-platform').value = a.platform;
  $('ac-name').value = a.name;
  $('ac-username').value = a.username || '';
  $('ac-token').value = a.api_token || '';
  $('ac-base').value = a.api_base || '';
  // 切换按钮文字
  const btn = $('ac-add');
  btn.textContent = '更新账号';
  btn.onclick = async () => {
    const platform = $('ac-platform').value.trim();
    const name = $('ac-name').value.trim();
    if (!platform || !name) return toast('请填写平台和名称', 'error');
    await API.put(`/api/accounts/${a.id}`, {
      platform, name, username: $('ac-username').value,
      api_token: $('ac-token').value, api_base: $('ac-base').value
    });
    toast('账号已更新', 'ok');
    btn.textContent = '添加账号';
    btn.onclick = null;
    bindOps();
    loadAccounts();
  };
}

async function loadContents() {
  try {
    const contents = await API.get('/api/contents');
    State._contents = contents;
    const tb = $('ct-table').querySelector('tbody');
    tb.innerHTML = contents.length ? '' : '<tr><td colspan="5" class="hint">暂无内容</td></tr>';
    const statusLabels = {
      draft: '📝 草稿', ready: '✅ 就绪', pending: '⏳ 待发',
      published: '🚀 已发', failed: '❌ 失败'
    };
    for (const c of contents) {
      const tr = document.createElement('tr');
      const st = statusLabels[c.status] || c.status || '就绪';
      tr.innerHTML = `<td>${c.id}</td><td>${esc(c.title)}</td><td>${esc(c.type)}</td>
        <td>${st}</td>
        <td>
          <button class="btn small" data-edit-ct="${c.id}">编辑</button>
          <button class="btn small danger" data-del="${c.id}">删</button>
        </td>`;
      tb.appendChild(tr);
    }
    tb.querySelectorAll('[data-del]').forEach(b => b.onclick = async () => {
      await API.del(`/api/contents/${b.dataset.del}`);
      loadContents();
    });
    tb.querySelectorAll('[data-edit-ct]').forEach(b => b.onclick = () => editContent(
      contents.find(c => c.id === parseInt(b.dataset.editCt))));
    // 填充分发选择器
    const dt = $('dt-content');
    const cur = dt.value;
    dt.innerHTML = contents.map(c => `<option value="${c.id}">#${c.id} ${esc(c.title)}</option>`).join('');
    if (cur) dt.value = cur;
    // 批量分发选择器
    const bdt = $('dt-batch-content');
    if (bdt) {
      const bcur = bdt.value;
      bdt.innerHTML = contents.map(c => `<option value="${c.id}">#${c.id} ${esc(c.title)}</option>`).join('');
      if (bcur) bdt.value = bcur;
    }
  } catch (e) {}
}

function editContent(c) {
  if (!c) return;
  $('ct-title').value = c.title;
  $('ct-type').value = c.type;
  $('ct-text').value = c.text || '';
  const btn = $('ct-add');
  btn.textContent = '更新内容';
  const origOnclick = btn.onclick;
  btn.onclick = async () => {
    const title = $('ct-title').value.trim();
    if (!title) return toast('请填写标题', 'error');
    await API.put(`/api/contents/${c.id}`, {
      title, type: $('ct-type').value, text: $('ct-text').value
    });
    toast('内容已更新', 'ok');
    btn.textContent = '添加内容';
    btn.onclick = origOnclick;
    bindOps();
    loadContents();
  };
}

async function loadDistTasks() {
  try {
    const tasks = await API.get('/api/distribution-tasks');
    const tb = $('dt-table').querySelector('tbody');
    tb.innerHTML = tasks.length ? '' : '<tr><td colspan="7" class="hint">暂无任务</td></tr>';
    const statusLabels = {
      pending: '⏳ 待执行', published: '🚀 已发布', failed: '❌ 失败', cancelled: '🚫 已取消'
    };
    for (const t of tasks) {
      const tr = document.createElement('tr');
      const st = t.scheduled_at ? new Date(t.scheduled_at * 1000).toLocaleString('zh-CN', { hour12: false }) : '—';
      const statusText = statusLabels[t.status] || t.status;
      const retry = `${t.retry_count || 0}/${t.max_retries || 3}`;
      const canRetry = t.status === 'failed' && (t.retry_count || 0) < (t.max_retries || 3);
      const canCancel = t.status === 'pending';
      tr.innerHTML = `<td>${t.id}</td><td>${esc(t.content_title || '')}</td><td>${esc(t.account_name || '')}</td>
        <td class="hint">${st}</td><td>${statusText}</td><td class="hint">${retry}</td>
        <td>
          ${canRetry ? `<button class="btn small" data-retry="${t.id}">重试</button>` : ''}
          ${canCancel ? `<button class="btn small" data-cancel="${t.id}">取消</button>` : ''}
          <button class="btn small danger" data-del="${t.id}">删</button>
        </td>`;
      tb.appendChild(tr);
    }
    tb.querySelectorAll('[data-del]').forEach(b => b.onclick = async () => {
      await API.del(`/api/distribution-tasks/${b.dataset.del}`);
      loadDistTasks();
    });
    tb.querySelectorAll('[data-retry]').forEach(b => b.onclick = async () => {
      await API.post(`/api/distribution-tasks/${b.dataset.retry}/retry`);
      toast('已重新排队', 'ok');
      loadDistTasks();
    });
    tb.querySelectorAll('[data-cancel]').forEach(b => b.onclick = async () => {
      await API.post(`/api/distribution-tasks/${b.dataset.cancel}/cancel`);
      toast('已取消', 'ok');
      loadDistTasks();
    });
  } catch (e) {}
}

async function loadMetrics() {
  try {
    const s = await API.get('/api/metrics/summary');
    const tb = $('mt-table').querySelector('tbody');
    tb.innerHTML = s.accounts.length ? '' : '<tr><td colspan="8" class="hint">暂无账号数据</td></tr>';
    for (const a of s.accounts) {
      const tr = document.createElement('tr');
      tr.innerHTML = `<td>${esc(a.name)}</td><td>${esc(a.platform)}</td><td>${a.followers}</td>
        <td>${a.following}</td><td>${a.likes}</td><td>${a.comments}</td><td>${a.views}</td>
        <td><button class="btn small" data-mt="${a.id}">录入</button></td>`;
      tb.appendChild(tr);
    }
    tb.querySelectorAll('[data-mt]').forEach(b => b.onclick = () => recordMetric(b.dataset.mt));
  } catch (e) {}
}

async function recordMetric(account_id) {
  const values = await showPrompt({
    title: '录入账号数据', message: '粉丝,关注,点赞,评论,播放(逗号分隔)',
    defaultValue: '0,0,0,0,0',
  });
  if (values === null) return;
  const parts = values.split(',').map(x => parseInt(x) || 0);
  while (parts.length < 5) parts.push(0);
  await API.post(`/api/accounts/${account_id}/metrics`,
    { followers: parts[0], following: parts[1], likes: parts[2], comments: parts[3], views: parts[4] });
  toast('数据已录入', 'ok');
  loadMetrics();
}

async function loadTags() {
  try {
    const tags = await API.get('/api/device-tags');
    const box = $('tg-list');
    const serials = Object.keys(tags);
    box.innerHTML = serials.length ? '' : '<span class="hint">暂无标签</span>';
    for (const serial of serials) {
      const div = document.createElement('div');
      div.className = 'hint';
      div.innerHTML = `<span class="dserial">${esc(serial)}</span> ` +
        Object.entries(tags[serial]).map(([k, v]) => `${esc(k)}=${esc(v)}`).join(' ');
      box.appendChild(div);
    }
  } catch (e) {}
}

function bindOps() {
  $('ac-add').onclick = async () => {
    const platform = $('ac-platform').value.trim();
    const name = $('ac-name').value.trim();
    if (!platform || !name) return toast('请填写平台和名称', 'error');
    await API.post('/api/accounts', { platform, name, username: $('ac-username').value,
      api_token: $('ac-token').value, api_base: $('ac-base').value });
    toast('账号已添加', 'ok');
    loadAccounts();
  };
  $('ac-bind').onclick = async () => {
    const serial = $('ac-device-bind').value;
    const sel = document.querySelector('#ac-table tbody tr');
    const account_id = sel ? sel.querySelector('td').textContent : null;
    if (!serial || !account_id) return toast('请选择账号和设备', 'error');
    await API.post(`/api/accounts/${account_id}/bind`, { serial });
    toast('已绑定', 'ok');
    loadAccounts();
  };
  $('ct-add').onclick = async () => {
    const title = $('ct-title').value.trim();
    if (!title) return toast('请填写标题', 'error');
    const media = $('ct-file').files[0];
    let media_path = '';
    if (media) {
      const fd = new FormData();
      fd.append('file', media);
      const r = await API.post('/api/contents/upload', fd);
      media_path = r.path || '';
    }
    await API.post('/api/contents', { title, type: $('ct-type').value, text: $('ct-text').value, media_path });
    toast('内容已添加', 'ok');
    $('ct-title').value = ''; $('ct-text').value = '';
    loadContents();
  };
  $('dt-add').onclick = async () => {
    const content_id = parseInt($('dt-content').value);
    const account_id = parseInt($('dt-account').value);
    const timeStr = $('dt-time').value;
    if (!content_id || !account_id || !timeStr) return toast('请完整填写', 'error');
    const d = new Date(timeStr);
    if (isNaN(d.getTime())) return toast('时间格式错误', 'error');
    await API.post('/api/distribution-tasks', { content_id, account_id, scheduled_at: d.getTime() / 1000 });
    toast('分发任务已创建', 'ok');
    loadDistTasks();
  };
  // 批量分发
  const batchGo = $('dt-batch-go');
  if (batchGo) batchGo.onclick = async () => {
    const content_id = parseInt($('dt-batch-content').value);
    const account_ids = [...document.querySelectorAll('.dt-batch-ac:checked')].map(c => parseInt(c.value));
    if (!content_id || !account_ids.length) return toast('请选择内容和至少一个账号', 'error');
    const timeStr = $('dt-batch-time').value;
    if (!timeStr) return toast('请选择发布时间', 'error');
    const d = new Date(timeStr);
    if (isNaN(d.getTime())) return toast('时间格式错误', 'error');
    const interval_minutes = parseInt($('dt-batch-interval').value) || 0;
    const r = await API.post('/api/distribution-tasks/batch', {
      content_id, account_ids, scheduled_at: d.getTime() / 1000,
      interval_minutes, max_retries: 3
    });
    toast(`已创建 ${r.count} 个分发任务`, 'ok');
    loadDistTasks();
  };
  // 立即发布
  const batchNow = $('dt-batch-now');
  if (batchNow) batchNow.onclick = async () => {
    const content_id = parseInt($('dt-batch-content').value);
    const account_ids = [...document.querySelectorAll('.dt-batch-ac:checked')].map(c => parseInt(c.value));
    if (!content_id || !account_ids.length) return toast('请选择内容和至少一个账号', 'error');
    toast('正在发布…', 'ok');
    const r = await API.post('/api/distribution-tasks/publish-now', { content_id, account_ids });
    const ok = r.results.filter(t => t.status === 'published').length;
    toast(`发布完成: ${ok}/${account_ids.length} 成功`, ok === account_ids.length ? 'ok' : 'warn');
    loadDistTasks();
    loadContents();
  };
  // 全选/取消全选
  const batchAll = $('dt-batch-all');
  if (batchAll) batchAll.onchange = () => {
    document.querySelectorAll('.dt-batch-ac').forEach(c => c.checked = batchAll.checked);
  };
  $('tg-set').onclick = async () => {
    const serial = $('tg-device').value;
    const key = $('tg-key').value.trim();
    const value = $('tg-value').value.trim();
    if (!serial || !key) return toast('请填写设备、标签名', 'error');
    await API.put(`/api/devices/${encodeURIComponent(serial)}/tags`, { tags: { [key]: value } });
    toast('标签已设置', 'ok');
    loadTags();
  };
  $('rv-add').onclick = async () => {
    const serial = $('tg-device').value;
    const device_port = parseInt($('rv-device-port').value);
    const host_port = parseInt($('rv-host-port').value);
    if (!serial || !device_port || !host_port) return toast('请完整填写', 'error');
    await API.post(`/api/devices/${encodeURIComponent(serial)}/reverse`, { device_port, host_port });
    toast(`反向转发已建立: 设备:${device_port} → PC:${host_port}`, 'ok');
  };
}

// ---------- 阶段二: 分发分析 / 互动管理 / 自动回复 / 模板 ----------

async function loadDistAnalytics() {
  try {
    const days = parseInt($('da-days').value) || 30;
    const data = await API.get(`/api/distribution/analytics?days=${days}`);
    const rate = data.success_rate;
    $('da-summary').innerHTML =
      `近 <strong>${data.period_days}</strong> 天: 共 <strong>${data.total}</strong> 条分发, ` +
      `成功 <strong>${data.success}</strong>, 失败 <strong>${data.failed}</strong>, ` +
      `成功率 <strong style="color:${rate >= 80 ? '#4caf50' : rate >= 50 ? '#ff9800' : '#f44336'}">${rate}%</strong>`;
    // 平台表格
    const tb = $('da-platform-table').querySelector('tbody');
    tb.innerHTML = data.by_platform.length ? '' : '<tr><td colspan="4" class="hint">暂无数据</td></tr>';
    for (const p of data.by_platform) {
      const tr = document.createElement('tr');
      const r = p.total ? Math.round(p.ok / p.total * 100) : 0;
      tr.innerHTML = `<td>${esc(p.platform)}</td><td>${p.total}</td><td>${p.ok}</td><td>${r}%</td>`;
      tb.appendChild(tr);
    }
    // 时段柱状图
    drawHourChart($('da-hour-chart'), data.by_hour);
  } catch (e) {}
}

function drawHourChart(canvas, hourData) {
  if (!canvas || !canvas.getContext) return;
  const ctx = canvas.getContext('2d');
  const W = canvas.width, H = canvas.height;
  ctx.clearRect(0, 0, W, H);
  const hours = Array(24).fill(0);
  for (const h of hourData) hours[h.hr] = h.cnt;
  const max = Math.max(...hours, 1);
  const barW = (W - 40) / 24;
  ctx.fillStyle = '#888';
  ctx.font = '10px sans-serif';
  for (let i = 0; i < 24; i++) {
    const barH = (hours[i] / max) * (H - 25);
    const x = 20 + i * barW;
    const y = H - 15 - barH;
    ctx.fillStyle = hours[i] ? '#42a5f5' : '#333';
    ctx.fillRect(x + 1, y, barW - 2, barH);
    if (i % 3 === 0) {
      ctx.fillStyle = '#888';
      ctx.fillText(`${i}`, x, H - 2);
    }
  }
}

async function loadInteractions() {
  try {
    const account_id = parseInt($('ia-account')?.value) || 0;
    const kind = $('ia-kind')?.value || '';
    const status = $('ia-status')?.value || '';
    const msgs = await API.get(`/api/interactions?account_id=${account_id}&kind=${kind}&status=${status}`);
    const tb = $('ia-table').querySelector('tbody');
    tb.innerHTML = msgs.length ? '' : '<tr><td colspan="6" class="hint">暂无消息</td></tr>';
    const statusLabels = { unread: '🔴 未读', read: '🔵 已读', replied: '🟢 已回复' };
    for (const m of msgs) {
      const tr = document.createElement('tr');
      const st = statusLabels[m.status] || m.status;
      tr.innerHTML = `<td class="hint">${esc(m.created_at || '')}</td>
        <td>${esc(m.account_name || '')}</td>
        <td>${m.kind === 'dm' ? '📩' : '💬'}</td>
        <td title="${esc(m.author_name)}: ${esc(m.content)}">${esc((m.content || '').slice(0, 40))}${m.content?.length > 40 ? '…' : ''}</td>
        <td>${st}</td>
        <td>
          ${m.status === 'unread' ? `<button class="btn small" data-read="${m.id}">已读</button>` : ''}
          ${m.status !== 'replied' ? `<button class="btn small" data-reply="${m.id}">回复</button>` : ''}
          ${m.status !== 'replied' ? `<button class="btn small" data-autoreply="${m.id}">自动</button>` : ''}
        </td>`;
      tb.appendChild(tr);
    }
    tb.querySelectorAll('[data-read]').forEach(b => b.onclick = async () => {
      await API.post(`/api/interactions/${b.dataset.read}/read`);
      loadInteractions();
    });
    tb.querySelectorAll('[data-reply]').forEach(b => b.onclick = async () => {
      const text = await showPrompt({ title: '回复消息', message: '输入回复内容:' });
      if (!text) return;
      await API.post(`/api/interactions/${b.dataset.reply}/reply`, { reply_text: text });
      toast('已回复', 'ok');
      loadInteractions();
    });
    tb.querySelectorAll('[data-autoreply]').forEach(b => b.onclick = async () => {
      const r = await API.post(`/api/interactions/${b.dataset.autoreply}/auto-reply`, {});
      if (r.ok) toast(`已自动回复: ${r.reply_text.slice(0, 30)}`, 'ok');
      else toast('无匹配规则', 'warn');
      loadInteractions();
    });
    // 更新未读徽章
    const unread = await API.get('/api/interactions/unread-count');
    const badge = $('ia-unread-badge');
    if (badge) badge.textContent = unread.count > 0 ? `(${unread.count} 条未读)` : '';
  } catch (e) {}
}

async function loadReplyRules() {
  try {
    const rules = await API.get('/api/reply-rules');
    const tb = $('rr-table').querySelector('tbody');
    tb.innerHTML = rules.length ? '' : '<tr><td colspan="7" class="hint">暂无规则</td></tr>';
    for (const r of rules) {
      const tr = document.createElement('tr');
      let kws = '';
      try { kws = JSON.parse(r.keywords).join(', '); } catch (e) { kws = r.keywords; }
      tr.innerHTML = `<td>${esc(r.name)}</td>
        <td>${r.match_type === 'keyword' ? '关键词' : '全部'}</td>
        <td>${esc(kws)}</td>
        <td>${esc((r.reply_text || '').slice(0, 30))}</td>
        <td>${r.priority}</td>
        <td>${r.enabled ? '✅' : '⏸'}</td>
        <td>
          <button class="btn small" data-toggle-rr="${r.id}">${r.enabled ? '停用' : '启用'}</button>
          <button class="btn small danger" data-del-rr="${r.id}">删</button>
        </td>`;
      tb.appendChild(tr);
    }
    tb.querySelectorAll('[data-del-rr]').forEach(b => b.onclick = async () => {
      await API.del(`/api/reply-rules/${b.dataset.delRr}`);
      loadReplyRules();
    });
    tb.querySelectorAll('[data-toggle-rr]').forEach(b => b.onclick = async () => {
      const id = b.dataset.toggleRr;
      const enabled = b.textContent === '停用' ? 0 : 1;
      await API.put(`/api/reply-rules/${id}`, { enabled });
      loadReplyRules();
    });
  } catch (e) {}
}

async function loadTemplates() {
  try {
    const tpls = await API.get('/api/content-templates');
    const tb = $('tpl-table').querySelector('tbody');
    tb.innerHTML = tpls.length ? '' : '<tr><td colspan="5" class="hint">暂无模板</td></tr>';
    for (const t of tpls) {
      const tr = document.createElement('tr');
      tr.innerHTML = `<td>${t.id}</td><td>${esc(t.name)}</td><td>${esc(t.platform || '通用')}</td>
        <td>${esc((t.title_template || '').slice(0, 30))}</td>
        <td><button class="btn small danger" data-del-tpl="${t.id}">删</button></td>`;
      tb.appendChild(tr);
    }
    tb.querySelectorAll('[data-del-tpl]').forEach(b => b.onclick = async () => {
      await API.del(`/api/content-templates/${b.dataset.delTpl}`);
      loadTemplates();
    });
    // 预览选择器
    const sel = $('tpl-preview-select');
    if (sel) {
      sel.innerHTML = tpls.map(t => `<option value="${t.id}">${esc(t.name)}</option>`).join('');
    }
  } catch (e) {}
}

function bindPhase2() {
  // 分发分析
  const daRefresh = $('da-refresh');
  if (daRefresh) daRefresh.onclick = loadDistAnalytics;
  const daDays = $('da-days');
  if (daDays) daDays.onchange = loadDistAnalytics;

  // 互动管理
  const iaRefresh = $('ia-refresh');
  if (iaRefresh) iaRefresh.onclick = loadInteractions;
  const iaAutoAll = $('ia-auto-all');
  if (iaAutoAll) iaAutoAll.onclick = async () => {
    const msgs = await API.get('/api/interactions?status=unread');
    let count = 0;
    for (const m of msgs) {
      const r = await API.post(`/api/interactions/${m.id}/auto-reply`, {});
      if (r.ok) count++;
    }
    toast(`自动回复了 ${count} 条消息`, count ? 'ok' : 'warn');
    loadInteractions();
  };

  // 自动回复规则
  const rrAdd = $('rr-add');
  if (rrAdd) rrAdd.onclick = async () => {
    const name = $('rr-name').value.trim();
    const reply = $('rr-reply').value.trim();
    if (!name || !reply) return toast('请填写名称和回复内容', 'error');
    const matchType = $('rr-match').value;
    const keywords = matchType === 'keyword'
      ? JSON.stringify($('rr-keywords').value.split(/[,，]/).map(s => s.trim()).filter(Boolean))
      : '[]';
    await API.post('/api/reply-rules', {
      name, reply_text: reply, match_type: matchType,
      keywords, priority: parseInt($('rr-priority').value) || 0
    });
    toast('规则已添加', 'ok');
    $('rr-name').value = ''; $('rr-keywords').value = ''; $('rr-reply').value = '';
    loadReplyRules();
  };

  // 内容模板
  const tplAdd = $('tpl-add');
  if (tplAdd) tplAdd.onclick = async () => {
    const name = $('tpl-name').value.trim();
    if (!name) return toast('请填写模板名称', 'error');
    let vars = '{}';
    const varsInput = $('tpl-vars').value.trim();
    if (varsInput) {
      try { JSON.parse(varsInput); vars = varsInput; }
      catch (e) { return toast('变量 JSON 格式错误', 'error'); }
    }
    await API.post('/api/content-templates', {
      name, platform: $('tpl-platform').value,
      title_template: $('tpl-title').value,
      text_template: $('tpl-text').value,
      variables: vars
    });
    toast('模板已添加', 'ok');
    $('tpl-name').value = ''; $('tpl-title').value = ''; $('tpl-text').value = ''; $('tpl-vars').value = '';
    loadTemplates();
  };
  const tplPreview = $('tpl-preview-go');
  if (tplPreview) tplPreview.onclick = async () => {
    const tplId = parseInt($('tpl-preview-select').value);
    if (!tplId) return toast('请选择模板', 'error');
    let vars = {};
    const varsInput = $('tpl-preview-vars').value.trim();
    if (varsInput) {
      try { vars = JSON.parse(varsInput); }
      catch (e) { return toast('变量 JSON 格式错误', 'error'); }
    }
    const r = await API.post(`/api/content-templates/${tplId}/render`, { variables: vars });
    $('tpl-preview-result').textContent = `标题: ${r.title} | 正文: ${r.text.slice(0, 60)}`;
  };
}

// ---------- 阶段三: 发布场景模板 / 风控状态 ----------

async function loadPublishTemplates() {
  try {
    const tpls = await API.get('/api/publish-templates');
    const tb = $('pt-table').querySelector('tbody');
    tb.innerHTML = tpls.length ? '' : '<tr><td colspan="5" class="hint">暂无预置模板</td></tr>';
    for (const t of tpls) {
      const tr = document.createElement('tr');
      const vars = (t.variables || []).join(', ') || '—';
      tr.innerHTML = `<td>${esc(t.name)}</td><td>${esc(t.platform || '通用')}</td>
        <td>${(t.steps || []).length}</td><td class="hint">${esc(vars)}</td>
        <td><button class="btn small primary" data-pt-create="${esc(t.file)}">创建为场景</button></td>`;
      tb.appendChild(tr);
    }
    tb.querySelectorAll('[data-pt-create]').forEach(b => b.onclick = async () => {
      const name = await showPrompt({ title: '场景名称', message: '为这个模板创建的场景命名:' });
      if (name === null) return;
      const r = await API.post('/api/publish-templates/create-scenario',
        { filename: b.dataset.ptCreate, name });
      toast(`场景已创建: ${r.name} (ID: ${r.scenario_id})`, 'ok');
    });
  } catch (e) {}
}

async function loadRiskStatus() {
  try {
    const states = await API.get('/api/risk/status');
    const serials = Object.keys(states);
    const tb = $('risk-table').querySelector('tbody');
    const atRisk = serials.filter(s => states[s].risk);
    $('risk-summary').textContent = serials.length
      ? `${atRisk.length} 台设备处于风控状态 / ${serials.length} 台已记录`
      : '暂无风控记录';
    tb.innerHTML = serials.length ? '' : '<tr><td colspan="5" class="hint">暂无记录</td></tr>';
    for (const serial of serials) {
      const s = states[serial];
      const tr = document.createElement('tr');
      const dur = s.since ? Math.round((Date.now() / 1000 - s.since) / 60) + ' 分钟' : '—';
      tr.innerHTML = `<td class="dserial">${esc(serial)}</td>
        <td>${s.risk ? '🔴 风控中' : '🟢 正常'}</td>
        <td>${esc(s.reason || '—')}</td>
        <td class="hint">${dur}</td>
        <td>${s.risk ? `<button class="btn small" data-risk-clear="${esc(serial)}">解除</button>` : ''}</td>`;
      tb.appendChild(tr);
    }
    tb.querySelectorAll('[data-risk-clear]').forEach(b => b.onclick = async () => {
      await API.post(`/api/risk/clear/${encodeURIComponent(b.dataset.riskClear)}`);
      toast('风控已解除', 'ok');
      loadRiskStatus();
    });
  } catch (e) {}
}

function bindPhase3() {
  const riskRefresh = $('risk-refresh');
  if (riskRefresh) riskRefresh.onclick = loadRiskStatus;
}

init();

// ---------- 测试报告 ----------

async function loadReports() {
  try {
    const list = await API.get('/api/reports');
    const q = ($('rp-filter').value || '').trim().toLowerCase();
    const rows = list.filter(r => !q || String(r.scenario || '').toLowerCase().includes(q));
    const tb = $('rp-table').querySelector('tbody');
    tb.innerHTML = rows.length ? '' : '<tr><td colspan="8" class="hint">暂无报告</td></tr>';
    for (const r of rows) {
      const tr = document.createElement('tr');
      const sm = r.summary || {};
      const t = r.created_at ? new Date(r.created_at * 1000).toLocaleString('zh-CN', { hour12: false }) : '—';
      const badge = r.status === 'passed' ? '✅' : (r.status === 'failed' ? '❌' : '⏳');
      tr.innerHTML = `<td>${esc(r.scenario || '—')}</td><td>${badge}</td>` +
        `<td>${sm.devices ?? '—'}</td><td>${sm.steps_total ?? '—'}</td>` +
        `<td>${sm.steps_failed ?? 0}</td><td>${r.duration_s ?? '—'}s</td>` +
        `<td class="hint">${t}</td>` +
        `<td><button class="btn small" data-act="view">查看</button>` +
        `<button class="btn small" data-act="html">HTML</button>` +
        `<button class="btn small" data-act="xml">JUnit</button></td>`;
      tr.querySelector('[data-act="view"]').onclick = () => showReportDetail(r.report_id);
      tr.querySelector('[data-act="html"]').onclick = () => window.open(`/api/reports/${r.report_id}.html`, '_blank');
      tr.querySelector('[data-act="xml"]').onclick = () => window.open(`/api/reports/${r.report_id}.xml`, '_blank');
      tb.appendChild(tr);
    }
    const passed = rows.filter(r => r.status === 'passed').length;
    const failed = rows.filter(r => r.status === 'failed').length;
    $('rp-summary').textContent = `共 ${rows.length} 份 · 通过 ${passed} · 失败 ${failed}`;
  } catch (e) { toast(e.message, 'error'); }
}

async function showReportDetail(reportId) {
  try {
    const r = await API.get(`/api/reports/${reportId}`);
    const box = $('rp-detail');
    let html = `<div class="form-row"><b>${esc(r.scenario || '未命名')}</b>` +
      `<span class="hint">run=${esc(String(r.run_id || '').slice(0, 8))} · ${esc(r.status)} · ` +
      `${r.duration_s ?? 0}s · ${(r.devices && Object.keys(r.devices).length) || 0} 台设备</span></div>`;
    for (const [serial, d] of Object.entries(r.devices || {})) {
      html += `<div class="pane-card" style="margin:8px 0"><div class="form-row">` +
        `<span class="dserial">${esc(serial)}</span><span class="hint">${esc(d.status)}` +
        (d.error ? ` · ${esc(d.error)}` : '') +
        (d.failure_shot ? ` · 截图 ${esc(d.failure_shot)}` : '') +
        `</span></div>`;
      if (d.results && d.results.length) {
        html += '<table class="data-table"><thead><tr><th>#</th><th>步骤</th><th>耗时s</th><th>结果</th></tr></thead><tbody>';
        for (const step of d.results) {
          const bad = step.skipped || step.error;
          const detail = step.error || JSON.stringify(
            Object.fromEntries(Object.entries(step).filter(([k]) => !['index', 'type', 'elapsed'].includes(k))));
          html += `<tr class="${bad ? 'fail' : ''}"><td>${step.index}</td><td>${esc(step.type)}</td>` +
            `<td>${step.elapsed ?? ''}</td><td>${esc(String(detail))}</td></tr>`;
        }
        html += '</tbody></table>';
      }
      const m = d.metrics || {};
      if (m.samples) {
        html += '<table class="data-table"><thead><tr><th>CPU 峰值%</th><th>内存峰值%</th>' +
          '<th>电量</th><th>电池温度峰值℃</th><th>采样数</th></tr></thead><tbody><tr>' +
          `<td>${m.cpu_max ?? '—'}</td><td>${m.mem_max ?? '—'}</td>` +
          `<td>${m.battery_start ?? '—'} → ${m.battery_end ?? '—'}</td>` +
          `<td>${m.temp_max ?? '—'}</td><td>${m.samples}</td></tr></tbody></table>`;
      }
      html += '</div>';
    }
    box.innerHTML = html;
  } catch (e) { toast(e.message, 'error'); }
}

function bindReports() {
  $('rp-refresh').onclick = loadReports;
  $('rp-filter').onkeydown = (e) => { if (e.key === 'Enter') loadReports(); };
}

// ---------- 监控告警 ----------

const ALERT_KIND_NAMES = {
  offline: '设备离线', battery_low: '电量过低', battery_temp_high: '电池温度过高',
  storage_low: '存储不足', memory_low: '内存不足', unauthorized: '未授权',
};

async function loadMonitor() {
  loadHealth();
  loadAlertRules();
  loadAlerts();
  loadWebhook();
}

async function loadHealth() {
  try {
    const list = await API.get('/api/health');
    const box = $('mon-devices');
    if (!list.length) { box.innerHTML = '<span class="hint">暂无设备</span>'; return; }
    box.innerHTML = '';
    for (const d of list) {
      const h = d.health || {};
      const card = document.createElement('div');
      card.className = 'health-card';
      const bat = h.battery_level >= 0 ? `${h.battery_level}%` : '—';
      const temp = h.battery_temp >= 0 ? `${h.battery_temp}°C` : '—';
      const sto = h.storage_free_mb >= 0 ? `${(h.storage_free_mb / 1024).toFixed(1)}GB` : '—';
      const mem = h.mem_free_mb >= 0 ? `${(h.mem_free_mb / 1024).toFixed(1)}GB` : '—';
      card.innerHTML = `<span class="dserial">${esc(d.serial)}</span>
        <span class="health-item">🔋 ${bat}</span><span class="health-item">🌡 ${temp}</span>
        <span class="health-item">💾 ${sto}</span><span class="health-item">🧠 ${mem}</span>`;
      box.appendChild(card);
    }
  } catch (e) {}
}

async function loadAlertRules() {
  try {
    const rules = await API.get('/api/alert-rules');
    const tb = $('ar-table').querySelector('tbody');
    tb.innerHTML = rules.length ? '' : '<tr><td colspan="5" class="hint">暂无规则</td></tr>';
    for (const r of rules) {
      const tr = document.createElement('tr');
      tr.innerHTML = `<td>${r.id}</td><td>${esc(r.name)}</td><td>${ALERT_KIND_NAMES[r.kind] || r.kind}</td>
        <td>${r.threshold || '—'}</td><td><button class="btn small danger" data-del="${r.id}">删</button></td>`;
      tb.appendChild(tr);
    }
    tb.querySelectorAll('[data-del]').forEach(b => b.onclick = async () => {
      await API.del(`/api/alert-rules/${b.dataset.del}`);
      loadAlertRules();
    });
  } catch (e) {}
}

async function loadAlerts() {
  try {
    const list = await API.get('/api/alerts?limit=50');
    const box = $('al-list');
    box.innerHTML = list.length ? '' : '<span class="hint">暂无告警</span>';
    for (const a of list) {
      const t = new Date(a.ts * 1000).toLocaleString('zh-CN', { hour12: false });
      const div = document.createElement('div');
      div.innerHTML = `[${t}] <b>${a.level === 'critical' ? '🔴' : '🟡'}</b> ${esc(a.message)}
        <button class="btn small" data-ack="${a.id}">确认</button>`;
      box.appendChild(div);
    }
    box.querySelectorAll('[data-ack]').forEach(b => b.onclick = async () => {
      await API.post(`/api/alerts/${b.dataset.ack}/ack`);
      loadAlerts();
    });
  } catch (e) {}
}

async function loadWebhook() {
  try {
    const cfg = await API.get('/api/webhook');
    $('wh-url').value = cfg.url || '';
    $('wh-enabled').checked = !!cfg.enabled;
  } catch (e) {}
}

function bindMonitor() {
  $('mon-refresh').onclick = loadHealth;
  $('ar-add').onclick = async () => {
    const name = $('ar-name').value.trim();
    if (!name) return toast('请输入规则名', 'error');
    await API.post('/api/alert-rules', { name, kind: $('ar-kind').value, threshold: parseInt($('ar-threshold').value) || 0 });
    toast('规则已添加', 'ok');
    loadAlertRules();
  };
  $('wh-save').onclick = async () => {
    await API.put('/api/webhook', { url: $('wh-url').value.trim(), enabled: $('wh-enabled').checked });
    toast('Webhook 已保存', 'ok');
  };
  $('wh-test').onclick = async () => {
    await API.put('/api/webhook', { url: $('wh-url').value.trim(), enabled: $('wh-enabled').checked });
    await API.post('/api/webhook/test');
    toast('测试消息已发送', 'ok');
  };
}

// ---------- 阶段四: 竞品采集 / A-B测试 / 情感分析 / 多机协作 ----------

async function loadCompetitorSources() {
  try {
    const sources = await API.get('/api/competitor-sources');
    const tb = $('cs-table').querySelector('tbody');
    tb.innerHTML = sources.length ? '' : '<tr><td colspan="7" class="hint">暂无采集源</td></tr>';
    for (const s of sources) {
      const tr = document.createElement('tr');
      const lastT = s.last_collect ? new Date(s.last_collect * 1000).toLocaleString('zh-CN', {hour12:false}) : '—';
      const err = s.last_error ? ` <span style="color:var(--bad)">错误</span>` : '正常';
      tr.innerHTML = `<td>${esc(s.name)}</td><td>${esc(s.platform||'')}</td><td>${s.source_type}</td>
        <td>${s.total_collected||0}</td><td>${lastT}</td><td>${err}</td>
        <td><button class="btn small" data-collect="${s.id}">采集</button>
        <button class="btn small danger" data-del="${s.id}">删</button></td>`;
      tb.appendChild(tr);
    }
    tb.querySelectorAll('[data-collect]').forEach(b => b.onclick = async () => {
      toast('正在采集…', 'info');
      const r = await API.post(`/api/competitor-sources/${b.dataset.collect}/collect`);
      toast(`采集完成，新增 ${r.new_items} 条`, 'ok');
      loadCompetitorSources();
      loadCompetitorContents();
    });
    tb.querySelectorAll('[data-del]').forEach(b => b.onclick = async () => {
      await API.del(`/api/competitor-sources/${b.dataset.del}`);
      loadCompetitorSources();
    });
    // 更新来源下拉
    const sel = $('cc-source');
    sel.innerHTML = '<option value="0">全部来源</option>';
    for (const s of sources) {
      sel.innerHTML += `<option value="${s.id}">${esc(s.name)}</option>`;
    }
  } catch (e) {}
}

async function loadCompetitorContents() {
  try {
    const sid = parseInt($('cc-source').value) || 0;
    const status = $('cc-status').value;
    const params = new URLSearchParams();
    if (sid) params.set('source_id', sid);
    if (status) params.set('status', status);
    const items = await API.get(`/api/competitor-contents?${params}`);
    const tb = $('cc-table').querySelector('tbody');
    tb.innerHTML = items.length ? '' : '<tr><td colspan="6" class="hint">暂无内容</td></tr>';
    for (const c of items) {
      const tr = document.createElement('tr');
      const statusLabel = {new:'<span style="color:var(--ok)">新</span>', reviewed:'已审阅', promoted:'已转用'}[c.status] || c.status;
      tr.innerHTML = `<td title="${esc(c.content||'').slice(0,100)}">${esc(c.title)}</td>
        <td>${esc(c.source_name||'')}</td><td>${esc(c.platform||'')}</td><td>${esc(c.author||'')}</td>
        <td>${statusLabel}</td>
        <td>${c.status==='new' ? `<button class="btn small primary" data-promote="${c.id}">转为内容</button>` : ''}
        <button class="btn small danger" data-del="${c.id}">删</button></td>`;
      tb.appendChild(tr);
    }
    tb.querySelectorAll('[data-promote]').forEach(b => b.onclick = async () => {
      await API.post(`/api/competitor-contents/${b.dataset.promote}/promote`);
      toast('已转为自有内容', 'ok');
      loadCompetitorContents();
    });
    tb.querySelectorAll('[data-del]').forEach(b => b.onclick = async () => {
      await API.del(`/api/competitor-contents/${b.dataset.del}`);
      loadCompetitorContents();
    });
  } catch (e) {}
}

async function loadAbTests() {
  try {
    const tests = await API.get('/api/ab-tests');
    const tb = $('abt-table').querySelector('tbody');
    tb.innerHTML = tests.length ? '' : '<tr><td colspan="5" class="hint">暂无测试</td></tr>';
    const statusLabels = {draft:'草稿', running:'进行中', concluded:'已结束'};
    for (const t of tests) {
      const tr = document.createElement('tr');
      const ct = new Date(t.created_at).toLocaleString('zh-CN', {hour12:false});
      tr.innerHTML = `<td>${esc(t.name)}</td><td>${statusLabels[t.status]||t.status}</td>
        <td>${(t.variants||[]).length}</td><td>${ct}</td>
        <td><button class="btn small" data-view="${t.id}">详情</button>
        ${t.status==='draft' ? `<button class="btn small primary" data-launch="${t.id}">启动</button>` : ''}
        ${t.status==='running' ? `<button class="btn small" data-analytics="${t.id}">分析</button>
        <button class="btn small primary" data-conclude="${t.id}">结束</button>` : ''}
        <button class="btn small danger" data-del="${t.id}">删</button></td>`;
      tb.appendChild(tr);
    }
    tb.querySelectorAll('[data-view]').forEach(b => b.onclick = () => viewAbTest(parseInt(b.dataset.view)));
    tb.querySelectorAll('[data-launch]').forEach(b => b.onclick = async () => {
      await API.post(`/api/ab-tests/${b.dataset.launch}/launch`, {scheduled_at: Date.now()/1000});
      toast('测试已启动', 'ok');
      loadAbTests();
    });
    tb.querySelectorAll('[data-analytics]').forEach(b => b.onclick = () => viewAbTest(parseInt(b.dataset.analytics)));
    tb.querySelectorAll('[data-conclude]').forEach(b => b.onclick = async () => {
      await API.post(`/api/ab-tests/${b.dataset.conclude}/conclude`, {});
      toast('测试已结束', 'ok');
      loadAbTests();
    });
    tb.querySelectorAll('[data-del]').forEach(b => b.onclick = async () => {
      await API.del(`/api/ab-tests/${b.dataset.del}`);
      loadAbTests();
    });
  } catch (e) {}
}

async function viewAbTest(testId) {
  try {
    const data = await API.get(`/api/ab-tests/${testId}/analytics`);
    const detail = $('abt-detail');
    if (!data.variants || !data.variants.length) {
      detail.innerHTML = '<div class="hint">该测试暂无变体。在下方添加变体后启动测试。</div>' +
        `<div class="form-row" style="margin-top:8px">
        <input id="abv-key" placeholder="变体标识(A/B/C)" style="width:100px">
        <input id="abv-title" placeholder="标题" style="width:160px">
        <input id="abv-text" placeholder="正文" style="flex:1">
        <select id="abv-account"></select>
        <button class="btn small primary" id="abv-add">添加变体</button></div>`;
    } else {
      let html = '<table class="data-table"><thead><tr><th>变体</th><th>标题</th><th>浏览</th><th>点赞</th><th>评论</th><th>分享</th><th>互动分</th><th>互动率</th></tr></thead><tbody>';
      for (const v of data.ranked) {
        const isLeader = data.leader && data.leader.id === v.id;
        html += `<tr style="${isLeader?'background:rgba(0,200,100,0.1)':''}">
          <td>${esc(v.variant_key)} ${isLeader?'🏆':''}</td><td>${esc(v.title)}</td>
          <td>${v.views}</td><td>${v.likes}</td><td>${v.comments}</td><td>${v.shares}</td>
          <td><b>${v.engagement_score}</b></td><td>${v.engagement_rate}%</td></tr>`;
      }
      html += '</tbody></table>';
      detail.innerHTML = html;
    }
    // 绑定变体添加
    const addBtn = $('abv-add');
    if (addBtn) {
      // 填充账号下拉
      const accSel = $('abv-account');
      try {
        const accounts = await API.get('/api/accounts');
        accSel.innerHTML = '<option value="0">选择账号</option>';
        for (const a of accounts) accSel.innerHTML += `<option value="${a.id}">${esc(a.name)}(${esc(a.platform)})</option>`;
      } catch(e){}
      addBtn.onclick = async () => {
        await API.post(`/api/ab-tests/${testId}/variants`, {
          variant_key: $('abv-key').value.trim(),
          title: $('abv-title').value.trim(),
          text: $('abv-text').value,
          account_id: parseInt($('abv-account').value) || 0,
        });
        toast('变体已添加', 'ok');
        viewAbTest(testId);
      };
    }
  } catch (e) {}
}

async function loadSentimentSummary() {
  try {
    const data = await API.get('/api/sentiment/summary');
    const badge = $('sa-summary-badge');
    const summary = $('sa-summary');
    let negCount = 0;
    for (const item of (data.by_label || [])) {
      if (item.sentiment === 'negative') negCount = item.cnt;
    }
    badge.textContent = negCount > 0 ? `${negCount} 条负面` : '';
    badge.style.color = negCount > 0 ? 'var(--bad)' : '';
    let html = `总消息: ${data.total} | `;
    for (const item of (data.by_label || [])) {
      const label = {negative:'负面', positive:'正面', neutral:'中性', unknown:'未分析'}[item.sentiment] || item.sentiment;
      html += `${label}: ${item.cnt} (均分${(item.avg_score||0).toFixed(2)}) `;
    }
    summary.innerHTML = html;
  } catch (e) {}
}

async function loadSentimentMessages() {
  try {
    const sentiment = $('sa-sentiment').value;
    const params = new URLSearchParams();
    if (sentiment) params.set('sentiment', sentiment);
    const msgs = await API.get(`/api/interactions/by-sentiment?${params}`);
    const tb = $('sa-table').querySelector('tbody');
    tb.innerHTML = msgs.length ? '' : '<tr><td colspan="6" class="hint">暂无数据</td></tr>';
    const sentimentColors = {negative:'var(--bad)', positive:'var(--ok)', neutral:'var(--dim)', unknown:'var(--dim)'};
    const sentimentLabels = {negative:'负面', positive:'正面', neutral:'中性', unknown:'未分析'};
    for (const m of msgs) {
      const tr = document.createElement('tr');
      const t = m.created_at || '';
      const color = sentimentColors[m.sentiment] || '';
      tr.innerHTML = `<td>${t}</td><td>${esc(m.account_name||'')}</td>
        <td title="${esc(m.content||'')}">${esc((m.content||'').slice(0,50))}</td>
        <td style="color:${color}">${sentimentLabels[m.sentiment]||m.sentiment}</td>
        <td>${(m.sentiment_score||0).toFixed(2)}</td>
        <td><button class="btn small" data-analyze="${m.id}">分析</button></td>`;
      tb.appendChild(tr);
    }
    tb.querySelectorAll('[data-analyze]').forEach(b => b.onclick = async () => {
      const r = await API.post(`/api/interactions/${b.dataset.analyze}/analyze`);
      toast(`情感分: ${r.score} (${r.label})`, r.label === 'negative' ? 'error' : 'ok');
      loadSentimentMessages();
      loadSentimentSummary();
    });
  } catch (e) {}
}

async function loadRelayFlows() {
  try {
    const flows = await API.get('/api/relay-flows');
    const tb = $('rf-table').querySelector('tbody');
    tb.innerHTML = flows.length ? '' : '<tr><td colspan="5" class="hint">暂无流水线</td></tr>';
    for (const f of flows) {
      const tr = document.createElement('tr');
      let devices = [];
      try { devices = JSON.parse(f.device_order || '[]'); } catch(e){}
      const statusLabels = {idle:'空闲', running:'运行中', done:'完成'};
      tr.innerHTML = `<td>${esc(f.name)}</td><td>${esc(f.description||'')}</td>
        <td>${devices.length}</td><td>${statusLabels[f.status]||f.status}</td>
        <td><button class="btn small primary" data-run="${f.id}">运行</button>
        <button class="btn small danger" data-del="${f.id}">删</button></td>`;
      tb.appendChild(tr);
    }
    tb.querySelectorAll('[data-run]').forEach(b => b.onclick = async () => {
      toast('正在启动流水线…', 'info');
      const r = await API.post(`/api/relay-flows/${b.dataset.run}/run`);
      toast(`流水线已启动，设备: ${r.devices.join(', ')}`, 'ok');
      loadRelayFlows();
    });
    tb.querySelectorAll('[data-del]').forEach(b => b.onclick = async () => {
      await API.del(`/api/relay-flows/${b.dataset.del}`);
      loadRelayFlows();
    });
  } catch (e) {}
}

function bindPhase4() {
  // 竞品采集
  $('cs-add').onclick = async () => {
    const name = $('cs-name').value.trim();
    const url = $('cs-url').value.trim();
    if (!name || !url) return toast('名称和URL不能为空', 'error');
    await API.post('/api/competitor-sources', {
      name, url, platform: $('cs-platform').value.trim(),
      source_type: $('cs-type').value,
    });
    toast('采集源已添加', 'ok');
    $('cs-name').value = ''; $('cs-url').value = ''; $('cs-platform').value = '';
    loadCompetitorSources();
  };
  $('cs-collect-all').onclick = async () => {
    toast('正在执行全量采集…', 'info');
    const r = await API.post('/api/competitor-collect/run');
    toast(`采集完成，新增 ${r.new_items} 条`, 'ok');
    loadCompetitorSources();
    loadCompetitorContents();
  };
  $('cc-refresh').onclick = loadCompetitorContents;
  $('cc-source').onchange = loadCompetitorContents;
  $('cc-status').onchange = loadCompetitorContents;

  // A/B 测试
  $('abt-add').onclick = async () => {
    const name = $('abt-name').value.trim();
    if (!name) return toast('请输入测试名称', 'error');
    await API.post('/api/ab-tests', { name });
    toast('测试已创建', 'ok');
    $('abt-name').value = '';
    loadAbTests();
  };

  // 情感分析
  $('sa-analyze').onclick = async () => {
    toast('正在批量分析…', 'info');
    const r = await API.post('/api/interactions/analyze-sentiment', { limit: 200 });
    toast(`分析完成: 负面${r.negative} 正面${r.positive} 中性${r.neutral}`, 'ok');
    loadSentimentSummary();
    loadSentimentMessages();
  };
  $('sa-refresh').onclick = () => { loadSentimentSummary(); loadSentimentMessages(); };
  $('sa-sentiment').onchange = loadSentimentMessages;

  // 多机协作
  $('rf-add').onclick = async () => {
    const name = $('rf-name').value.trim();
    if (!name) return toast('请输入流水线名称', 'error');
    // 默认使用当前选中的设备作为设备顺序
    const deviceOrder = Array.from(document.querySelectorAll('.device-cb:checked')).map(cb => cb.value);
    await API.post('/api/relay-flows', {
      name, description: $('rf-desc').value.trim(),
      steps: [], device_order: deviceOrder,
    });
    toast('流水线已创建', 'ok');
    $('rf-name').value = ''; $('rf-desc').value = '';
    loadRelayFlows();
  };
}
