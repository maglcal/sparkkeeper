const $ = (s) => document.querySelector(s);

const state = {
  accounts: [],
  current: '',
  qrTimer: null,
  lastQrUrl: null,
  lastScreenUrl: null,
  loginToken: null,
  streakBusy: false,
  settings: null,        // 当前账号的设置（GET /api/settings 结果）
  targetRows: [],        // 设置里的目标好友编辑行 [{friend, text}]
  streakRows: [],        // 最近一次抓取的好友列表（供勾选）
};

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const msg = data.detail || data.detail === '' ? data.detail : (data.error || `HTTP ${res.status}`);
    const err = new Error(msg || `HTTP ${res.status}`);
    err.payload = data;
    throw err;
  }
  return data;
}

// ------------------------------------------------------------------ 状态
async function loadStatus() {
  try {
    const s = await api('/api/status');
    $('#status').innerHTML =
      `<b>${s.app}</b> · 时区 ${s.timezone} · 调度${s.dispatchEnabled ? '开启' : '关闭'}` +
      ` · 账号 ${s.accounts} · 目标 ${s.targets}`;
    state.accounts = s.accountList || [];
    renderAccountPicker();
  } catch (e) {
    $('#status').textContent = '状态加载失败：' + e.message;
  }
}

async function loadSchedulerStatus() {
  try {
    const s = await api('/api/scheduler');
    const hb = s.heartbeat || {};
    const lastRun = hb.lastRunAt ? new Date(hb.lastRunAt * 1000).toLocaleString() : '尚未执行';
    const age = s.heartbeatAgeSeconds == null ? '无心跳' : `${Math.round(s.heartbeatAgeSeconds)} 秒前`;
    $('#schedulerStatus').innerHTML =
      `<b>定时器：${s.alive ? '运行中' : '未运行或心跳过期'}</b>` +
      ` · 服务器时间 ${escapeHtml(s.serverNow)}（${escapeHtml(s.timezone)}）` +
      ` · 每天 ${escapeHtml(s.dailyTime)} · 总闸${s.dispatchEnabled ? '开启' : '关闭'}` +
      ` · 最近心跳 ${escapeHtml(age)} · 最近执行 ${escapeHtml(lastRun)}` +
      (hb.lastError ? `<div class="warnings">⚠ ${escapeHtml(hb.lastError)}</div>` : '');
  } catch (e) {
    $('#schedulerStatus').textContent = '定时器状态加载失败：' + e.message;
  }
}

function renderAccountPicker() {
  const sel = $('#account');
  const list = state.accounts.filter((a) => a.worker === 'douyin');
  if (!list.length) {
    sel.innerHTML = '<option value="">（配置里没有抖音账号）</option>';
    sel.disabled = true;
    $('#login').disabled = true;
    $('#streaks').disabled = true;
    return;
  }
  sel.disabled = false;
  sel.innerHTML = list
    .map((a) => `<option value="${a.id}">${a.label || a.id}（${a.id}）</option>`)
    .join('');
  // 切换账号时保留用户已选的那个；首次默认第一个
  if (!list.some((a) => a.id === state.current)) {
    state.current = list[0].id;
  }
  sel.value = state.current;
}

// 账号为空时也要能自救：允许直接在页面建一个抖音账号，不用进容器改配置
$('#newAccount').addEventListener('click', async () => {
  const label = (window.prompt('给这个抖音账号起个名字（可随时改）', '抖音主号') || '').trim();
  if (!label) return;
  const btn = $('#newAccount');
  btn.disabled = true;
  try {
    const r = await api('/api/accounts', { method: 'POST', body: JSON.stringify({ label }) });
    state.current = r.id;
    await loadStatus();
    await loadSettings();
    $('#hint').textContent = `已创建账号「${r.label}」，现在可以扫码登录了`;
  } catch (e) {
    $('#hint').textContent = '创建账号失败：' + e.message;
  } finally {
    btn.disabled = false;
  }
});

// 删除当前选中的账号（连同只被它引用的好友目标），用于清掉演示账号等遗留配置
$('#delAccount').addEventListener('click', async () => {
  const id = state.current;
  if (!id) return;
  const acc = state.accounts.find((a) => a.id === id);
  const label = (acc && (acc.label || acc.id)) || id;
  if (!window.confirm(`确定删除账号「${label}」？\n它的登录态与专属好友设置会一并移除，此操作不可恢复。`)) return;
  const btn = $('#delAccount');
  btn.disabled = true;
  try {
    const r = await api(`/api/accounts/${encodeURIComponent(id)}`, { method: 'DELETE' });
    state.current = '';
    state.streakRows = [];
    await loadStatus();
    await loadSettings();
    const extra = (r.removedTargets || []).length ? `，同时移除了 ${r.removedTargets.length} 个专属好友` : '';
    $('#hint').textContent = `已删除账号「${label}」${extra}`;
  } catch (e) {
    $('#hint').textContent = '删除账号失败：' + e.message;
  } finally {
    btn.disabled = false;
  }
});

$('#account').addEventListener('change', (e) => {
  state.current = e.target.value;
  state.streakRows = [];
  $('#hint').textContent = '';
  $('#streakTable tbody').innerHTML = '<tr><td colspan="4" class="empty">点「刷新火花状态」读取</td></tr>';
  loadSettings();
});

// ------------------------------------------------------------------ 扫码登录
$('#login').addEventListener('click', async () => {
  if (!state.current) return;
  const btn = $('#login');
  btn.disabled = true;
  $('#hint').textContent = '正在唤起浏览器…';
  try {
    const sess = await api(`/api/douyin/login/${encodeURIComponent(state.current)}`, { method: 'POST' });
    openQrModal(sess);
  } catch (e) {
    $('#hint').textContent = '发起登录失败：' + e.message;
  } finally {
    btn.disabled = false;
  }
});

function openQrModal(sess) {
  $('#qrModal').classList.remove('hidden');
  $('#qrImg').removeAttribute('src');
  state.lastQrUrl = null;
  state.lastScreenUrl = null;
  state.loginToken = sess.token;
  $('#qrImg').parentElement.classList.remove('hidden');
  $('#verifyPane').classList.add('hidden');
  $('.code-row') && $('.code-row').classList.add('hidden');
  $('#qrState').textContent = '正在唤起浏览器…（约 10 秒）';
  if (state.qrTimer) clearInterval(state.qrTimer);

  let shownQr = false;
  const poll = async () => {
    try {
      const s = await api(`/api/douyin/login/status/${sess.token}`);
      if (s.state === 'waiting') {
        $('#qrImg').parentElement.classList.remove('hidden');
        $('#verifyPane').classList.add('hidden');
        if (s.qrUrl && s.qrUrl !== state.lastQrUrl) {
          $('#qrImg').src = `${s.qrUrl}&t=${Date.now()}`;
          state.lastQrUrl = s.qrUrl;
          shownQr = true;
        }
        $('#qrState').textContent = shownQr
          ? (s.detail || '请用抖音 App 扫码（10 分钟内有效，过期自动换新码）')
          : '正在获取二维码…（网络慢时可能要一两分钟，会自动重试）';
      } else if (s.state === 'verify') {
        // 扫码后被拦到二次验证：二维码已经没用了，改看容器里的真实页面
        $('#qrImg').parentElement.classList.add('hidden');
        $('#verifyPane').classList.remove('hidden');
        const v = s.verify || {};
        $('.code-row').classList.toggle('hidden', !v.needCode);
        if (s.screenUrl && s.screenUrl !== state.lastScreenUrl) {
          $('#screenImg').src = `${s.screenUrl}&t=${Date.now()}`;
          state.lastScreenUrl = s.screenUrl;
        }
        $('#qrState').textContent = `${s.detail || '需要完成二次验证'}${s.leftSeconds ? `（还剩 ${Math.ceil(s.leftSeconds / 60)} 分钟）` : ''}`;
      } else if (s.state === 'ok') {
        finishQr('登录成功', true);
      } else if (s.state === 'expired') {
        // 过期就别再挂旧码了：挂着只会诱导用户扫一张死码
        $('#qrImg').parentElement.classList.add('hidden');
        finishQr('二维码已超时，请点「重新开始」换新码', false);
      } else if (s.state === 'failed') {
        finishQr('登录失败：' + (s.detail || '未知原因'), false);
      } else {
        $('#qrState').textContent = s.detail || '准备中…';
      }
    } catch (e) {
      // 会话可能已被重启/替换（容器重启、重新发起登录）：自动接上当前会话，
      // 否则弹窗会停在旧 token 上，用户看到的是一张永远不动的死码。
      try {
        const cur = await api(`/api/douyin/login/current/${encodeURIComponent(state.current)}`);
        if (cur && cur.token && cur.token !== sess.token) {
          openQrModal(cur);
          return;
        }
      } catch (_) { /* 接不上就按原样报错 */ }
      finishQr('查询失败：' + e.message, false);
    }
  };
  poll();
  state.qrTimer = setInterval(poll, 2500);
}

function finishQr(text, ok) {
  if (state.qrTimer) clearInterval(state.qrTimer);
  state.qrTimer = null;
  $('#qrState').textContent = text;
  $('#hint').textContent = text;
  if (ok) setTimeout(() => $('#qrModal').classList.add('hidden'), 1200);
}

$('#qrClose').addEventListener('click', () => {
  if (state.qrTimer) clearInterval(state.qrTimer);
  state.qrTimer = null;
  $('#qrModal').classList.add('hidden');
});

// 验证页卡死 / 码换了想重来时，强制结束上一轮（它会占着该账号的浏览器锁）
$('#qrRestart').addEventListener('click', async () => {
  if (!state.current) return;
  const btn = $('#qrRestart');
  btn.disabled = true;
  try {
    const sess = await api(
      `/api/douyin/login/${encodeURIComponent(state.current)}?force=true`,
      { method: 'POST' }
    );
    openQrModal(sess);
  } catch (e) {
    $('#qrState').textContent = '重新发起失败：' + e.message;
  } finally {
    btn.disabled = false;
  }
});

// 二次验证代填：只是把用户收到的验证码敲进容器里的页面，不绕过验证
async function submitCode() {
  const code = ($('#codeInput').value || '').trim();
  if (!code || !state.loginToken) return;
  const btn = $('#codeSubmit');
  btn.disabled = true;
  try {
    await api(`/api/douyin/login/code/${state.loginToken}`, {
      method: 'POST',
      body: JSON.stringify({ code }),
    });
    $('#codeInput').value = '';
    $('#qrState').textContent = '验证码已提交，等待页面结果…';
  } catch (e) {
    $('#qrState').textContent = '提交失败：' + e.message;
  } finally {
    btn.disabled = false;
  }
}

$('#codeSubmit').addEventListener('click', submitCode);
$('#codeInput').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') submitCode();
});

// 手动请求代点「短信验证码」：自动代点失败时用户主动推进
async function requestSms() {
  if (!state.loginToken) return;
  const btn = $('#smsSend');
  btn.disabled = true;
  try {
    await api(`/api/douyin/login/sms/${state.loginToken}`, { method: 'POST' });
    $('#qrState').textContent = '正在代点「短信验证码」，请留意手机短信（约 2 秒后可看画面）…';
  } catch (e) {
    $('#qrState').textContent = '代点失败：' + e.message;
  } finally {
    setTimeout(() => { btn.disabled = false; }, 3000);
  }
}
$('#smsSend') && $('#smsSend').addEventListener('click', requestSms);

// ------------------------------------------------------------------ 自动续火花设置
async function loadSettings() {
  if (!state.current) return;
  try {
    const s = await api(`/api/settings/${encodeURIComponent(state.current)}`);
    state.settings = s;
    renderSettings(s);
  } catch (e) {
    $('#accountSummary').innerHTML = `<span class="item" style="color:#ff9a63">设置加载失败：${escapeHtml(e.message)}</span>`;
  }
}

function renderSettings(s) {
  const a = s.account;
  $('#accountSummary').innerHTML = [
    `<span class="item">当前账号：<b>${escapeHtml(a.label)}</b></span>`,
    `<span class="sep">·</span>`,
    `<span class="item">账号 ID：<b>${escapeHtml(a.id)}</b></span>`,
    `<span class="sep">·</span>`,
    `<span class="item">登录状态：<b>${a.loggedIn ? '已登录' : '未登录'}</b></span>`,
    `<span class="sep">·</span>`,
    `<span class="item">自动续火花：<b>${a.enabled ? '已开启' : '已关闭'}</b></span>`,
  ].join(' ');

  $('#settingsWarnings').innerHTML = (s.warnings || [])
    .map((w) => `<div>⚠ ${escapeHtml(w)}</div>`).join('');

  $('#autoEnabled').checked = !!a.enabled;
  const sch = s.schedule || {};
  $('#dailyTime').value = sch.dailyTime || '09:00';
  $('#defaultText').value = s.defaultText || '';
  $('#saveNote').textContent = '';

  state.targetRows = (s.targets || []).map((t) => ({ friend: t.friend, text: t.text || '' }));
  renderTargetEditor();
}

function renderTargetEditor() {
  const box = $('#targetEditor');
  if (!state.targetRows.length) {
    box.innerHTML = '<div class="empty">还没有选择好友——可在下方「火花状态」里勾选，或点「手动添加好友」</div>';
    return;
  }
  box.innerHTML = state.targetRows.map((t, i) => `
    <div class="target-row" data-i="${i}">
      <span class="friend">${escapeHtml(t.friend)}</span>
      <input type="text" value="${escapeHtml(t.text)}" maxlength="60" placeholder="内容（留空用默认）" data-text="${i}" />
      <button class="remove" data-remove="${i}">移除</button>
    </div>`).join('');
  box.querySelectorAll('[data-text]').forEach((el) => {
    el.addEventListener('input', (e) => {
      state.targetRows[Number(e.target.dataset.text)].text = e.target.value;
    });
  });
  box.querySelectorAll('[data-remove]').forEach((el) => {
    el.addEventListener('click', (e) => {
      state.targetRows.splice(Number(e.currentTarget.dataset.remove), 1);
      renderTargetEditor();
    });
  });
}

function collectSettingsPayload() {
  return {
    enabled: $('#autoEnabled').checked,
    dailyTime: $('#dailyTime').value || '09:00',
    defaultText: $('#defaultText').value,
    targets: state.targetRows
      .map((t) => ({ friend: t.friend.trim(), text: (t.text || '').trim() }))
      .filter((t) => t.friend),
  };
}

async function saveAllSettings() {
  if (!state.current) return;
  const btn = $('#saveSettings');
  btn.disabled = true;
  $('#saveNote').textContent = '保存中…';
  try {
    const r = await api(`/api/settings/${encodeURIComponent(state.current)}`, {
      method: 'POST',
      body: JSON.stringify(collectSettingsPayload()),
    });
    $('#saveNote').textContent = `✓ ${r.note}`;
    await loadSettings();
  } catch (e) {
    $('#saveNote').textContent = '保存失败：' + e.message;
  } finally {
    btn.disabled = false;
  }
}

$('#saveSettings').addEventListener('click', saveAllSettings);

$('#addTarget').addEventListener('click', () => {
  const name = prompt('输入好友昵称（需与抖音会话列表里的名字完全一致）：');
  const friend = (name || '').trim();
  if (!friend) return;
  if (state.targetRows.some((t) => t.friend === friend)) {
    $('#saveNote').textContent = `「${friend}」已在列表中`;
    return;
  }
  state.targetRows.push({ friend, text: '' });
  renderTargetEditor();
  $('#saveNote').textContent = '已添加，记得点「保存全部设置」';
});

$('#saveContent').addEventListener('click', async () => {
  // 默认内容也随整体设置一起保存，避免只存一半
  await saveAllSettings();
});

// ------------------------------------------------------------------ 通知设置
async function loadNotifications() {
  try {
    const n = await api('/api/notifications');
    $('#notifyEnabled').checked = !!n.enabled;
    $('#barkEnabled').checked = !!(n.bark && n.bark.enabled);
    $('#barkBaseUrl').value = (n.bark && n.bark.baseUrl) || '';
    $('#barkDeviceKey').value = '';
    $('#barkDeviceKey').placeholder = n.bark && n.bark.hasDeviceKey
      ? `已配置（${n.bark.deviceKeyMasked}），留空不修改` : '填写设备 Key';
    $('#barkGroup').value = (n.bark && n.bark.group) || 'sparkkeeper';
    $('#barkLevel').value = (n.bark && n.bark.level) || 'active';
    $('#webhookEnabled').checked = !!(n.webhook && n.webhook.enabled);
    $('#webhookUrl').value = '';
    $('#webhookUrl').placeholder = n.webhook && n.webhook.hasUrl
      ? `已配置（${n.webhook.urlMasked}），留空不修改` : '填写 Webhook URL';
    const events = new Set(n.events || []);
    document.querySelectorAll('.notify-event').forEach((el) => { el.checked = events.has(el.value); });
  } catch (e) {
    $('#notifyMsg').textContent = '加载失败：' + e.message;
  }
}

async function saveNotifications() {
  const btn = $('#saveNotify');
  btn.disabled = true;
  $('#notifyMsg').textContent = '保存中…';
  try {
    await api('/api/notifications', {
      method: 'POST',
      body: JSON.stringify({
        enabled: $('#notifyEnabled').checked,
        events: Array.from(document.querySelectorAll('.notify-event:checked')).map((el) => el.value),
        bark: {
          enabled: $('#barkEnabled').checked,
          baseUrl: $('#barkBaseUrl').value.trim(),
          deviceKey: $('#barkDeviceKey').value.trim(),
          group: $('#barkGroup').value.trim() || 'sparkkeeper',
          level: $('#barkLevel').value,
        },
        webhook: {
          enabled: $('#webhookEnabled').checked,
          url: $('#webhookUrl').value.trim(),
        },
      }),
    });
    $('#notifyMsg').textContent = '✓ 已保存';
    await loadNotifications();
  } catch (e) {
    $('#notifyMsg').textContent = '保存失败：' + e.message;
  } finally {
    btn.disabled = false;
  }
}

$('#saveNotify').addEventListener('click', saveNotifications);
$('#testNotify').addEventListener('click', async () => {
  const btn = $('#testNotify');
  btn.disabled = true;
  $('#notifyMsg').textContent = '发送中…';
  try {
    const r = await api('/api/notifications/test', { method: 'POST' });
    $('#notifyMsg').textContent = r.detail || (r.ok ? '发送成功' : '发送失败');
  } catch (e) {
    $('#notifyMsg').textContent = '测试失败：' + e.message;
  } finally {
    btn.disabled = false;
  }
});

// ------------------------------------------------------------------ 火花状态
$('#streaks').addEventListener('click', async () => {
  if (!state.current || state.streakBusy) return;
  state.streakBusy = true;
  const btn = $('#streaks');
  btn.disabled = true;
  const tbody = $('#streakTable tbody');
  tbody.innerHTML = '<tr><td colspan="3" class="empty">正在启动抓取任务…</td></tr>';

  const finish = () => { btn.disabled = false; state.streakBusy = false; };

  try {
    // 异步启动：立即返回 jobId，避免长连接被网络层重置（Failed to fetch）
    const started = await api(`/api/douyin/streaks/${encodeURIComponent(state.current)}/start`, { method: 'POST' });
    const jobId = started.jobId;
    const began = Date.now();
    const poll = async () => {
      try {
        const job = await api(`/api/douyin/streaks/job/${jobId}`);
        if (job.status === 'done') {
          renderStreaks(job.conversations || []);
          finish();
          return;
        }
        if (job.status === 'error') {
          if (job.error === 'need_login') {
            tbody.innerHTML = '<tr><td colspan="3" class="empty">账号还没登录，先点「扫码登录」</td></tr>';
            $('#hint').textContent = '需要登录：' + (job.detail || '');
          } else {
            tbody.innerHTML = `<tr><td colspan="3" class="empty">读取失败：${job.error || ''} ${job.detail || ''}</td></tr>`;
          }
          finish();
          return;
        }
        if (Date.now() - began > 240000) {
          tbody.innerHTML = '<tr><td colspan="3" class="empty">抓取超时（4 分钟），请稍后重试</td></tr>';
          finish();
          return;
        }
        tbody.innerHTML = `<tr><td colspan="3" class="empty">${job.detail || '正在抓取…'}（已用 ${Math.round((Date.now()-began)/1000)} 秒）</td></tr>`;
      } catch (e) {
        // 单次轮询失败不中断，继续下一轮（网络抖动容错）
        tbody.innerHTML = `<tr><td colspan="3" class="empty">查询进度中…（${e.message}）</td></tr>`;
      }
      setTimeout(poll, 3000);
    };
    setTimeout(poll, 1500);
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="3" class="empty">启动失败：${e.message}</td></tr>`;
    finish();
  }
});

function renderStreaks(rows) {
  const tbody = $('#streakTable tbody');
  state.streakRows = rows || [];
  if (!state.streakRows.length) {
    tbody.innerHTML = '<tr><td colspan="4" class="empty">会话列表是空的</td></tr>';
    return;
  }
  // 有火花的排前面，其次按天数降序
  state.streakRows.sort((a, b) => (b.days - a.days) || a.name.localeCompare(b.name));
  const selected = new Set(state.targetRows.map((t) => t.friend));
  tbody.innerHTML = state.streakRows
    .map((r, i) => {
      const cls = r.days > 0 ? (r.lit ? 'pill on' : 'pill off') : 'pill none';
      const txt = r.days > 0 ? (r.lit ? '点亮' : '已熄灭') : '无火花';
      const days = r.days > 0 ? `${r.days} 天` : '—';
      const checked = selected.has(r.name) ? ' checked' : '';
      return `<tr>
        <td><input type="checkbox" class="streak-check" data-i="${i}"${checked} /></td>
        <td>${escapeHtml(r.name)}</td><td>${days}</td><td><span class="${cls}">${txt}</span></td>
      </tr>`;
    })
    .join('');
}

$('#addChecked').addEventListener('click', () => {
  const boxes = Array.from(document.querySelectorAll('.streak-check:checked'));
  if (!boxes.length) {
    $('#checkHint').textContent = '请先勾选要续火花的好友';
    return;
  }
  let added = 0;
  boxes.forEach((box) => {
    const r = state.streakRows[Number(box.dataset.i)];
    if (!r) return;
    if (!state.targetRows.some((t) => t.friend === r.name)) {
      state.targetRows.push({ friend: r.name, text: '' });
      added++;
    }
  });
  renderTargetEditor();
  $('#checkHint').textContent = added
    ? `已加入 ${added} 位好友，记得点「保存全部设置」`
    : '所选好友都已在续火花列表里';
});

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

// ------------------------------------------------------------------ 执行与记录
$('#run').addEventListener('click', async () => {
  const btn = $('#run');
  btn.disabled = true;
  $('#msg').textContent = '执行中…';
  try {
    const force = $('#force').checked;
    const r = await api(`/api/run?force=${force}`, { method: 'POST' });
    $('#msg').textContent = `完成：${r.outcomes
      .map((o) => `${o.account_id} 发送${o.sent}/失败${o.failed}/待核验${o.uncertain}`)
      .join('；')}`;
    await loadHistory();
  } catch (e) {
    $('#msg').textContent = '执行失败：' + e.message;
  } finally {
    btn.disabled = false;
  }
});

async function loadHistory() {
  try {
    const rows = await api('/api/history?limit=50');
    const body = $('#history tbody');
    body.innerHTML = rows
      .map((r) => `<tr><td>${escapeHtml(r.account_id)}</td><td>${escapeHtml(r.target_id)}</td><td>${r.day}</td><td>${escapeHtml(r.status)}</td><td>${escapeHtml(r.evidence)}</td><td>${escapeHtml(r.detail || '')}</td></tr>`)
      .join('') || '<tr><td colspan="6" class="empty">暂无记录</td></tr>';
  } catch (e) {
    $('#history tbody').innerHTML = `<tr><td colspan="6" class="empty">加载失败：${e.message}</td></tr>`;
  }
}

async function loadLogs() {
  try {
    const rows = await api('/api/logs?limit=20');
    const box = $('#runLog');
    box.innerHTML = rows
      .map((r) => `<div class="log-row"><span class="log-time">${escapeHtml(r.time)}</span><span class="log-text ${r.level === 'ERROR' ? 'log-error' : ''}">${escapeHtml(r.text)}${r.count > 1 ? ` <span class="log-count">×${r.count}</span>` : ''}</span></div>`)
      .join('') || '<div class="empty">暂无记录，程序正常运行时会陆续显示</div>';
  } catch (e) {
    $('#runLog').innerHTML = `<div class="empty">日志加载失败：${escapeHtml(e.message)}</div>`;
  }
}

loadStatus().then(() => loadSettings());
loadSchedulerStatus();
loadNotifications();
setInterval(loadSchedulerStatus, 30000);
loadHistory();
loadLogs();
setInterval(loadLogs, 10000);
