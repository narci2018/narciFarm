/* 自动化养号前端控制模块（WarmupUI）
 * 严格遵循 Stitch Design System：无 Emoji、tabular-nums 遥测对齐、深浅双主题兼容。
 */
(function () {
  'use strict';

  const LLM_PRESETS = {
    openai: { base_url: 'https://api.openai.com/v1', model: 'gpt-4o-mini' },
    deepseek: { base_url: 'https://api.deepseek.com/v1', model: 'deepseek-chat' },
    qwen: { base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1', model: 'qwen-plus' },
    custom: { base_url: '', model: '' },
  };

  const STATUS_META = {
    running: { label: '运行中', cls: 'accent' },
    sleeping: { label: '分段休眠', cls: '' },
    done_today: { label: '今日已完成', cls: 'ok' },
    paused_risk: { label: '风控熔断 · 需接管', cls: 'bad' },
    paused_manual: { label: '已暂停', cls: 'warn' },
    idle: { label: '待调度', cls: '' },
  };

  let _snap = { kpi: {}, plans: [], devices: [] };
  let _presets = [];
  let _editingStages = [];
  let _timer = null;
  let _bound = false;

  const $ = (id) => document.getElementById(id);

  function authHeaders(extra) {
    const h = Object.assign({}, extra || {});
    if (typeof AuthToken !== 'undefined' && AuthToken.get()) {
      h.Authorization = 'Bearer ' + AuthToken.get();
    }
    return h;
  }

  async function wuDelete(url) {
    const r = await fetch(url, { method: 'DELETE', headers: authHeaders() });
    if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
    return r.json();
  }

  function switchSubTab(subtarget) {
    const bar = $('wu-subtabs');
    const pane = $('tab-warmup');
    if (!bar || !pane) return;
    bar.querySelectorAll('.sub-tab-btn').forEach((b) => {
      b.classList.toggle('active', b.dataset.subtarget === subtarget);
    });
    pane.querySelectorAll('.pane-card[data-subtab]').forEach((card) => {
      card.classList.toggle('hidden', card.dataset.subtab !== subtarget);
    });
    if (subtarget === 'logs') loadLogsAndStats();
    if (subtarget === 'editor') syncEditorTargetHint();
  }

  function syncEditorTargetHint() {
    const mode = ($('wu-ed-target-mode') || {}).value || 'selected';
    const gWrap = $('wu-ed-group-wrap');
    if (gWrap) gWrap.classList.toggle('hidden', mode !== 'group');
    const hint = $('wu-ed-selected-hint');
    if (hint) {
      if (mode === 'selected') {
        const cnt = typeof window.appSelectedDevices === 'function' ? window.appSelectedDevices().length : 0;
        hint.textContent = `当前左侧设备栏已勾选 ${cnt} 台设备`;
      } else if (mode === 'all') {
        hint.textContent = '将自动对全部在线 Android / 伴侣 APK / iOS 设备错峰执行';
      } else {
        hint.textContent = '';
      }
    }
    const plat = ($('wu-ed-platform') || {}).value || 'douyin';
    const cBlock = $('wu-custom-block');
    if (cBlock) cBlock.classList.toggle('hidden', plat !== 'custom');
  }

  function captureUrlFromPath(rawPath) {
    const s = String(rawPath || '').replace(/\\/g, '/');
    const idx = s.lastIndexOf('/captures/');
    if (idx >= 0) return s.slice(idx);
    const rIdx = s.lastIndexOf('risk/');
    if (rIdx >= 0) return '/captures/' + s.slice(rIdx);
    const name = s.split('/').pop();
    return name ? '/captures/risk/' + encodeURIComponent(name) : '';
  }

  function renderKPI() {
    const k = _snap.kpi || {};
    if ($('wu-kpi-running')) $('wu-kpi-running').textContent = String(k.running_devices || 0);
    if ($('wu-kpi-watch')) $('wu-kpi-watch').textContent = Number(k.watch_minutes || 0).toFixed(1);
    if ($('wu-kpi-engage')) $('wu-kpi-engage').textContent = String(k.interactions || 0);
    if ($('wu-kpi-risk')) $('wu-kpi-risk').textContent = String(k.risk_pending || 0);
  }

  function renderPlanFilterOptions() {
    const plans = _snap.plans || [];
    ['wu-filter-plan', 'wu-log-plan'].forEach((id) => {
      const sel = $(id);
      if (!sel) return;
      const cur = sel.value;
      sel.innerHTML = '<option value="">全部方案</option>' +
        plans.map((p) => `<option value="${p.id}">${esc(p.name)} (${esc(p.platform)})</option>`).join('');
      if (cur && plans.some((p) => String(p.id) === cur)) sel.value = cur;
    });
  }

  function renderPlans() {
    const list = $('wu-plan-list');
    const plans = _snap.plans || [];
    if ($('wu-plan-count')) $('wu-plan-count').textContent = `${plans.length} 个方案`;
    if (!list) return;
    if (!plans.length) {
      list.innerHTML = '<div class="hint">暂无养号方案，点击右上角「新建养号方案」快速配置。</div>';
      return;
    }
    const editingId = Number(($('wu-ed-id') || {}).value || 0);
    list.innerHTML = plans.map((p) => {
      let statusBadges = '';
      if (p.running_count > 0) {
        statusBadges = `<span class="wu-pill accent">${p.running_count} 运行中</span>` +
          (p.enabled ? '<span class="wu-pill ok">自动调度</span>' : '<span class="wu-pill">手动运行</span>');
      } else {
        statusBadges = p.enabled
          ? (p.in_window ? '<span class="wu-pill ok">自动调度 · 时段内</span>' : '<span class="wu-pill">自动调度 · 休眠中</span>')
          : '<span class="wu-pill warn">未启用定时</span>';
      }
      return `
        <div class="wu-plan-card ${editingId === p.id ? 'active' : ''}" data-plan-id="${p.id}">
          <div class="wu-plan-top">
            <div class="wu-plan-name" title="${esc(p.name)}">${esc(p.name)}</div>
            <span class="wu-pill">${esc(p.platform.toUpperCase())}</span>
          </div>
          <div class="wu-plan-meta">
            ${statusBadges}
            <span class="mono">设备 ${p.device_count} · 错峰 ${p.stagger_min_sec}~${p.stagger_max_sec}s</span>
          </div>
          <div class="wu-plan-actions">
            <button type="button" class="btn small primary" data-act="start" data-id="${p.id}">立即启动</button>
            <button type="button" class="btn small" data-act="pause" data-id="${p.id}">暂停</button>
            <button type="button" class="btn small" data-act="edit" data-id="${p.id}">配置</button>
            <button type="button" class="btn small" data-act="export" data-id="${p.id}">导出</button>
            <button type="button" class="btn small danger" data-act="del" data-id="${p.id}">删除</button>
          </div>
        </div>
      `;
    }).join('');
  }

  function qCell(label, cur, max) {
    const pct = max > 0 ? Math.min(100, Math.round((cur / max) * 100)) : 0;
    return `<div>
      <div>${esc(label)} <span class="mono">${cur}/${max}</span></div>
      <div class="wu-qbar"><span style="width:${pct}%"></span></div>
    </div>`;
  }

  function renderDevices() {
    const tbody = document.querySelector('#wu-dev-table tbody');
    if (!tbody) return;
    const filterPid = ($('wu-filter-plan') || {}).value || '';
    const rows = (_snap.devices || []).filter((d) => !filterPid || String(d.plan_id) === filterPid);
    if ($('wu-dev-count')) $('wu-dev-count').textContent = `${rows.length} 台`;
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="5" class="hint">暂无正在执行或已入队的养号设备，请先启动一个养号方案。</td></tr>';
      return;
    }
    tbody.innerHTML = rows.map((d) => {
      const meta = STATUS_META[d.status] || { label: d.status, cls: '' };
      const cnt = d.counter || {};
      const q = d.quota || {};
      const watchMin = (Number(cnt.watch_sec || 0) / 60).toFixed(1);
      const qWatchMin = Math.round(Number(q.watch_sec || 1200) / 60);
      const osTag = d.os_kind === 'ios' ? 'iOS' : (d.os_kind === 'apk' ? 'APK' : 'ADB');
      const onlineDot = d.online ? '<span class="stat-dot on"></span>' : '<span class="stat-dot"></span>';
      const riskShot = d.last_risk_screenshot ? captureUrlFromPath(d.last_risk_screenshot) : '';
      const riskNote = d.status === 'paused_risk' && d.last_error
        ? `<div class="hint" style="color:var(--bad);margin-top:3px">${esc(d.last_error)} ${riskShot ? `<a class="wu-shot-link" href="${riskShot}" target="_blank">查看取证截图</a>` : ''}</div>`
        : '';

      const actionBtns = d.status === 'paused_risk'
        ? `<button type="button" class="btn small" data-dev-act="mirror" data-serial="${esc(d.serial)}">投屏接管</button>
           <button type="button" class="btn small primary" data-dev-act="resume" data-pid="${d.plan_id}" data-serial="${esc(d.serial)}">解除并恢复</button>`
        : (d.running
          ? `<button type="button" class="btn small" data-dev-act="mirror" data-serial="${esc(d.serial)}">实时投屏</button>
             <button type="button" class="btn small warn" data-dev-act="pause" data-pid="${d.plan_id}" data-serial="${esc(d.serial)}">暂停</button>`
          : `<button type="button" class="btn small" data-dev-act="resume" data-pid="${d.plan_id}" data-serial="${esc(d.serial)}">启动</button>
             <button type="button" class="btn small" data-dev-act="reset" data-pid="${d.plan_id}" data-serial="${esc(d.serial)}">设天数</button>`);

      return `<tr class="${d.status === 'paused_risk' ? 'wu-risk-row' : ''}">
        <td>
          <div style="display:flex;align-items:center;gap:6px">
            ${onlineDot}
            <span class="mono" style="font-weight:600">${esc(d.serial)}</span>
            <span class="wu-pill">${osTag}</span>
          </div>
          <div class="hint" style="margin-top:3px">${d.online ? '在线' : '离线'} · 风控累计 ${d.risk_count || 0}</div>
        </td>
        <td>
          <div>${esc(d.plan_name)}</div>
          <div class="hint mono">Day ${d.day_index} · ${esc(d.stage_name || d.stage)}</div>
        </td>
        <td>
          <span class="wu-pill ${meta.cls}">${esc(meta.label)}</span>
          <div class="hint" style="margin-top:4px">${esc(d.current_action || '-')}</div>
          ${riskNote}
        </td>
        <td>
          <div class="wu-quota-grid">
            ${qCell('观看m', watchMin, qWatchMin)}
            ${qCell('条数', cnt.feed_views || 0, q.feed_views || 0)}
            ${qCell('点赞', cnt.like_count || 0, q.likes || 0)}
            ${qCell('藏/关/评', `${cnt.favorite_count || 0}/${cnt.follow_count || 0}/${cnt.comment_count || 0}`, `${q.favorites || 0}/${q.follows || 0}/${q.comments || 0}`)}
          </div>
        </td>
        <td>
          <div style="display:flex;flex-wrap:wrap;gap:6px">${actionBtns}</div>
        </td>
      </tr>`;
    }).join('');
  }

  function renderStagesEditor(stages) {
    _editingStages = (stages || []).map((s) => Object.assign({}, s));
    const tbody = document.querySelector('#wu-stages-table tbody');
    if (!tbody) return;
    tbody.innerHTML = _editingStages.map((s, idx) => `
      <tr data-stage-idx="${idx}">
        <td><input data-sf="name" value="${esc(s.name || s.key)}" style="width:74px"></td>
        <td class="mono"><input type="number" data-sf="day_start" value="${s.day_start || 1}" style="width:46px"> - <input type="number" data-sf="day_end" value="${s.day_end || 999}" style="width:52px"></td>
        <td><input type="number" data-sf="daily_watch_min" value="${s.daily_watch_min ?? 20}"></td>
        <td><input type="number" data-sf="session_min" value="${s.session_min ?? 10}"></td>
        <td><input type="number" data-sf="max_views" value="${s.max_views ?? 35}"></td>
        <td><input type="number" data-sf="max_searches" value="${s.max_searches ?? 2}"></td>
        <td><input type="number" step="0.05" max="1" min="0" data-sf="like_rate" value="${s.like_rate ?? 0.12}"> / <input type="number" data-sf="max_likes" value="${s.max_likes ?? 5}"></td>
        <td><input type="number" step="0.05" max="1" min="0" data-sf="favorite_rate" value="${s.favorite_rate ?? 0.04}"> / <input type="number" data-sf="max_favorites" value="${s.max_favorites ?? 2}"></td>
        <td><input type="number" step="0.05" max="1" min="0" data-sf="follow_rate" value="${s.follow_rate ?? 0}"> / <input type="number" data-sf="max_follows" value="${s.max_follows ?? 0}"></td>
        <td><input type="number" step="0.05" max="1" min="0" data-sf="profile_visit_rate" value="${s.profile_visit_rate ?? 0.08}"> / <input type="number" data-sf="max_profile_visits" value="${s.max_profile_visits ?? 3}"></td>
        <td><input type="number" step="0.05" max="1" min="0" data-sf="comment_read_rate" value="${s.comment_read_rate ?? 0.15}"> / <input type="number" data-sf="max_comment_reads" value="${s.max_comment_reads ?? 5}"></td>
        <td>
          <label class="chk"><input type="checkbox" data-sf="comment_enabled" ${s.comment_enabled ? 'checked' : ''}></label>
          <input type="number" step="0.05" max="1" min="0" data-sf="comment_rate" value="${s.comment_rate ?? 0}"> /
          <input type="number" data-sf="max_comments" value="${s.max_comments ?? 0}">
        </td>
      </tr>
    `).join('');
  }

  function readStagesFromTable() {
    const out = [];
    document.querySelectorAll('#wu-stages-table tbody tr').forEach((tr, idx) => {
      const base = Object.assign({}, _editingStages[idx] || { key: `stage_${idx + 1}` });
      tr.querySelectorAll('[data-sf]').forEach((inp) => {
        const k = inp.dataset.sf;
        if (inp.type === 'checkbox') {
          base[k] = !!inp.checked;
        } else if (inp.type === 'number') {
          base[k] = k.endsWith('_rate') ? parseFloat(inp.value || '0') : parseInt(inp.value || '0', 10);
        } else {
          base[k] = inp.value;
        }
      });
      out.push(base);
    });
    return out;
  }

  async function loadGroupsAndScenarios() {
    try {
      const [groups, scenarios] = await Promise.all([
        API.get('/api/groups').catch(() => []),
        API.get('/api/scenarios').catch(() => []),
      ]);
      const gSel = $('wu-ed-group');
      if (gSel) {
        gSel.innerHTML = (groups || []).map((g) => `<option value="${g.id}">${esc(g.name)} (${(g.members || []).length}台)</option>`).join('') || '<option value="0">暂无分组</option>';
      }
      const sSel = $('wu-ed-custom-scenario');
      if (sSel) {
        sSel.innerHTML = '<option value="0">-- 使用内建浏览与互动状态机 --</option>' +
          (scenarios || []).map((s) => `<option value="${s.id}">${esc(s.name)}</option>`).join('');
      }
    } catch (e) { /* ignore */ }
  }

  async function populateDefaultsForPlatform(platform, keepName) {
    try {
      const defs = await API.get(`/api/warmup/defaults?platform=${encodeURIComponent(platform || 'douyin')}`);
      if (!keepName && $('wu-ed-name') && !$('wu-ed-name').value.trim()) {
        const label = platform === 'tiktok' ? 'TikTok 自动养号' : (platform === 'custom' ? '自定义应用养号' : '抖音自动养号');
        $('wu-ed-name').value = label;
      }
      if ($('wu-ed-windows')) {
        $('wu-ed-windows').value = (defs.active_windows || []).map((w) => `${w.start}-${w.end}`).join('\n');
      }
      if ($('wu-ed-keywords')) $('wu-ed-keywords').value = (defs.keywords || []).join('\n');
      if ($('wu-ed-comments')) $('wu-ed-comments').value = (defs.comments || []).join('\n');
      renderStagesEditor(defs.stages || []);
      const llm = defs.llm_config || {};
      if ($('wu-llm-enabled')) $('wu-llm-enabled').checked = !!llm.enabled;
      if ($('wu-llm-provider')) $('wu-llm-provider').value = llm.provider || 'openai';
      if ($('wu-llm-url')) $('wu-llm-url').value = llm.base_url || '';
      if ($('wu-llm-key')) $('wu-llm-key').value = llm.api_key || '';
      if ($('wu-llm-model')) $('wu-llm-model').value = llm.model || '';
      if ($('wu-llm-prompt')) $('wu-llm-prompt').value = llm.system_prompt || '';
      syncEditorTargetHint();
    } catch (err) {
      toast(`加载默认配置失败: ${err.message || err}`, 'error');
    }
  }

  async function openNewPlan() {
    await loadGroupsAndScenarios();
    if ($('wu-ed-id')) $('wu-ed-id').value = '';
    if ($('wu-editor-title')) $('wu-editor-title').textContent = '新建养号方案';
    if ($('wu-ed-name')) $('wu-ed-name').value = '';
    if ($('wu-ed-platform')) $('wu-ed-platform').value = 'douyin';
    if ($('wu-ed-target-mode')) $('wu-ed-target-mode').value = 'selected';
    if ($('wu-ed-stagger-min')) $('wu-ed-stagger-min').value = '15';
    if ($('wu-ed-stagger-max')) $('wu-ed-stagger-max').value = '120';
    if ($('wu-ed-bat-min')) $('wu-ed-bat-min').value = '15';
    if ($('wu-ed-temp-max')) $('wu-ed-temp-max').value = '43.0';
    if ($('wu-ed-enabled')) $('wu-ed-enabled').checked = true;
    if ($('wu-ed-android-pkg')) $('wu-ed-android-pkg').value = '';
    if ($('wu-ed-ios-bundle')) $('wu-ed-ios-bundle').value = '';
    if ($('wu-ed-custom-scenario')) $('wu-ed-custom-scenario').value = '0';
    await populateDefaultsForPlatform('douyin', false);
    switchSubTab('editor');
  }

  async function editPlan(planId) {
    const p = (_snap.plans || []).find((x) => Number(x.id) === Number(planId));
    if (!p) return toast('未找到该养号方案', 'error');
    await loadGroupsAndScenarios();
    if ($('wu-ed-id')) $('wu-ed-id').value = String(p.id);
    if ($('wu-editor-title')) $('wu-editor-title').textContent = `编辑养号方案: ${p.name}`;
    if ($('wu-ed-name')) $('wu-ed-name').value = p.name || '';
    if ($('wu-ed-platform')) $('wu-ed-platform').value = p.platform || 'douyin';
    const tgt = p.target || {};
    const mode = tgt.mode || (tgt.group_id ? 'group' : ((tgt.serials || []).length ? 'selected' : 'all'));
    if ($('wu-ed-target-mode')) $('wu-ed-target-mode').value = mode;
    if ($('wu-ed-group') && tgt.group_id) $('wu-ed-group').value = String(tgt.group_id);
    if ($('wu-ed-stagger-min')) $('wu-ed-stagger-min').value = String(p.stagger_min_sec ?? 15);
    if ($('wu-ed-stagger-max')) $('wu-ed-stagger-max').value = String(p.stagger_max_sec ?? 120);
    if ($('wu-ed-bat-min')) $('wu-ed-bat-min').value = String(p.battery_min ?? 15);
    if ($('wu-ed-temp-max')) $('wu-ed-temp-max').value = String(p.temp_max ?? 43.0);
    if ($('wu-ed-enabled')) $('wu-ed-enabled').checked = !!p.enabled;
    if ($('wu-ed-windows')) $('wu-ed-windows').value = (p.active_windows || []).map((w) => `${w.start}-${w.end}`).join('\n');
    if ($('wu-ed-keywords')) $('wu-ed-keywords').value = (p.keywords || []).join('\n');
    if ($('wu-ed-comments')) $('wu-ed-comments').value = (p.comments || []).join('\n');
    renderStagesEditor(p.stages || []);
    const llm = p.llm_config || {};
    if ($('wu-llm-enabled')) $('wu-llm-enabled').checked = !!llm.enabled;
    if ($('wu-llm-provider')) $('wu-llm-provider').value = llm.provider || 'openai';
    if ($('wu-llm-url')) $('wu-llm-url').value = llm.base_url || '';
    if ($('wu-llm-key')) $('wu-llm-key').value = llm.api_key || '';
    if ($('wu-llm-model')) $('wu-llm-model').value = llm.model || '';
    if ($('wu-llm-prompt')) $('wu-llm-prompt').value = llm.system_prompt || '';
    const ov = p.profile_override || {};
    if ($('wu-ed-android-pkg')) $('wu-ed-android-pkg').value = ov.android_package || '';
    if ($('wu-ed-ios-bundle')) $('wu-ed-ios-bundle').value = ov.ios_bundle_id || '';
    if ($('wu-ed-custom-scenario')) $('wu-ed-custom-scenario').value = String(ov.custom_scenario_id || 0);
    syncEditorTargetHint();
    switchSubTab('editor');
  }

  function collectEditorPayload() {
    const mode = ($('wu-ed-target-mode') || {}).value || 'selected';
    const serials = typeof window.appSelectedDevices === 'function' ? window.appSelectedDevices() : [];
    const groupId = Number(($('wu-ed-group') || {}).value || 0);
    const target = { mode, serials: mode === 'selected' ? serials : [], group_id: mode === 'group' ? groupId : 0 };

    const windows = (($('wu-ed-windows') || {}).value || '').split(/\r?\n/).map((line) => {
      const m = line.trim().match(/^(\d{1,2}:\d{2})\s*[-~到至]\s*(\d{1,2}:\d{2})$/);
      return m ? { start: m[1], end: m[2] } : null;
    }).filter(Boolean);

    const keywords = (($('wu-ed-keywords') || {}).value || '').split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    const comments = (($('wu-ed-comments') || {}).value || '').split(/\r?\n/).map((s) => s.trim()).filter(Boolean);

    const llm_config = {
      enabled: !!($('wu-llm-enabled') && $('wu-llm-enabled').checked),
      provider: ($('wu-llm-provider') || {}).value || 'openai',
      base_url: (($('wu-llm-url') || {}).value || '').trim(),
      api_key: (($('wu-llm-key') || {}).value || '').trim(),
      model: (($('wu-llm-model') || {}).value || '').trim(),
      system_prompt: (($('wu-llm-prompt') || {}).value || '').trim(),
      temperature: 0.85,
      timeout_sec: 12,
    };

    const platform = ($('wu-ed-platform') || {}).value || 'douyin';
    const profile_override = {};
    if (platform === 'custom') {
      const pkg = (($('wu-ed-android-pkg') || {}).value || '').trim();
      const bdl = (($('wu-ed-ios-bundle') || {}).value || '').trim();
      const scId = Number(($('wu-ed-custom-scenario') || {}).value || 0);
      if (pkg) profile_override.android_package = pkg;
      if (bdl) profile_override.ios_bundle_id = bdl;
      if (scId > 0) profile_override.custom_scenario_id = scId;
    }

    return {
      name: (($('wu-ed-name') || {}).value || '').trim(),
      platform,
      enabled: !!($('wu-ed-enabled') && $('wu-ed-enabled').checked),
      target,
      active_windows: windows,
      stagger_min_sec: Number(($('wu-ed-stagger-min') || {}).value || 15),
      stagger_max_sec: Number(($('wu-ed-stagger-max') || {}).value || 120),
      battery_min: Number(($('wu-ed-bat-min') || {}).value || 15),
      temp_max: Number(($('wu-ed-temp-max') || {}).value || 43.0),
      keywords,
      comments,
      stages: readStagesFromTable(),
      llm_config,
      profile_override,
    };
  }

  async function savePlan() {
    const id = Number(($('wu-ed-id') || {}).value || 0);
    const payload = collectEditorPayload();
    if (!payload.name) return toast('请填写养号方案名称', 'error');
    if (payload.target.mode === 'selected' && !payload.target.serials.length) {
      return toast('请在左侧勾选至少 1 台目标设备，或改为「全部在线设备」', 'warn');
    }
    try {
      if (id > 0) {
        await API.put(`/api/warmup/plans/${id}`, payload);
        toast('养号方案已更新', 'ok');
      } else {
        await API.post('/api/warmup/plans', payload);
        toast('养号方案已创建', 'ok');
      }
      await refreshStatus();
      switchSubTab('monitor');
    } catch (err) {
      toast(`保存失败: ${err.message || err}`, 'error');
    }
  }

  async function startPlan(id, immediate) {
    try {
      const r = await API.post(`/api/warmup/plans/${id}/start`, { immediate: !!immediate });
      const n = (r.started || []).length;
      const sk = (r.skipped || []).length;
      toast(`已启动 ${n} 台设备${sk ? `（跳过 ${sk} 台：离线/风控/已完成）` : ''}`, n ? 'ok' : 'warn');
      await refreshStatus();
    } catch (err) {
      toast(`启动失败: ${err.message || err}`, 'error');
    }
  }

  async function pausePlan(id) {
    try {
      await API.post(`/api/warmup/plans/${id}/pause`, {});
      toast('已暂停该方案', 'ok');
      await refreshStatus();
    } catch (err) {
      toast(`暂停失败: ${err.message || err}`, 'error');
    }
  }

  async function deletePlan(id) {
    if (typeof showConfirm === 'function') {
      const ok = await showConfirm({ title: '删除养号方案', message: '确认删除该方案及其历史养号统计数据？', okText: '确认删除', danger: true });
      if (!ok) return;
    }
    try {
      await wuDelete(`/api/warmup/plans/${id}`);
      toast('已删除养号方案', 'ok');
      await refreshStatus();
    } catch (err) {
      toast(`删除失败: ${err.message || err}`, 'error');
    }
  }

  async function exportPlan(id) {
    try {
      const data = await API.get(`/api/warmup/plans/${id}/export`);
      const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = `warmup_${data.platform || 'plan'}_${id}.json`;
      a.click();
      URL.revokeObjectURL(a.href);
    } catch (err) {
      toast(`导出失败: ${err.message || err}`, 'error');
    }
  }

  async function importPlanFile(file) {
    if (!file) return;
    try {
      const text = await file.text();
      const parsed = JSON.parse(text);
      await API.post('/api/warmup/plans/import', parsed);
      toast('已导入养号方案', 'ok');
      await refreshStatus();
    } catch (err) {
      toast(`导入失败: ${err.message || err}`, 'error');
    }
  }

  async function stopAll() {
    try {
      const r = await API.post('/api/warmup/stop_all', {});
      toast(`已急停全部养号任务（停止 ${r.stopped || 0} 项）`, 'warn');
      await refreshStatus();
    } catch (err) {
      toast(`急停失败: ${err.message || err}`, 'error');
    }
  }

  async function testLLM() {
    const out = $('wu-llm-test-result');
    if (out) out.textContent = '正在请求模型接口...';
    try {
      const payload = collectEditorPayload();
      const kw = (payload.keywords && payload.keywords[0]) || '生活分享';
      const r = await API.post('/api/warmup/llm/test', { llm_config: payload.llm_config, keyword: kw });
      if (r.ok) {
        if (out) out.innerHTML = `<span style="color:var(--ok)">测试成功 (${r.latency_ms}ms)</span> 示例生成: <span class="mono">${esc(r.sample)}</span>`;
      } else {
        if (out) out.innerHTML = `<span style="color:var(--bad)">测试失败 (${r.latency_ms}ms): ${esc(r.error)}</span>`;
      }
    } catch (err) {
      if (out) out.innerHTML = `<span style="color:var(--bad)">请求错误: ${esc(err.message || err)}</span>`;
    }
  }

  function renderStatsChart(stats) {
    const box = $('wu-stats-chart');
    if (!box) return;
    if (!stats || !stats.length) {
      box.innerHTML = '<div class="hint">暂无最近 7 日养号统计数据</div>';
      return;
    }
    const maxSec = Math.max(60, ...stats.map((s) => Number(s.watch_sec || 0)));
    const w = 520;
    const h = 104;
    const bw = Math.max(18, Math.floor((w - 24) / stats.length) - 10);
    const bars = stats.map((s, i) => {
      const val = Number(s.watch_sec || 0);
      const bh = Math.max(4, Math.round((val / maxSec) * 62));
      const x = 14 + i * (bw + 10);
      const y = 76 - bh;
      const mins = (val / 60).toFixed(1);
      return `
        <rect x="${x}" y="${y}" width="${bw}" height="${bh}" rx="3" fill="var(--accent)"></rect>
        <text x="${x + bw / 2}" y="${y - 4}" text-anchor="middle" fill="var(--ink-muted)" font-size="10" font-family="var(--font-mono)">${mins}m</text>
        <text x="${x + bw / 2}" y="94" text-anchor="middle" fill="var(--ink-muted)" font-size="10" font-family="var(--font-mono)">${esc(String(s.day).slice(5))}</text>
      `;
    }).join('');
    box.innerHTML = `<svg viewBox="0 0 ${w} ${h}" width="100%" height="${h}" aria-label="7日养号观看时长趋势">${bars}</svg>`;
  }

  async function loadLogsAndStats() {
    const pid = ($('wu-log-plan') || {}).value || '';
    const serial = (($('wu-log-serial') || {}).value || '').trim();
    const qs = [];
    if (pid) qs.push(`plan_id=${encodeURIComponent(pid)}`);
    if (serial) qs.push(`serial=${encodeURIComponent(serial)}`);
    const query = qs.length ? '?' + qs.join('&') : '';
    try {
      const [stats, logs] = await Promise.all([
        API.get(`/api/warmup/stats${pid ? `?plan_id=${encodeURIComponent(pid)}` : ''}`),
        API.get(`/api/warmup/logs${query}`),
      ]);
      renderStatsChart(stats || []);
      const stBody = document.querySelector('#wu-stats-table tbody');
      if (stBody) {
        stBody.innerHTML = (stats || []).map((s) => `
          <tr>
            <td>${esc(s.day)}</td><td>${s.devices || 0}</td>
            <td>${(Number(s.watch_sec || 0) / 60).toFixed(1)}</td>
            <td>${s.feed_views || 0}</td><td>${s.like_count || 0}</td>
            <td>${s.favorite_count || 0}</td><td>${s.follow_count || 0}</td>
            <td>${s.comment_count || 0}</td><td>${s.risk_hits || 0}</td>
          </tr>
        `).join('') || '<tr><td colspan="9" class="hint">暂无数据</td></tr>';
      }
      const lgBody = document.querySelector('#wu-log-table tbody');
      if (lgBody) {
        lgBody.innerHTML = (logs || []).map((l) => {
          const pillCls = l.status === 'warn' ? 'warn' : (l.status === 'error' ? 'bad' : 'ok');
          return `<tr>
            <td class="mono">${fmtTime(l.ts)}</td>
            <td class="mono">${esc(l.serial)}</td>
            <td class="mono">Day ${l.day_index || 1}</td>
            <td><span class="wu-pill ${pillCls}">${esc(l.action)}</span></td>
            <td>${esc(l.detail || '')}</td>
          </tr>`;
        }).join('') || '<tr><td colspan="5" class="hint">暂无养号日志</td></tr>';
      }
    } catch (err) {
      toast(`查询统计失败: ${err.message || err}`, 'error');
    }
  }

  async function refreshStatus() {
    try {
      _snap = await API.get('/api/warmup/status');
      renderKPI();
      renderPlanFilterOptions();
      renderPlans();
      renderDevices();
    } catch (e) { /* 静默后台轮询失败 */ }
  }

  async function loadPresets() {
    const sel = $('wu-preset-select');
    if (!sel) return;
    try {
      _presets = await API.get('/api/warmup/presets');
      sel.innerHTML = (_presets || []).map((p) => (
        `<option value="${esc(p.id)}" title="${esc(p.description || '')}">${esc(p.name)}</option>`
      )).join('') || '<option value="">暂无预设模板</option>';
    } catch (e) { /* ignore */ }
  }

  async function applySelectedPreset() {
    const sel = $('wu-preset-select');
    const presetId = sel ? sel.value : '';
    if (!presetId) return toast('请先选择一个常用模板', 'warn');
    try {
      const r = await API.post(`/api/warmup/presets/${encodeURIComponent(presetId)}/apply`, {});
      const pid = r && r.plan && r.plan.id;
      toast(`已生成养号方案「${(r.plan && r.plan.name) || presetId}」，可按需修改设备范围后启动`, 'ok');
      await refreshStatus();
      if (pid) await editPlan(pid);
    } catch (err) {
      toast(`套用模板失败: ${err.message || err}`, 'error');
    }
  }

  function bindOnce() {
    if (_bound) return;
    _bound = true;

    if ($('wu-btn-apply-preset')) $('wu-btn-apply-preset').onclick = applySelectedPreset;
    if ($('wu-btn-new')) $('wu-btn-new').onclick = openNewPlan;
    if ($('wu-btn-refresh')) $('wu-btn-refresh').onclick = refreshStatus;
    if ($('wu-btn-stop-all')) $('wu-btn-stop-all').onclick = stopAll;
    if ($('wu-ed-save')) $('wu-ed-save').onclick = savePlan;
    if ($('wu-ed-load-defaults')) {
      $('wu-ed-load-defaults').onclick = () => populateDefaultsForPlatform(($('wu-ed-platform') || {}).value || 'douyin', true);
    }
    if ($('wu-ed-platform')) {
      $('wu-ed-platform').onchange = () => {
        if (!Number(($('wu-ed-id') || {}).value || 0)) {
          populateDefaultsForPlatform($('wu-ed-platform').value, false);
        } else {
          syncEditorTargetHint();
        }
      };
    }
    if ($('wu-ed-target-mode')) $('wu-ed-target-mode').onchange = syncEditorTargetHint;
    if ($('wu-filter-plan')) $('wu-filter-plan').onchange = renderDevices;
    if ($('wu-log-refresh')) $('wu-log-refresh').onclick = loadLogsAndStats;
    if ($('wu-llm-test')) $('wu-llm-test').onclick = testLLM;
    if ($('wu-llm-provider')) {
      $('wu-llm-provider').onchange = () => {
        const preset = LLM_PRESETS[$('wu-llm-provider').value];
        if (preset && preset.base_url) {
          if ($('wu-llm-url')) $('wu-llm-url').value = preset.base_url;
          if ($('wu-llm-model') && preset.model) $('wu-llm-model').value = preset.model;
        }
      };
    }
    if ($('wu-import-file')) {
      $('wu-import-file').onchange = (e) => {
        const f = e.target.files && e.target.files[0];
        if (f) importPlanFile(f);
        e.target.value = '';
      };
    }

    const planList = $('wu-plan-list');
    if (planList) {
      planList.addEventListener('click', (e) => {
        const btn = e.target.closest('button[data-act]');
        if (!btn) return;
        const id = Number(btn.dataset.id);
        const act = btn.dataset.act;
        if (act === 'start') startPlan(id, true);
        if (act === 'pause') pausePlan(id);
        if (act === 'edit') editPlan(id);
        if (act === 'export') exportPlan(id);
        if (act === 'del') deletePlan(id);
      });
    }

    const devTable = $('wu-dev-table');
    if (devTable) {
      devTable.addEventListener('click', async (e) => {
        const btn = e.target.closest('button[data-dev-act]');
        if (!btn) return;
        const act = btn.dataset.devAct;
        const serial = btn.dataset.serial;
        const pid = Number(btn.dataset.pid || 0);
        if (act === 'mirror' && typeof openMirror === 'function') {
          openMirror(serial);
          return;
        }
        try {
          if (act === 'resume') {
            await API.post(`/api/warmup/devices/${encodeURIComponent(serial)}/resume`, { plan_id: pid, clear_risk: true });
            toast(`已恢复 ${serial}`, 'ok');
          } else if (act === 'pause') {
            await API.post(`/api/warmup/devices/${encodeURIComponent(serial)}/pause`, { plan_id: pid });
            toast(`已暂停 ${serial}`, 'ok');
          } else if (act === 'reset') {
            const raw = window.prompt(`设置 ${serial} 当前为第几天（例如 1=冷启动, 4=成长期, 8=稳态）：`, '4');
            if (raw === null) return;
            const day = Math.max(1, parseInt(raw, 10) || 1);
            await API.post(`/api/warmup/devices/${encodeURIComponent(serial)}/reset_stage`, { plan_id: pid, day_index: day });
            toast(`已将 ${serial} 调整为 Day ${day}`, 'ok');
          }
          await refreshStatus();
        } catch (err) {
          toast(`操作失败: ${err.message || err}`, 'error');
        }
      });
    }

    const subBar = $('wu-subtabs');
    if (subBar) {
      subBar.addEventListener('click', (e) => {
        const btn = e.target.closest('.sub-tab-btn');
        if (btn && btn.dataset.subtarget === 'logs') loadLogsAndStats();
        if (btn && btn.dataset.subtarget === 'editor') syncEditorTargetHint();
      });
    }
  }

  function ensureTicker() {
    if (_timer) return;
    _timer = setInterval(() => {
      const pane = $('tab-warmup');
      if (pane && pane.classList.contains('active')) {
        refreshStatus();
      }
    }, 4000);
  }

  window.WarmupUI = {
    async load() {
      const titleEl = $('ws-active-title');
      const subEl = $('ws-active-sub');
      if (titleEl) titleEl.textContent = '自动养号';
      if (subEl) subEl.textContent = '抖音 / TikTok / 自定义跨端分阶段养号、拟人互动、LLM 评论与风控熔断接管';
      bindOnce();
      ensureTicker();
      await Promise.all([refreshStatus(), loadPresets()]);
    },
    refreshStatus,
    openNewPlan,
  };
})();
