const $ = (s) => document.querySelector(s);
// 同时兼容独立端口（/）与飞牛统一网关（/app/sparkkeeper/）。
const APP_BASE = new URL('../', document.currentScript.src).href;
// 服务端返回的图片地址是站点根路径（/api/...），在网关前缀下必须补上本应用前缀，
// 否则请求会打到飞牛根路径上 404：二维码和二次验证画面都会空白，登录直接做不了。
const appAsset = (p) => new URL(String(p).replace(/^\//, ''), APP_BASE).href;
// 走飞牛统一网关时路径前缀不是 "/"；用它区分"没管理员权限"和"没填访问令牌"，
// 否则网关模式下会提示用户去加 ?token=，越看越糊涂。
const IN_GATEWAY = new URL(APP_BASE).pathname.length > 1;

const state = {
  accounts: [],
  current: '',
  qrTimer: null,
  lastQrUrl: null,
  lastScreenUrl: null,
  loginToken: null,
  streakBusy: false,
  streakStage: '',       // 抓取阶段：browser / im / scroll / done
  streakStartedAt: 0,    // 服务端返回的任务开始时间（秒）
  settings: null,        // 当前账号的设置（GET /api/settings 结果）
  targetRows: [],        // 设置里的目标好友编辑行 [{friend, text}]
  streakRows: [],        // 最近一次抓取的好友列表（供勾选）
};

async function api(path, opts = {}) {
  const res = await fetch(new URL(path.replace(/^\//, ''), APP_BASE), {
    headers: { 'Content-Type': 'application/json' },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    let msg = data.detail !== undefined && data.detail !== '' ? data.detail : (data.error || `HTTP ${res.status}`);
    if (res.status === 401) {
      msg = IN_GATEWAY
        ? '没有访问权限：请用飞牛管理员账号，从 NAS 桌面的「火花管家」图标进入'
        : '未授权：请用带 ?token=你的令牌 的地址打开一次';
    } else if (res.status === 403 && /跨站/.test(String(msg))) {
      msg = '这次操作被安全校验拦下了，请刷新页面重试；如果每次保存都这样，说明版本过旧，请更新到最新版';
    }
    const err = new Error(msg || `HTTP ${res.status}`);
    err.payload = data;
    throw err;
  }
  return data;
}

// ------------------------------------------------------------------ 状态
function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

// ------------------------------------------------------------------ 总览统计
function todayStr() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

function updateOverviewAccounts(s) {
  const n = s.accounts != null ? s.accounts : (s.accountList || []).length;
  const el = $('#ovAccountsN'), sub = $('#ovAccountsSub');
  if (!el) return;
  el.textContent = n;
  sub.textContent = `续火花对象 ${s.targets != null ? s.targets : '—'} 位`;
}

function updateOverviewTimer(s) {
  const t = $('#ovTimerT'), sub = $('#ovTimerSub');
  if (!t) return;
  t.textContent = (s.windowStart && s.windowEnd)
    ? `${s.windowStart}–${s.windowEnd}`
    : (s.dailyTime || '—');
  sub.innerHTML = s.alive
    ? '<span class="pill on">运行中</span>'
    : '<span class="pill off">未运行</span>';
}

function updateOverviewToday(rows) {
  const el = $('#ovTodayN'), sub = $('#ovTodaySub');
  if (!el) return;
  const day = todayStr();
  const todays = (rows || []).filter((r) => r.day === day);
  const sent = todays.filter((r) => r.status === 'sent' || r.status === 'needs_verification').length;
  const failed = todays.filter((r) => r.status === 'failed').length;
  el.textContent = sent;
  sub.textContent = failed ? `失败 ${failed} · 记录 ${todays.length}` : `记录 ${todays.length}`;
}

function updateOverviewStreak(rows) {
  const el = $('#ovStreakD'), sub = $('#ovStreakSub');
  if (!el) return;
  const list = (rows || []).filter((r) => r.days > 0);
  if (!list.length) {
    el.textContent = '—';
    sub.textContent = (rows && rows.length) ? '暂无点亮的好友' : '点「刷新火花状态」读取';
    return;
  }
  const top = list.reduce((a, b) => (b.days > a.days ? b : a));
  el.textContent = top.days;
  sub.textContent = `${top.name} · 共 ${list.length} 位点亮`;
}

async function loadTodayCount() {
  try {
    const rows = await api(`/api/history?day=${todayStr()}&limit=200`);
    updateOverviewToday(rows);
  } catch (e) { /* 总览统计失败不打扰主流程 */ }
}

async function loadStatus() {
  try {
    const s = await api('/api/status');
    $('#status').innerHTML =
      `<b>${s.app}</b> · 时区 ${s.timezone} · 调度${s.dispatchEnabled ? '开启' : '关闭'}` +
      ` · 账号 ${s.accounts} · 目标 ${s.targets}`;
    state.accounts = s.accountList || [];
    renderAccountPicker();
    updateOverviewAccounts(s);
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
      ` · ${(s.windowStart && s.windowEnd)
        ? `每天 ${escapeHtml(s.windowStart)}–${escapeHtml(s.windowEnd)} 随机时刻`
        : `每天 ${escapeHtml(s.dailyTime)}`}` +
      ` · 总闸${s.dispatchEnabled ? '开启' : '关闭'}` +
      ` · 最近心跳 ${escapeHtml(age)} · 最近执行 ${escapeHtml(lastRun)}` +
      (hb.lastError ? `<div class="warnings">⚠ ${escapeHtml(hb.lastError)}</div>` : '');
    updateOverviewTimer(s);
  } catch (e) {
    $('#schedulerStatus').textContent = '定时器状态加载失败：' + e.message;
  }
}

function renderAccountPicker() {
  const sel = $('#account');
  const list = state.accounts.filter((a) => a.worker === 'douyin');
  if (!list.length) {
    sel.innerHTML = '<option value="">（还没有账号）</option>';
    sel.disabled = true;
    $('#login').disabled = true;
    $('#streaks2').disabled = true;
    // 新装默认零账号：给一句下一步该干什么，别让用户对着空下拉发呆
    if (!$('#hint').textContent.trim()) {
      $('#hint').textContent = '还没有账号，先点「新建账号」起个名字，再点「扫码登录」';
    }
    return;
  }
  sel.disabled = false;
  // 有账号时必须把扫码登录一并解锁：空列表分支会把 #login 置灰，若这里不复位，
  // 用户删光账号再新建后按钮仍是灰的，只能刷新页面才能点（v0.2.0-29 修复）。
  $('#login').disabled = false;
  $('#streaks2').disabled = false;
  // 账号名是用户输入（也可能来自旧配置），必须转义后再拼 HTML：
  // 未转义时把 <img onerror> 当账号名就能在控制台里执行脚本（2026-12-05 实测）
  sel.innerHTML = list
    .map((a) => `<option value="${escapeHtml(a.id)}">${escapeHtml(a.label || a.id)}（${escapeHtml(a.id)}）</option>`)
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
  spStop(true);
  loadSettings();
});

// ------------------------------------------------------------------ 扫码登录
$('#login').addEventListener('click', async () => {
  if (!state.current) return;
  const btn = $('#login');
  // 已有登录态时点「扫码登录」= 想换新会话：旧会话可能已被服务端降级
  // （cookie 在但列表不正常），不带 relogin 后端会直接回「已有登录态，
  // 无需扫码」，码根本出不来（2026-12-23 事故定案）。先跟用户确认。
  let relogin = false;
  if (state.settings && state.settings.account && state.settings.account.loggedIn) {
    const ok = window.confirm(
      '当前账号已有登录态。\n重新登录会清除旧会话并需要重新扫码'
      + '——登录异常（抓不到会话、发送失败）时用它恢复。确定重新登录吗？');
    if (!ok) return;
    relogin = true;
  }
  btn.disabled = true;
  $('#hint').textContent = '正在唤起浏览器…';
  try {
    const q = relogin ? '?relogin=true&force=true' : '';
    const sess = await api(`/api/douyin/login/${encodeURIComponent(state.current)}${q}`, { method: 'POST' });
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
          $('#qrImg').src = `${appAsset(s.qrUrl)}&t=${Date.now()}`;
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
          $('#screenImg').src = `${appAsset(s.screenUrl)}&t=${Date.now()}`;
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
  if (ok) {
    // 登录成功后自动刷新账号状态，别让用户手动 F5 才看到"已登录"。
    // 稍等 1.2 秒：浏览器线程要把 cookie 落盘、关掉 context 后，
    // /api/settings 读到的登录态才是最终值（登录弹窗此刻也一起收起）。
    setTimeout(async () => {
      $('#qrModal').classList.add('hidden');
      await loadStatus();
      await loadSettings();
      $('#hint').textContent = text + '，状态已更新';
    }, 1200);
  }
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
  const summary = [
    `<span class="item">当前账号：<b>${escapeHtml(a.label)}</b></span>`,
    `<span class="sep">·</span>`,
    `<span class="item">账号 ID：<b>${escapeHtml(a.id)}</b></span>`,
    `<span class="sep">·</span>`,
    `<span class="item">登录状态：<b>${a.loggedIn ? '已登录' : '未登录'}</b></span>`,
    `<span class="sep">·</span>`,
    `<span class="item">自动续火花：<b>${a.enabled ? '已开启' : '已关闭'}</b></span>`,
  ];
  // 账号健康：上次抓取的会话数。降级态（偏少/数字 ID 昵称）标黄警示——
  // 2026-12-23 事故里降级全程绿灯，用户直到发送全失败才知道，这里补上可见性。
  const h = s.streakHealth;
  if (h && typeof h.count === 'number') {
    summary.push(`<span class="sep">·</span>`);
    summary.push(h.degraded
      ? `<span class="item" style="color:var(--warn)">上次抓取：<b>${h.count}</b> 个会话（异常，疑似降级）</span>`
      : `<span class="item">上次抓取：<b>${h.count}</b> 个会话</span>`);
  }
  $('#accountSummary').innerHTML = summary.join(' ');

  $('#settingsWarnings').innerHTML = (s.warnings || [])
    .map((w) => `<div>⚠ ${escapeHtml(w)}</div>`).join('');

  $('#autoEnabled').checked = !!a.enabled;
  const sch = s.schedule || {};
  $('#dailyTime').value = sch.dailyTime || '09:00';
  $('#windowStart').value = sch.windowStart || '';
  $('#windowEnd').value = sch.windowEnd || '';
  // 时间模式二选一：后端只在窗口成对合法时返回窗口值，有窗口即随机模式
  const winMode = !!(sch.windowStart && sch.windowEnd);
  $('#modeWindow').checked = winMode;
  $('#modeFixed').checked = !winMode;
  applySchedMode();
  $('#saveNote').textContent = '';

  // 消息池：后端 pool 缺失（旧接口）时按 defaultText 造一条文字兜底
  state.pool = (Array.isArray(s.pool) && s.pool.length
    ? s.pool
    : [{ type: 'text', text: s.defaultText || '在' }])
    .map((m) => ({
      type: m.type === 'sticker' ? 'sticker' : 'text',
      value: m.type === 'sticker' ? (m.name || '') : (m.text || ''),
    }))
    .filter((m) => m.value);
  renderPoolEditor();

  state.targetRows = (s.targets || []).map((t) => ({
    friend: t.friend, text: t.text || '', sticker: t.sticker || '',
    group: !!t.group,
  }));
  renderTargetEditor();
}

function renderPoolEditor() {
  const box = $('#poolEditor');
  if (!state.pool.length) {
    box.innerHTML = '<div class="empty">池子是空的——点下方按钮添加；空池会发「在」</div>';
    return;
  }
  box.innerHTML = state.pool.map((m, i) => `
    <div class="target-row" data-pi="${i}">
      <span class="friend">${m.type === 'sticker' ? '表情' : '文字'}</span>
      <input type="text" value="${escapeHtml(m.value)}" maxlength="${m.type === 'sticker' ? 30 : 60}"
             placeholder="${m.type === 'sticker' ? '表情名（如 比心）' : '消息内容'}" data-pool="${i}" />
      <button class="remove" data-premove="${i}">移除</button>
    </div>`).join('');
  box.querySelectorAll('[data-pool]').forEach((el) => {
    el.addEventListener('input', (e) => {
      state.pool[Number(e.target.dataset.pool)].value = e.target.value;
    });
  });
  box.querySelectorAll('[data-premove]').forEach((el) => {
    el.addEventListener('click', (e) => {
      state.pool.splice(Number(e.currentTarget.dataset.premove), 1);
      renderPoolEditor();
    });
  });
}

function collectSettingsPayload() {
  // 时间模式二选一：选了随机窗口就必须两个时间都填；固定模式不提交窗口
  //（后端收到空值即清掉已存窗口，退回单点——UI 与配置始终一致）
  const winMode = $('#modeWindow').checked;
  const ws = $('#windowStart').value || '';
  const we = $('#windowEnd').value || '';
  if (winMode && (!ws || !we)) {
    throw new Error('选了「时间段内随机」，请把开始和结束时间都填上，或改回「固定时间」');
  }
  return {
    enabled: $('#autoEnabled').checked,
    dailyTime: $('#dailyTime').value || '09:00',
    windowStart: winMode ? ws : '',
    windowEnd: winMode ? we : '',
    // defaultText 仍随包带给旧逻辑兜底；新逻辑以 messages 池为准
    defaultText: (state.pool.find((m) => m.type === 'text') || {}).value || '',
    messages: state.pool
      .map((m) => (m.type === 'sticker'
        ? { type: 'sticker', name: (m.value || '').trim() }
        : (m.value || '').trim()))
      .filter((m) => (typeof m === 'string' ? m : m.name)),
    targets: state.targetRows
      .map((t) => ({
        friend: t.friend.trim(),
        text: (t.text || '').trim(),
        sticker: (t.sticker || '').trim(),
        group: !!t.group,
      }))
      .filter((t) => t.friend),
  };
}

// 执行时间模式：固定时间 / 时间段内随机，二选一，一次只显示一组输入
function applySchedMode() {
  const winMode = $('#modeWindow').checked;
  $('#rowFixed').hidden = winMode;
  $('#rowWindow').hidden = !winMode;
}
['#modeFixed', '#modeWindow'].forEach((sel) => {
  $(sel).addEventListener('change', applySchedMode);
});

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
      <input type="text" value="${escapeHtml(t.sticker || '')}" maxlength="30" placeholder="表情名（可选，如 比心）" data-sticker="${i}" />
      <label class="group-tag" title="群聊目标：每天发一条保活跃，不回读火花（群不计火花）">
        <input type="checkbox" data-group="${i}"${t.group ? ' checked' : ''} /> 群
      </label>
      <button class="remove" data-remove="${i}">移除</button>
    </div>`).join('');
  box.querySelectorAll('[data-text]').forEach((el) => {
    el.addEventListener('input', (e) => {
      state.targetRows[Number(e.target.dataset.text)].text = e.target.value;
    });
  });
  box.querySelectorAll('[data-sticker]').forEach((el) => {
    el.addEventListener('input', (e) => {
      state.targetRows[Number(e.target.dataset.sticker)].sticker = e.target.value;
    });
  });
  box.querySelectorAll('[data-group]').forEach((el) => {
    el.addEventListener('change', (e) => {
      state.targetRows[Number(e.target.dataset.group)].group = e.target.checked;
    });
  });
  box.querySelectorAll('[data-remove]').forEach((el) => {
    el.addEventListener('click', (e) => {
      state.targetRows.splice(Number(e.currentTarget.dataset.remove), 1);
      renderTargetEditor();
    });
  });
}

async function saveAllSettings(btnSel = '#saveSettings', noteSel = '#saveNote') {
  if (!state.current) return;
  const btn = $(btnSel);
  const note = $(noteSel);
  btn.disabled = true;
  note.textContent = '保存中…';
  try {
    const r = await api(`/api/settings/${encodeURIComponent(state.current)}`, {
      method: 'POST',
      body: JSON.stringify(collectSettingsPayload()),
    });
    // 先重载再写提示：loadSettings 会清空 #saveNote，顺序反了提示就看不见了
    await loadSettings();
    // 总览四块各自独立加载：改完时间/好友后必须主动刷新，否则要等 30 秒轮询或手动 F5
    loadStatus();
    loadSchedulerStatus();
    if (state.streakRows && state.streakRows.length) renderStreaks(state.streakRows);
    note.textContent = `✓ ${r.note}`;
  } catch (e) {
    note.textContent = '保存失败：' + e.message;
  } finally {
    btn.disabled = false;
  }
}

$('#saveSettings').addEventListener('click', () => saveAllSettings());
// 火花状态页也要能保存：勾选加入后就在本页落盘，不必跳回设置页
$('#saveSettings2').addEventListener('click', () => saveAllSettings('#saveSettings2', '#checkHint'));

$('#addTarget').addEventListener('click', () => {
  const name = prompt('输入好友昵称（需与抖音会话列表里的名字完全一致）：');
  const friend = (name || '').trim();
  if (!friend) return;
  if (state.targetRows.some((t) => t.friend === friend)) {
    $('#saveNote').textContent = `「${friend}」已在列表中`;
    return;
  }
  state.targetRows.push({ friend, text: '', sticker: '', group: false });
  renderTargetEditor();
  $('#saveNote').textContent = '已添加，记得点「保存全部设置」';
});

$('#saveContent').addEventListener('click', async () => {
  // 消息池也随整体设置一起保存，避免只存一半
  await saveAllSettings();
});

$('#addPoolText').addEventListener('click', () => {
  state.pool = state.pool || [];
  state.pool.push({ type: 'text', value: '' });
  renderPoolEditor();
  $('#saveNote').textContent = '已加一条文字，记得点「保存发送内容」或「保存全部设置」';
});

$('#addPoolSticker').addEventListener('click', () => {
  state.pool = state.pool || [];
  state.pool.push({ type: 'sticker', value: '' });
  renderPoolEditor();
  $('#saveNote').textContent = '已加一条表情，记得点「保存发送内容」或「保存全部设置」';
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
// 刷新入口只在火花状态页（2026-12-16 用户要求移除账号管理页的按钮），
// 过滤 null 是防御：元素被移除后这里不至于抛错。
const streakButtons = () => [$('#streaks2')].filter(Boolean);
function setStreakBusy(on) { streakButtons().forEach((b) => { b.disabled = on; }); }

// ---- 抓取进度面板：阶段 + 进度条 + 已用时（用户看不到反馈会以为点击没生效）
const SP_STEPS = ['browser', 'im', 'scroll', 'done'];
const SP_PCT = { browser: 8, im: 34, scroll: 68, done: 100 };
let spTimer = null;
let spEnd = null;

function spStageOf(job) {
  if (job.stage) return job.stage;
  // 兼容旧后端（只回 detail）：从文案里推断阶段
  if (job.status === 'done') return 'done';
  const d = job.detail || '';
  if (d.indexOf('滚动') >= 0 || d.indexOf('已登录') >= 0) return 'scroll';
  if (d.indexOf('私信') >= 0) return 'im';
  return 'browser';
}

function spRender(stage, detail) {
  const box = $('#streakProg');
  if (!box) return;
  box.hidden = false;
  box.classList.toggle('is-done', stage === 'done');
  const idx = Math.max(0, SP_STEPS.indexOf(stage));
  $('#spSteps').querySelectorAll('li').forEach((li, i) => {
    li.className = stage === 'done' ? 'done' : (i < idx ? 'done' : (i === idx ? 'now' : ''));
  });
  if (detail) $('#spNow').textContent = detail;
  const fill = $('#spFill');
  if (fill) fill.style.width = (SP_PCT[stage] || 8) + '%';
  const mini = $('#streakMini');
  if (mini) { mini.hidden = false; mini.textContent = detail || ''; }

  // 总览的「最长火花」也要跟着动：在账号管理页点刷新时看不到火花页的进度面板，
  // 总览一直停在「点刷新读取」，用户会以为刷新没生效（2026-12-05 反馈）
  if (stage !== 'done') {
    const d = $('#ovStreakD'), sub = $('#ovStreakSub');
    if (d) {
      d.textContent = '读取中';
      if (sub) sub.textContent = detail || '正在读取火花…';
    }
  }
}

function spTick() {
  if (!state.streakStartedAt) return;
  const sec = Math.max(0, Math.round(Date.now() / 1000 - state.streakStartedAt));
  const t = $('#spTime');
  if (t) t.textContent = sec + ' 秒';
  const mini = $('#streakMini');
  if (mini && !mini.hidden) mini.textContent = ($('#spNow').textContent || '抓取中') + ' · ' + sec + ' 秒';
  // 滚动抓取阶段服务端给不出细粒度进度，用时间缓推到 94%，避免进度条看着卡死
  if (state.streakStage === 'scroll') {
    const fill = $('#spFill');
    if (fill) fill.style.width = Math.min(94, 68 + sec * 0.35).toFixed(1) + '%';
  }
}

function spStop(hide) {
  if (spTimer) { clearInterval(spTimer); spTimer = null; }
  if (spEnd) { clearTimeout(spEnd); spEnd = null; }
  state.streakStage = '';
  state.streakStartedAt = 0;
  if (hide) {
    const box = $('#streakProg');
    if (box) box.hidden = true;
    const mini = $('#streakMini');
    if (mini) { mini.hidden = true; mini.textContent = ''; }
  }
}

async function startStreakRefresh() {
  if (!state.current || state.streakBusy) return;
  state.streakBusy = true;
  setStreakBusy(true);
  const tbody = $('#streakTable tbody');
  tbody.innerHTML = '<tr><td colspan="4" class="empty">正在抓取，进度见上方</td></tr>';

  spStop(true);
  state.streakStage = 'browser';
  state.streakStartedAt = Date.now() / 1000;
  spRender('browser', '正在启动浏览器…');
  spTick();
  spTimer = setInterval(spTick, 1000);

  const idle = () => { setStreakBusy(false); state.streakBusy = false; };

  try {
    // 异步启动：立即返回 jobId，避免长连接被网络层重置（Failed to fetch）
    const started = await api(`/api/douyin/streaks/${encodeURIComponent(state.current)}/start`, { method: 'POST' });
    const jobId = started.jobId;
    if (started.startedAt) state.streakStartedAt = started.startedAt;
    const began = Date.now();
    const poll = async () => {
      try {
        const job = await api(`/api/douyin/streaks/job/${jobId}`);
        if (job.startedAt) state.streakStartedAt = job.startedAt;
        if (job.status === 'done') {
          const rows = job.conversations || [];
          const sec = state.streakStartedAt
            ? Math.max(1, Math.round(Date.now() / 1000 - state.streakStartedAt))
            : 0;
          renderStreaks(rows);
          spRender('done', `读取完成，共 ${rows.length} 个会话`);
          const t = $('#spTime');
          if (t) t.textContent = sec ? `用时 ${sec} 秒` : '';
          state.streakStage = 'done';
          state.streakStartedAt = 0;
          if (spTimer) { clearInterval(spTimer); spTimer = null; }
          idle();
          spEnd = setTimeout(() => spStop(true), 2600);
          return;
        }
        if (job.status === 'error') {
          const needLogin = job.error === 'need_login';
          if (needLogin) {
            tbody.innerHTML = '<tr><td colspan="4" class="empty">账号还没登录，先点「扫码登录」</td></tr>';
            $('#hint').textContent = '需要登录：' + (job.detail || '');
          } else {
            tbody.innerHTML = `<tr><td colspan="4" class="empty">读取失败：${escapeHtml(job.error || '')} ${escapeHtml(job.detail || '')}</td></tr>`;
          }
          const ovD = $('#ovStreakD'), ovSub = $('#ovStreakSub');
          if (ovD) {
            ovD.textContent = '—';
            if (ovSub) ovSub.textContent = needLogin ? '账号未登录，先扫码登录' : '读取失败，可看运行日志';
          }
          spStop(true);
          idle();
          return;
        }
        if (Date.now() - began > 240000) {
          tbody.innerHTML = '<tr><td colspan="4" class="empty">抓取超时（4 分钟），请稍后重试</td></tr>';
          spStop(true);
          idle();
          return;
        }
        state.streakStage = spStageOf(job);
        spRender(state.streakStage, job.detail || '正在抓取…');
      } catch (e) {
        // 单次轮询失败不中断，继续下一轮（网络抖动容错）
        tbody.innerHTML = `<tr><td colspan="4" class="empty">查询进度中…（${escapeHtml(e.message)}）</td></tr>`;
      }
      setTimeout(poll, 3000);
    };
    setTimeout(poll, 1500);
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="4" class="empty">启动失败：${escapeHtml(e.message)}</td></tr>`;
    spStop(true);
    idle();
  }
}

streakButtons().forEach((b) => b.addEventListener('click', startStreakRefresh));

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
  // 已标「群」的目标不计火花：显示「群聊」而不是误导性的「无火花」
  const groupSet = new Set(state.targetRows.filter((t) => t.group).map((t) => t.friend));
  tbody.innerHTML = state.streakRows
    .map((r, i) => {
      const isGroup = groupSet.has(r.name);
      const cls = isGroup ? 'pill off' : (r.days > 0 ? (r.lit ? 'pill on' : 'pill off') : 'pill none');
      const txt = isGroup ? '群聊' : (r.days > 0 ? (r.lit ? '点亮' : '已熄灭') : '无火花');
      const days = r.days > 0 ? `${r.days} 天` : '—';
      const checked = selected.has(r.name) ? ' checked' : '';
      return `<tr>
        <td><input type="checkbox" class="streak-check" data-i="${i}"${checked} /></td>
        <td>${escapeHtml(r.name)}</td><td>${days}</td><td><span class="${cls}">${txt}</span></td>
      </tr>`;
    })
    .join('');
  updateOverviewStreak(state.streakRows);
}

// 页面刷新后恢复最近一次抓取结果：任务结果存在 Web 进程内存里，F5 不丢，
// 以免刚看完的火花数一刷新又变回「点刷新读取」
async function loadLastStreaks() {
  try {
    const r = await api('/api/douyin/streaks/last');
    if (!r || !r.found) return;
    if (r.accountId && state.current && r.accountId !== state.current) return;
    renderStreaks(r.conversations || []);
  } catch (e) { /* 没有历史结果时忽略，不影响主流程 */ }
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
      state.targetRows.push({ friend: r.name, text: '', sticker: '', group: false });
      added++;
    }
  });
  renderTargetEditor();
  $('#checkHint').textContent = added
    ? `已加入 ${added} 位好友，点「保存全部设置」生效`
    : '所选好友都已在续火花列表里';
});

// ------------------------------------------------------------------ 执行与记录
// 当前正在轮询的任务 id（用于「放弃本轮」按钮）；没有则为 null。
let activeRunJob = null;

function setRunBusy(busy) {
  $('#run').disabled = busy;
  $('#runCancel').hidden = !busy;
}

$('#runCancel').addEventListener('click', async () => {
  const jobId = activeRunJob;
  if (!jobId) return;
  const btn = $('#runCancel');
  btn.disabled = true;
  try {
    await api(`/api/run/cancel/${encodeURIComponent(jobId)}`, { method: 'POST' });
    $('#msg').textContent = '已请求停止：正在收尾，已发送的不回滚';
  } catch (e) {
    $('#msg').textContent = '停止请求失败：' + e.message;
  } finally {
    btn.disabled = false;
  }
});

$('#run').addEventListener('click', async () => {
  setRunBusy(true);
  $('#msg').textContent = '执行中…';
  let jobId = null;
  try {
    const force = $('#force').checked;
    // 后端改成异步任务：立即返回 jobId，再由轮询拿结果。
    // 同步等结果时长请求会被中间网络层掐断，用户只看到 Failed to fetch。
    const started = await api(`/api/run?force=${force}`, { method: 'POST' });
    jobId = started.jobId;
    activeRunJob = jobId;
    const began = Date.now();
    for (;;) {
      await new Promise((r) => setTimeout(r, 2000));
      const job = await api(`/api/run/status/${encodeURIComponent(jobId)}`);
      if (job.status === 'running') {
        const sec = Math.round((Date.now() - began) / 1000);
        $('#msg').textContent = `执行中… 已 ${sec} 秒（浏览器正在逐个发送，别关页面）`;
        continue;
      }
      if (job.status === 'error') throw new Error(job.detail || '执行失败');
      if (job.status === 'timeout') {
        $('#msg').textContent = '执行超时，已停止后续目标；详情见「运行日志」';
        await loadHistory();
        break;
      }
      if (job.status === 'cancelled') {
        $('#msg').textContent = '已停止本轮执行（已发送的不回滚）';
        await loadHistory();
        break;
      }
      const outcomes = job.outcomes || [];
      $('#msg').textContent = outcomes.length
        ? `完成：${outcomes
          .map((o) => `${o.account_id} 发送${o.sent}/失败${o.failed}/待核验${o.uncertain}`)
          .join('；')}`
        : '完成：没有需要发送的目标';
      await loadHistory();
      break;
    }
  } catch (e) {
    $('#msg').textContent = '执行失败：' + e.message;
  } finally {
    activeRunJob = null;
    setRunBusy(false);
  }
});

// 状态/证据是内部标识，直接显示 sent、page_echo 用户看不懂。
const HIST_STATUS = { sent: '已发送', failed: '失败', needs_verification: '待核验', in_flight: '发送中' };
const HIST_EVIDENCE = {
  page_echo: '页面回显', server_confirmed: '服务端确认', receipt_only: '仅回执', none: '无回执',
};

async function loadHistory() {
  try {
    const rows = await api('/api/history?limit=50');
    const body = $('#history tbody');
    body.innerHTML = rows
      .map((r) => {
        const st = r.status || '';
        const stText = HIST_STATUS[st] || st || '—';
        const stCls = st === 'sent' ? 'on' : (st === 'failed' ? 'off' : 'none');
        const evText = HIST_EVIDENCE[r.evidence] || r.evidence || '—';
        // 悬停显示原始 ID，界面只显示账号名/好友名，避免长 ID 撑爆列宽
        const acc = r.account_label || r.account_id || '';
        const tgt = r.target_label || r.target_id || '';
        return `<tr><td class="h-acc" title="${escapeHtml(r.account_id || '')}">${escapeHtml(acc)}</td>`
          + `<td class="h-tgt" title="${escapeHtml(r.target_id || '')}">${escapeHtml(tgt)}</td>`
          + `<td class="h-day">${escapeHtml(r.day || '')}</td>`
          + `<td class="h-st"><span class="pill ${stCls}">${escapeHtml(stText)}</span></td>`
          + `<td class="h-ev">${escapeHtml(evText)}</td>`
          // 降级改判的失败原因标红，别混在普通失败文案里被忽略
          + `<td class="h-detail${(r.detail || '').includes('降级') ? ' h-degraded' : ''}">${escapeHtml(r.detail || '')}</td></tr>`;
      })
      .join('') || '<tr><td colspan="6" class="empty">暂无记录</td></tr>';
    updateOverviewToday(rows);
  } catch (e) {
    $('#history tbody').innerHTML = `<tr><td colspan="6" class="empty">加载失败：${escapeHtml(e.message)}</td></tr>`;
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

// ------------------------------------------------------------------ 关于
function openReward(sup) {
  const m = $('#rewardModal');
  if (!m) return;
  $('#rewardTitle').textContent = sup.title || '赞赏作者';
  $('#rewardText').textContent = sup.text || '';
  $('#rewardHint').textContent = sup.hint || '';
  $('#rewardImg').src = new URL('static/reward.png', APP_BASE).href;
  m.classList.remove('hidden');
}

(function initReward() {
  const m = $('#rewardModal');
  if (!m) return;
  $('#rewardClose').addEventListener('click', () => m.classList.add('hidden'));
  m.addEventListener('click', (e) => { if (e.target === m) m.classList.add('hidden'); });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !m.classList.contains('hidden')) m.classList.add('hidden');
  });
})();

async function loadAbout() {
  try {
    const a = await api('/api/about');
    const ver = a.version || '';
    const sideVer = $('#sideVer');
    if (sideVer && ver) sideVer.textContent = 'v' + ver;

    $('#aboutName').textContent = a.name || '火花管家';
    $('#aboutCode').textContent = a.code || 'SPARKKEEPER';
    $('#aboutVer').textContent = ver ? 'v' + ver : '';
    $('#aboutTag').textContent = a.tagline || '';
    $('#aboutSum').textContent = a.summary || '';

    $('#aboutSteps').innerHTML = (a.usage || [])
      .map((s, i) => `<li><div class="as-n">${i + 1}</div><div class="as-body"><div class="as-t">${escapeHtml(s.title || '')}</div><div class="as-d">${escapeHtml(s.text || '')}</div></div></li>`)
      .join('') || '<li class="empty">暂无使用说明</li>';

    $('#aboutUpdates').innerHTML = (a.updates || [])
      .map((u) => `<div class="au-row"><span class="au-ver">v${escapeHtml(u.version || '')}</span><div class="au-body"><div class="au-t">${escapeHtml(u.title || '')}</div><div class="au-d">${escapeHtml(u.text || '')}</div></div></div>`)
      .join('') || '<div class="empty">暂无更新记录</div>';

    const au = a.author || {};
    const sign = $('#aboutSign');
    // 引号与破折号改由 CSS 伪元素加（.sign-text::before 等），窄屏可省引号；
    // 破折号+作者名独立成行靠右（0.2.0-37）。名字为空时整行隐藏，不能只剩破折号。
    sign.textContent = au.sign || '';
    sign.hidden = !au.sign;
    const an = $('#aboutAuthor');
    an.textContent = au.name || '';
    an.hidden = !au.name;

    const notice = $('#aboutNotice');
    notice.textContent = a.notice || '';
    notice.hidden = !a.notice;

    // 赞赏入口：后端确认有赞赏码才出现，避免点了空弹窗
    const sup = a.support || {};
    const thanks = $('#aboutThanks');
    if (thanks) {
      thanks.hidden = !sup.available;
      if (sup.available) {
        $('#thanksLead').textContent = sup.lead || '';
        const btn = $('#rewardBtn');
        btn.textContent = sup.entry || '赞赏作者';
        btn.onclick = () => openReward(sup);
      }
    }
  } catch (e) {
    $('#aboutUpdates').innerHTML = `<div class="empty">关于信息加载失败：${escapeHtml(e.message)}</div>`;
  }
}

loadStatus().then(() => { loadSettings(); loadLastStreaks(); });
loadSchedulerStatus();
loadNotifications();
loadAbout();
setInterval(loadSchedulerStatus, 30000);
loadHistory();
loadLogs();
setInterval(loadLogs, 10000);

// 切回总览时用内存里的最近结果重绘：抓取过程中用户可能在别的页面，
// 总览不该因为「没在第 0 秒看到」就一直显示未读取
document.addEventListener('view:change', (e) => {
  if (!e.detail || e.detail.view !== 'overview') return;
  if (state.streakRows && state.streakRows.length) updateOverviewStreak(state.streakRows);
});
