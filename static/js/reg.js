/* TikTok 账号自动注册与人工过验证接管前端模块（RegUI）
 * 支持手机群控 App + PC 浏览器 (www.tiktok.com) 双通道、通配符别名规则及去重档案。
 */
(function () {
  'use strict';

  const STATUS_META = {
    queued: { label: '排队中', cls: '' },
    running: { label: '执行中', cls: 'accent' },
    waiting_otp: { label: '等待邮箱验证码', cls: 'accent' },
    paused_captcha: { label: '人机验证 · 需手动过滑块', cls: 'bad' },
    paused_manual: { label: '暂停 · 需人工处理', cls: 'warn' },
    success: { label: '注册成功', cls: 'ok' },
    failed: { label: '失败', cls: 'bad' },
    stopped: { label: '已停止', cls: '' },
  };

  let _mailList = [];
  let _tasks = [];
  let _archive = { file_path: '', count: 0, items: [] };
  let _timer = null;
  let _bound = false;
  let _revealedPwd = {};

  const $ = (id) => document.getElementById(id);

  function authHeaders(extra) {
    const h = Object.assign({}, extra || {});
    if (typeof AuthToken !== 'undefined' && AuthToken.get()) {
      h.Authorization = 'Bearer ' + AuthToken.get();
    }
    return h;
  }

  async function regDelete(url) {
    const r = await fetch(url, { method: 'DELETE', headers: authHeaders() });
    if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
    return r.json();
  }

  function safeEsc(s) {
    if (typeof esc === 'function') return esc(s);
    return String(s ?? '').replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[c]));
  }

  function notify(msg, type) {
    if (typeof toast === 'function') {
      toast(msg, type);
    }
  }

  function getSelectedSerials() {
    if (typeof window.appSelectedDevices === 'function') {
      return window.appSelectedDevices() || [];
    }
    return [];
  }

  function fmtTs(ts) {
    if (!ts) return '-';
    const d = new Date(Number(ts) * 1000);
    const pad = (n) => String(n).padStart(2, '0');
    return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }

  function shotUrlFromPath(raw) {
    const s = String(raw || '').replace(/\\/g, '/');
    if (!s) return '';
    if (s.startsWith('/captures/')) return s;
    const idx = s.lastIndexOf('/captures/');
    return idx >= 0 ? s.slice(idx) : '/captures/' + encodeURIComponent(s.split('/').pop());
  }

  function isWebSerial(serial) {
    return String(serial || '').startsWith('web:');
  }

  function syncTargetHint() {
    const target = ($('reg-target') || {}).value || 'mobile';
    const cntInp = $('reg-web-count');
    const startBtn = $('reg-start-btn');
    const hintEl = $('reg-selected-hint');
    if (cntInp) cntInp.classList.toggle('hidden', target !== 'web');
    if (startBtn) {
      startBtn.textContent = target === 'web' ? '启动 PC 浏览器注册 (www.tiktok.com)' : '启动选中设备注册';
    }
    if (!hintEl) return;
    if (target === 'web') {
      const cnt = Math.max(1, Math.min(5, Number((cntInp && cntInp.value) || 1)));
      hintEl.textContent = `将使用本机 Chrome 打开 www.tiktok.com 依次/并发启动 ${cnt} 个注册窗口`;
      return;
    }
    const serials = getSelectedSerials();
    hintEl.textContent = serials.length
      ? `已选 ${serials.length} 台设备: ${serials.slice(0, 3).join(', ')}${serials.length > 3 ? ' ...' : ''}`
      : '请先在左侧设备栏勾选至少 1 台在线设备（或切换为 PC 浏览器模式）';
  }

  function renderKPIs() {
    const running = _tasks.filter((t) => t.status === 'running' || t.status === 'waiting_otp' || t.status === 'queued').length;
    const captcha = _tasks.filter((t) => t.status === 'paused_captcha' || t.status === 'paused_manual').length;
    const success = _tasks.filter((t) => t.status === 'success').length;
    const availMail = _mailList.filter((m) => m.status === 'available').length;

    if ($('reg-stat-running')) $('reg-stat-running').textContent = String(running);
    if ($('reg-stat-captcha')) $('reg-stat-captcha').textContent = String(captcha);
    if ($('reg-stat-success')) $('reg-stat-success').textContent = String(success);
    if ($('reg-stat-mail')) $('reg-stat-mail').textContent = `${availMail} / ${_mailList.length}`;

    const banner = $('reg-captcha-banner');
    const pausedTasks = _tasks.filter((t) => t.status === 'paused_captcha' || t.status === 'paused_manual');
    if (banner) {
      banner.classList.toggle('hidden', pausedTasks.length === 0);
      const listEl = $('reg-captcha-summary');
      if (listEl && pausedTasks.length > 0) {
        listEl.innerHTML = pausedTasks.map((t) => {
          const openBtn = isWebSerial(t.serial)
            ? `<button type="button" class="btn small" data-reg-act="focus" data-id="${t.id}">前置浏览器过验证</button>`
            : `<button type="button" class="btn small" data-reg-act="mirror" data-serial="${safeEsc(t.serial)}">投屏过验证</button>`;
          return `
            <div class="reg-captcha-item">
              <span class="mono" style="font-weight:600">${safeEsc(t.serial)}</span>
              <span class="hint">${safeEsc(t.detail || '等待手动处理')}</span>
              <div class="reg-inline-actions">
                ${openBtn}
                <button type="button" class="btn small primary" data-reg-act="resume" data-id="${t.id}">已过验证，继续</button>
              </div>
            </div>
          `;
        }).join('');
      }
    }
  }

  function renderMailSelect() {
    const sel = $('reg-mail-select');
    if (!sel) return;
    const prev = sel.value;
    const mode = ($('reg-mode') || {}).value || 'plus_alias';
    const headOpt = mode === 'pool'
      ? '<option value="">-- 自动按序分配未用邮箱 --</option>'
      : '<option value="">-- 选择默认可用邮箱 --</option>';
    sel.innerHTML = headOpt + _mailList.map((m) => {
      const tag = m.status === 'used' ? ' [已用]' : '';
      const aliasTag = m.alias_pattern ? ` [${m.alias_pattern}]` : '';
      const lbl = m.label ? `${m.label} · ${m.email}` : m.email;
      return `<option value="${m.id}">${safeEsc(lbl + aliasTag + tag)}</option>`;
    }).join('');
    if (prev && _mailList.some((m) => String(m.id) === prev)) {
      sel.value = prev;
    }
  }

  function renderMailTable() {
    const tbody = document.querySelector('#reg-mail-table tbody');
    if (!tbody) return;
    if (!_mailList.length) {
      tbody.innerHTML = '<tr><td colspan="4" class="hint">尚未配置收信邮箱，请在上方表单添加 IMAP/POP3 邮箱。</td></tr>';
      return;
    }
    tbody.innerHTML = _mailList.map((m) => {
      const stCls = m.status === 'available' ? 'ok' : (m.status === 'used' ? 'warn' : '');
      const stLbl = m.status === 'available' ? '可用' : (m.status === 'used' ? '已用' : '停用');
      const proto = m.last_protocol ? `<span class="wu-pill">${safeEsc(m.last_protocol)}</span>` : '<span class="hint">未测试</span>';
      const aliasNote = m.alias_pattern ? `<div class="hint mono">规则: ${safeEsc(m.alias_pattern)}</div>` : '';
      const errNote = m.last_error ? `<div class="hint" style="color:var(--bad);margin-top:2px">${safeEsc(m.last_error.slice(0, 80))}</div>` : '';
      return `<tr>
        <td>
          <div style="font-weight:600" class="mono">${safeEsc(m.email)}</div>
          <div class="hint">${safeEsc(m.label || m.imap_host || '自动推断主机')} · 协议: ${safeEsc(m.security || 'auto')} ${proto}</div>
          ${aliasNote}${errNote}
        </td>
        <td><span class="wu-pill ${stCls}">${stLbl}</span></td>
        <td class="mono">${Number(m.used_count || 0)}</td>
        <td>
          <div class="reg-inline-actions">
            <button type="button" class="btn small" data-mail-act="test" data-id="${m.id}">测通</button>
            <button type="button" class="btn small" data-mail-act="edit" data-id="${m.id}">编辑</button>
            <button type="button" class="btn small danger" data-mail-act="del" data-id="${m.id}">删</button>
          </div>
        </td>
      </tr>`;
    }).join('');
  }

  function renderArchive() {
    if ($('reg-archive-count')) $('reg-archive-count').textContent = `${Number(_archive.count || 0)} 个`;
    if ($('reg-archive-path')) {
      $('reg-archive-path').textContent = _archive.file_path ? `去重文件路径: ${_archive.file_path}` : '';
    }
    const listEl = $('reg-archive-list');
    if (!listEl) return;
    const items = _archive.items || [];
    if (!items.length) {
      listEl.innerHTML = '<div class="hint">暂无成功注册存档记录（成功后自动写入去重文件，下次不会重复使用）。</div>';
      return;
    }
    listEl.innerHTML = items.slice(0, 30).map((it) => (
      `<div>${safeEsc(it.email)} <span style="opacity:0.65">${safeEsc(it.meta || '')}</span></div>`
    )).join('');
  }

  function renderTasksTable() {
    const tbody = document.querySelector('#reg-tasks-table tbody');
    if (!tbody) return;
    if (!_tasks.length) {
      tbody.innerHTML = '<tr><td colspan="5" class="hint">暂无注册任务，配置收信邮箱并选择手机设备或 PC 浏览器后点击启动。</td></tr>';
      return;
    }
    tbody.innerHTML = _tasks.map((t) => {
      const meta = STATUS_META[t.status] || { label: t.status || '-', cls: '' };
      const paused = t.status === 'paused_captcha' || t.status === 'paused_manual';
      const active = t.status === 'running' || t.status === 'waiting_otp' || t.status === 'queued';
      const shownPwd = _revealedPwd[t.id] ? t.password : (t.password ? '••••••••••••' : '-');
      const shotUrl = shotUrlFromPath(t.screenshot_path);
      const otpTag = t.otp_code ? `<span class="wu-pill accent mono">验证码 ${safeEsc(t.otp_code)}</span>` : '';
      const accLink = t.account_id
        ? `<span class="wu-pill ok mono">账号 #${t.account_id}</span>`
        : '';
      const web = isWebSerial(t.serial);

      const ops = [];
      if (paused) {
        if (web) {
          ops.push(`<button type="button" class="btn small" data-reg-act="focus" data-id="${t.id}">前置浏览器过验证</button>`);
        } else {
          ops.push(`<button type="button" class="btn small" data-reg-act="mirror" data-serial="${safeEsc(t.serial)}">投屏过验证</button>`);
        }
        ops.push(`<button type="button" class="btn small primary" data-reg-act="resume" data-id="${t.id}">已过验证，继续</button>`);
      } else if (active) {
        if (web) {
          ops.push(`<button type="button" class="btn small" data-reg-act="focus" data-id="${t.id}">前置浏览</button>`);
        } else {
          ops.push(`<button type="button" class="btn small" data-reg-act="mirror" data-serial="${safeEsc(t.serial)}">实时投屏</button>`);
        }
        ops.push(`<button type="button" class="btn small warn" data-reg-act="stop" data-id="${t.id}">停止</button>`);
      } else if (!web) {
        ops.push(`<button type="button" class="btn small" data-reg-act="mirror" data-serial="${safeEsc(t.serial)}">投屏</button>`);
      }
      ops.push(`<button type="button" class="btn small danger" data-reg-act="del" data-id="${t.id}">删除</button>`);

      return `<tr class="${paused ? 'wu-risk-row' : ''}">
        <td>
          <div class="mono" style="font-weight:600">${safeEsc(t.serial)}</div>
          <div class="hint mono">${web ? 'PC-WEB' : 'MOBILE'} · ${safeEsc(t.platform || 'tiktok').toUpperCase()} · ${safeEsc(t.mode || 'single')}</div>
          <div class="hint mono">${fmtTs(t.updated_at || t.created_at)}</div>
        </td>
        <td>
          <div class="mono" style="font-weight:600">${safeEsc(t.email)}</div>
          <div class="hint mono">用户: ${safeEsc(t.username || '-')} · 生日: ${safeEsc(t.birthday || '-')}</div>
        </td>
        <td>
          <div class="reg-pwd-cell">
            <code class="mono reg-pwd-code">${safeEsc(shownPwd)}</code>
            <button type="button" class="btn small" data-reg-act="toggle-pwd" data-id="${t.id}">${_revealedPwd[t.id] ? '隐' : '显'}</button>
            <button type="button" class="btn small" data-reg-act="copy-pwd" data-id="${t.id}">复制</button>
          </div>
          <div style="margin-top:4px;display:flex;gap:4px;flex-wrap:wrap">${otpTag}${accLink}</div>
        </td>
        <td>
          <span class="wu-pill ${meta.cls}">${safeEsc(meta.label)}</span>
          <div class="hint" style="margin-top:4px;word-break:break-word">${safeEsc(t.detail || t.step || '-')}</div>
          ${shotUrl ? `<a class="wu-shot-link" href="${shotUrl}" target="_blank">查看现场截图</a>` : ''}
        </td>
        <td><div class="reg-inline-actions">${ops.join('')}</div></td>
      </tr>`;
    }).join('');
  }

  async function loadAll() {
    syncTargetHint();
    try {
      const [mails, tasks, archive] = await Promise.all([
        API.get('/api/reg/mail_accounts'),
        API.get('/api/reg/tasks?limit=100'),
        API.get('/api/reg/registered_emails').catch(() => ({ file_path: '', count: 0, items: [] })),
      ]);
      _mailList = (mails && mails.items) || [];
      _tasks = (tasks && tasks.items) || [];
      _archive = archive || { file_path: '', count: 0, items: [] };
      renderKPIs();
      renderMailSelect();
      renderMailTable();
      renderArchive();
      renderTasksTable();
    } catch (err) {
      /* 静默轮询异常 */
    }
  }

  function readMailForm() {
    return {
      id: ($('reg-mail-id') || {}).value ? Number($('reg-mail-id').value) : null,
      label: (($('reg-mail-label') || {}).value || '').trim(),
      email: (($('reg-mail-email') || {}).value || '').trim(),
      password: (($('reg-mail-password') || {}).value || ''),
      imap_host: (($('reg-mail-host') || {}).value || '').trim(),
      imap_port: Number(($('reg-mail-port') || {}).value || 0),
      security: ($('reg-mail-security') || {}).value || 'auto',
      alias_pattern: (($('reg-mail-alias') || {}).value || '').trim(),
      status: ($('reg-mail-status') || {}).value || 'available',
    };
  }

  function fillMailForm(item) {
    if ($('reg-mail-id')) $('reg-mail-id').value = item ? String(item.id) : '';
    if ($('reg-mail-label')) $('reg-mail-label').value = item ? (item.label || '') : '';
    if ($('reg-mail-email')) $('reg-mail-email').value = item ? (item.email || '') : '';
    if ($('reg-mail-password')) {
      $('reg-mail-password').value = '';
      $('reg-mail-password').placeholder = item && item.password_set ? '已保存（留空保持不变）' : '邮箱登录密码 / 授权码';
    }
    if ($('reg-mail-host')) $('reg-mail-host').value = item ? (item.imap_host || '') : '';
    if ($('reg-mail-port')) $('reg-mail-port').value = item ? String(item.imap_port || 0) : '0';
    if ($('reg-mail-security')) $('reg-mail-security').value = item ? (item.security || 'auto') : 'auto';
    if ($('reg-mail-alias')) $('reg-mail-alias').value = item ? (item.alias_pattern || '') : '';
    if ($('reg-mail-status')) $('reg-mail-status').value = item ? (item.status || 'available') : 'available';
  }

  async function saveMail() {
    const payload = readMailForm();
    if (!payload.email || !payload.email.includes('@')) {
      return notify('请填写有效的邮箱地址', 'error');
    }
    if (!payload.id && !payload.password) {
      return notify('首次添加邮箱需填写密码或授权码', 'error');
    }
    try {
      await API.post('/api/reg/mail_accounts', payload);
      notify('邮箱配置已保存', 'ok');
      fillMailForm(null);
      await loadAll();
    } catch (err) {
      notify(`保存邮箱失败: ${err.message || err}`, 'error');
    }
  }

  async function testMailConnection(overrideId) {
    const out = $('reg-mail-test-result');
    if (out) {
      out.className = 'hint mono';
      out.textContent = '正在探测 IMAP/POP3 连通性...';
    }
    const payload = overrideId ? { id: Number(overrideId) } : readMailForm();
    try {
      const res = await API.post('/api/reg/mail/test', payload);
      if (out) {
        if (res.ok) {
          out.className = 'hint mono reg-test-ok';
          out.textContent = `连通成功: 协议=${res.protocol} · 收件箱=${res.inbox_count} 封 · 耗时=${res.latency_ms}ms`;
        } else {
          out.className = 'hint mono reg-test-bad';
          out.textContent = `连接失败: ${res.error || '未知错误'}`;
        }
      }
      if (res.ok) {
        notify(`邮箱测试通过 (${res.protocol}, ${res.inbox_count} 封邮件)`, 'ok');
      } else {
        notify(`邮箱测试失败: ${res.error || ''}`, 'error');
      }
      await loadAll();
    } catch (err) {
      if (out) {
        out.className = 'hint mono reg-test-bad';
        out.textContent = `测试请求异常: ${err.message || err}`;
      }
      notify(`邮箱测试异常: ${err.message || err}`, 'error');
    }
  }

  async function startRegistration() {
    const target = ($('reg-target') || {}).value || 'mobile';
    const serials = target === 'web' ? [] : getSelectedSerials();
    if (target !== 'web' && !serials.length) {
      return notify('手机端注册请先在左侧设备栏勾选至少 1 台在线设备（或切换为 PC 浏览器模式）', 'warn');
    }
    const mailVal = ($('reg-mail-select') || {}).value || '';
    const mode = ($('reg-mode') || {}).value || 'plus_alias';
    const payload = {
      serials,
      target,
      web_count: Number(($('reg-web-count') || {}).value || 1),
      alias_pattern: (($('reg-alias-pattern') || {}).value || '').trim(),
      platform: 'tiktok',
      mode,
      mail_config_id: mailVal ? Number(mailVal) : null,
      birthday: (($('reg-birthday') || {}).value || '').trim(),
      custom_username: (($('reg-username') || {}).value || '').trim(),
      custom_password: (($('reg-password') || {}).value || '').trim(),
    };
    try {
      const res = await API.post('/api/reg/start', payload);
      const okCnt = (res.started || []).length;
      const skipCnt = (res.skipped || []).length;
      if (okCnt > 0) {
        notify(`已启动 ${okCnt} 个注册任务${skipCnt ? `（跳过 ${skipCnt} 项）` : ''}`, 'ok');
      } else {
        const reason = (res.skipped && res.skipped[0] && res.skipped[0].reason) || res.reason || '未启动';
        notify(`未启动任务: ${reason}`, 'warn');
      }
      await loadAll();
    } catch (err) {
      notify(`启动注册失败: ${err.message || err}`, 'error');
    }
  }

  function bindOnce() {
    if (_bound) return;
    _bound = true;

    if ($('reg-mail-save-btn')) $('reg-mail-save-btn').onclick = saveMail;
    if ($('reg-mail-test-btn')) $('reg-mail-test-btn').onclick = () => testMailConnection(null);
    if ($('reg-mail-reset-btn')) $('reg-mail-reset-btn').onclick = () => fillMailForm(null);
    if ($('reg-start-btn')) $('reg-start-btn').onclick = startRegistration;
    if ($('reg-refresh-btn')) $('reg-refresh-btn').onclick = loadAll;
    if ($('reg-mode')) $('reg-mode').onchange = renderMailSelect;
    if ($('reg-target')) $('reg-target').onchange = syncTargetHint;
    if ($('reg-web-count')) $('reg-web-count').onchange = syncTargetHint;

    const mailTbl = $('reg-mail-table');
    if (mailTbl) {
      mailTbl.addEventListener('click', async (e) => {
        const btn = e.target.closest('button[data-mail-act]');
        if (!btn) return;
        const act = btn.dataset.mailAct;
        const id = Number(btn.dataset.id);
        const item = _mailList.find((m) => Number(m.id) === id);
        if (act === 'edit' && item) {
          fillMailForm(item);
        } else if (act === 'test') {
          await testMailConnection(id);
        } else if (act === 'del') {
          try {
            await regDelete(`/api/reg/mail_accounts/${id}`);
            notify('已删除邮箱配置', 'ok');
            await loadAll();
          } catch (err) {
            notify(`删除失败: ${err.message || err}`, 'error');
          }
        }
      });
    }

    const handleTaskAction = async (btn) => {
      if (!btn) return;
      const act = btn.dataset.regAct;
      const id = Number(btn.dataset.id || 0);
      const serial = btn.dataset.serial || '';
      if (act === 'mirror' && typeof openMirror === 'function') {
        openMirror(serial);
        return;
      }
      if (act === 'focus') {
        try {
          await API.post(`/api/reg/tasks/${id}/focus`, {});
          notify('已将目标 Chrome 窗口前置，请在浏览器中完成人工验证', 'ok');
          await loadAll();
        } catch (err) {
          notify(`前置浏览器失败: ${err.message || err}`, 'error');
        }
        return;
      }
      if (act === 'toggle-pwd') {
        _revealedPwd[id] = !_revealedPwd[id];
        renderTasksTable();
        return;
      }
      if (act === 'copy-pwd') {
        const t = _tasks.find((x) => Number(x.id) === id);
        if (t && t.password && navigator.clipboard) {
          await navigator.clipboard.writeText(t.password);
          notify('已复制自动生成的登录密码', 'ok');
        }
        return;
      }
      try {
        if (act === 'resume') {
          const r = await API.post(`/api/reg/tasks/${id}/resume`, {});
          if (r && r.ok) {
            notify(`已校验通过，恢复自动化 (${r.stage || ''})`, 'ok');
          } else {
            notify((r && r.task && r.task.detail) || '验证未完成或已过期，请检查页面后处理', 'warn');
          }
        } else if (act === 'stop') {
          await API.post(`/api/reg/tasks/${id}/stop`, {});
          notify('已停止注册任务', 'ok');
        } else if (act === 'del') {
          await regDelete(`/api/reg/tasks/${id}`);
          notify('已删除任务记录', 'ok');
        }
        await loadAll();
      } catch (err) {
        notify(`操作失败: ${err.message || err}`, 'error');
      }
    };

    const taskTbl = $('reg-tasks-table');
    if (taskTbl) {
      taskTbl.addEventListener('click', (e) => {
        const btn = e.target.closest('button[data-reg-act]');
        if (btn) handleTaskAction(btn);
      });
    }
    const banner = $('reg-captcha-banner');
    if (banner) {
      banner.addEventListener('click', (e) => {
        const btn = e.target.closest('button[data-reg-act]');
        if (btn) handleTaskAction(btn);
      });
    }
  }

  function ensureTicker() {
    if (_timer) return;
    _timer = setInterval(() => {
      syncTargetHint();
      const pane = $('tab-reg');
      if (pane && pane.classList.contains('active')) {
        loadAll();
      }
    }, 3500);
  }

  window.RegUI = {
    async load() {
      bindOnce();
      ensureTicker();
      await loadAll();
    },
    loadAll,
  };
})();
