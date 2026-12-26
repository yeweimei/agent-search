/* AgentSearch admin panel — vanilla JS + Bootstrap 5 components (vendored). */
(() => {
  const TABS = ['overview', 'tokens', 'engines', 'searxng', 'search', 'read', 'proxy', 'guide'];
  const STATUS_MAP = {
    healthy: ['正常', 'success'],
    degraded: ['降级', 'warning'],
    unhealthy: ['异常', 'danger'],
    unknown: ['未知', 'secondary'],
  };
  const state = {
    csrfToken: null,
    user: null,
    tab: 'overview',
    proxy: null,
    engines: null,
    enginePage: 1,
    enginePageSize: 20,
    sx: null,
    sxEngines: [],
    sxDirty: {},
    sxEnginePage: 1,
    sxBusy: false,
    overview: null,
    bannerAt: 0,
  };
  let toastSeq = 0;
  let confirmResolver = null;
  let inputResolver = null;

  function $(id) { return document.getElementById(id); }
  function esc(value) {
    return String(value ?? '').replace(/[&<>"']/g, ch => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    }[ch]));
  }
  function pretty(data) { return JSON.stringify(data, null, 2); }
  function fmtTime(ts) {
    if (!ts) return '-';
    const d = new Date(Number(ts) * 1000);
    return Number.isNaN(d.getTime()) ? '-' : d.toLocaleString('zh-CN', { hour12: false });
  }
  function fmtDuration(seconds) {
    seconds = Math.max(0, Math.floor(Number(seconds) || 0));
    const d = Math.floor(seconds / 86400), h = Math.floor((seconds % 86400) / 3600), m = Math.floor((seconds % 3600) / 60), s = seconds % 60;
    const parts = [];
    if (d) parts.push(`${d} 天`);
    if (h) parts.push(`${h} 小时`);
    if (m) parts.push(`${m} 分`);
    if (!d && !h) parts.push(`${s} 秒`);
    return parts.join(' ');
  }
  function safeUrl(value) {
    try {
      const u = new URL(String(value || ''), window.location.origin);
      return (u.protocol === 'http:' || u.protocol === 'https:') ? u.href : '';
    } catch (_) { return ''; }
  }
  function routeLabel(route) {
    const v = String(route || '').toLowerCase();
    if (v === 'direct') return '直连';
    if (v === 'proxy') return '代理';
    return route || '-';
  }
  function statusBadge(value) {
    const key = String(value || '').toLowerCase();
    const [label, kind] = STATUS_MAP[key] || [value ? String(value) : '未知', 'secondary'];
    return `<span class="badge text-bg-${kind}">${esc(label)}</span>`;
  }
  function badge(ok, okText, badText) {
    return ok
      ? `<span class="badge text-bg-success">${esc(okText)}</span>`
      : `<span class="badge text-bg-danger">${esc(badText)}</span>`;
  }

  // ------------------------------------------------------------ feedback
  function toast(message, kind = 'success') {
    const cls = kind === 'danger' ? 'text-bg-danger' : kind === 'warning' ? 'text-bg-warning' : kind === 'secondary' ? 'text-bg-secondary' : 'text-bg-success';
    const closeCls = kind === 'warning' ? '' : ' btn-close-white';
    const el = document.createElement('div');
    el.className = `toast align-items-center border-0 ${cls}`;
    el.setAttribute('role', 'status');
    el.setAttribute('aria-live', 'polite');
    el.id = `toast-${++toastSeq}`;
    el.innerHTML = `<div class="d-flex"><div class="toast-body">${esc(message)}</div><button type="button" class="btn-close${closeCls} me-2 m-auto" data-bs-dismiss="toast" aria-label="关闭"></button></div>`;
    $('toast-container').appendChild(el);
    const t = new bootstrap.Toast(el, { delay: 3200 });
    el.addEventListener('hidden.bs.toast', () => el.remove());
    t.show();
  }

  function confirmDialog({ title = '请确认', message = '', okText = '确认', okClass = 'btn-danger' }) {
    return new Promise(resolve => {
      confirmResolver = resolve;
      $('confirm-title').textContent = title;
      $('confirm-message').textContent = message;
      const ok = $('confirm-ok');
      ok.textContent = okText;
      ok.className = `btn ${okClass}`;
      bootstrap.Modal.getOrCreateInstance($('confirm-modal')).show();
    });
  }

  function promptDialog({ title = '请输入', value = '', okText = '保存' }) {
    return new Promise(resolve => {
      inputResolver = resolve;
      $('input-modal-title').textContent = title;
      $('input-modal-input').value = value;
      $('input-modal-ok').textContent = okText;
      const el = $('input-modal');
      const modal = bootstrap.Modal.getOrCreateInstance(el);
      el.addEventListener('shown.bs.modal', () => {
        const input = $('input-modal-input');
        input.focus();
        input.select();
      }, { once: true });
      modal.show();
    });
  }

  async function api(path, options = {}) {
    const method = (options.method || 'GET').toUpperCase();
    const headers = { ...(options.headers || {}) };
    if (options.body !== undefined) headers['Content-Type'] = 'application/json';
    if (method !== 'GET' && state.csrfToken) headers['X-CSRF-Token'] = state.csrfToken;
    let response;
    try {
      response = await fetch('/web/api' + path, {
        method,
        headers,
        credentials: 'same-origin',
        body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
      });
    } catch (err) {
      throw new Error('无法连接管理服务: ' + err.message);
    }
    let body = null;
    const text = await response.text();
    try { body = text ? JSON.parse(text) : null; } catch (_) { body = null; }
    if (response.status === 401 && path !== '/auth/login' && path !== '/auth/session') {
      showLogin();
      throw new Error('登录已失效，请重新登录');
    }
    if (!response.ok) {
      const detail = body && (body.detail || body.error || body.message);
      let message;
      if (typeof detail === 'string') message = detail;
      else if (detail && typeof detail === 'object' && typeof detail.message === 'string') message = detail.message;
      else if (detail !== undefined && detail !== null) message = JSON.stringify(detail);
      else message = `请求失败 (${response.status})`;
      const err = new Error(message);
      err.status = response.status;
      err.detail = detail;
      throw err;
    }
    return body;
  }

  // ------------------------------------------------------------------ auth
  function showLogin() {
    state.csrfToken = null; state.user = null;
    $('app-view').classList.add('d-none');
    $('login-view').classList.remove('d-none');
    $('login-password').value = '';
    setTimeout(() => $('login-username').focus(), 30);
  }

  function showApp() {
    $('login-view').classList.add('d-none');
    $('app-view').classList.remove('d-none');
    $('user-label').textContent = state.user || 'admin';
    activateTab(tabFromHash(), { updateHash: false });
  }

  function tabFromHash() {
    const h = window.location.hash.replace(/^#/, '');
    return TABS.includes(h) ? h : 'overview';
  }

  function activateTab(tab, opts = {}) {
    if (!TABS.includes(tab)) tab = 'overview';
    state.tab = tab;
    document.querySelectorAll('.nav-item').forEach(btn => btn.classList.toggle('active', btn.dataset.tab === tab));
    document.querySelectorAll('.tab-panel').forEach(p => p.classList.toggle('d-none', p.id !== `tab-${tab}`));
    if (opts.updateHash !== false && window.location.hash !== '#' + tab) window.location.hash = tab;
    if (tab === 'overview') loadOverview();
    else refreshHealthBanner();
    if (tab === 'tokens') loadTokens();
    if (tab === 'engines') loadEngines();
    if (tab === 'searxng') loadSearxngPage();
    if (tab === 'proxy') loadProxy();
    if (tab === 'guide') renderGuide();
    closeMobileSidebar();
  }

  function closeMobileSidebar() {
    if (window.innerWidth >= 992) return;
    const el = $('sidebar');
    const oc = el && bootstrap.Offcanvas.getInstance(el);
    if (oc) oc.hide();
  }

  async function handleLogin(event) {
    event.preventDefault();
    const errorBox = $('login-error');
    errorBox.classList.add('d-none');
    const username = $('login-username').value.trim();
    const password = $('login-password').value;
    try {
      const data = await api('/auth/login', { method: 'POST', body: { username, password } });
      state.csrfToken = data.csrf_token; state.user = data.username;
      $('login-password').value = '';
      if (!window.location.hash) history.replaceState(null, '', '#overview');
      showApp();
    } catch (err) {
      errorBox.textContent = err.message;
      errorBox.classList.remove('d-none');
    }
  }

  async function handleLogout() {
    try { await api('/auth/logout', { method: 'POST' }); } catch (_) { /* ignore */ }
    showLogin();
  }

  async function changePassword() {
    const current = $('current-password').value;
    const next = $('new-password').value;
    const status = $('password-status');
    status.className = 'small mt-3';
    if (!current) { status.textContent = '请输入当前密码'; status.classList.add('text-danger'); return; }
    if (next.length < 8) { status.textContent = '新密码至少 8 位'; status.classList.add('text-danger'); return; }
    try {
      await api('/auth/password', { method: 'POST', body: { current_password: current, new_password: next } });
      $('current-password').value = ''; $('new-password').value = '';
      status.textContent = '密码已修改，其他登录会话已失效';
      status.classList.add('text-success');
      toast('管理员密码已修改');
      setTimeout(() => {
        const modal = bootstrap.Modal.getInstance($('password-modal'));
        if (modal) modal.hide();
        status.textContent = '';
      }, 900);
    } catch (err) {
      status.textContent = `修改失败：${err.message}`;
      status.classList.add('text-danger');
    }
  }

  // -------------------------------------------------------------- overview
  async function loadOverview() {
    try {
      const data = await api('/overview');
      state.overview = data;
      state.bannerAt = Date.now();
      renderHealthBanner(data);
      renderOverviewCards(data);
      renderOverviewHealth(data);
      renderOverviewProxy(data.egress || {});
      $('overview-health-time').textContent = `更新于 ${new Date().toLocaleTimeString('zh-CN', { hour12: false })}`;
    } catch (err) {
      $('overview-cards').innerHTML = `<div class="col-12"><div class="alert alert-danger mb-0">加载失败：${esc(err.message)}</div></div>`;
    }
  }

  async function refreshHealthBanner(force = false) {
    if (!force && Date.now() - state.bannerAt < 30000) return;
    try {
      const data = await api('/overview');
      state.overview = data;
      state.bannerAt = Date.now();
      renderHealthBanner(data);
    } catch (_) { /* keep previous banner */ }
  }

  function renderHealthBanner(data) {
    const el = $('health-banner');
    if (!data) { el.classList.add('d-none'); return; }
    const health = data.health || {};
    const issues = [];
    const status = String(health.status || 'unknown').toLowerCase();
    if (status !== 'healthy') {
      const label = (STATUS_MAP[status] || [status])[0];
      let msg = `服务状态：${label}`;
      if (health.searxng_available === false) msg += '，SearXNG 不可用';
      if (Array.isArray(health.upstream_errors) && health.upstream_errors.length) msg += `（${health.upstream_errors.join('；')}）`;
      issues.push({ level: 'danger', text: msg });
    } else if (health.searxng_available === false) {
      issues.push({ level: 'danger', text: 'SearXNG 不可用，搜索暂不可用' });
    } else if (health.upstream_status && !['ok', 'healthy'].includes(String(health.upstream_status).toLowerCase())) {
      const errs = Array.isArray(health.upstream_errors) && health.upstream_errors.length ? `（${health.upstream_errors.join('；')}）` : '';
      issues.push({ level: 'warning', text: `上游搜索状态异常：${health.upstream_status}${errs}` });
    }
    if (data.auth_required === false) {
      issues.push({ level: 'warning', text: '当前未启用 API Token 鉴权：任何能访问此地址的人都可以调用搜索接口' });
    }
    if (!issues.length) {
      el.classList.add('d-none');
      el.innerHTML = '';
      return;
    }
    const level = issues.some(i => i.level === 'danger') ? 'danger' : 'warning';
    el.className = `alert alert-${level} d-flex align-items-start gap-2 mb-3`;
    el.innerHTML = `<div class="flex-grow-1">${issues.map(i => `<div>${esc(i.text)}</div>`).join('')}</div>
      <a href="#overview" class="alert-link small text-nowrap">查看详情</a>`;
  }

  function renderOverviewCards(data) {
    const health = data.health || {};
    const tokens = data.tokens || {};
    const egress = data.egress || {};
    const channels = Object.entries(egress.channels || {})
      .filter(([, v]) => v)
      .map(([k]) => ({ search: '搜索', api: '正文', browser: '浏览器' }[k] || k))
      .join(' / ') || '-';
    const cards = [
      {
        label: '服务状态',
        value: statusBadge(health.status),
        sub: `SearXNG ${health.searxng_available ? '可用' : '不可用'}`,
      },
      {
        label: '版本',
        value: esc(data.version || '-'),
        sub: `出口路由：${esc(routeLabel(data.network_route || health.network_route))}`,
      },
      {
        label: '运行时间',
        value: esc(fmtDuration(data.uptime_seconds)),
        sub: `Token 鉴权：${data.auth_required ? '已启用' : '未启用'}`,
      },
      {
        label: 'API Token',
        value: `${esc(tokens.enabled ?? 0)} 个启用`,
        sub: `共 ${esc(tokens.total ?? 0)} 个，禁用 ${esc(tokens.disabled ?? 0)} 个`,
      },
      {
        label: '出站代理',
        value: egress.enabled ? '已启用' : '直连',
        sub: egress.enabled ? `${egress.proxy_url || '-'}｜${channels}` : '总开关关闭',
      },
    ];
    $('overview-cards').innerHTML = cards.map((c, i) => `
      <div class="${i === cards.length - 1 ? 'col-12' : 'col-6'} col-lg">
        <div class="card stat-card h-100"><div class="card-body p-3">
          <div class="stat-label">${esc(c.label)}</div>
          <div class="stat-value">${c.value}</div>
          <div class="stat-sub">${esc(c.sub)}</div>
        </div></div>
      </div>`).join('');
  }

  function healthRow(label, html) {
    return `<div class="health-row"><span>${esc(label)}</span><span class="text-end">${html}</span></div>`;
  }

  function renderOverviewHealth(data) {
    const h = data.health || {};
    const rows = [];
    rows.push(healthRow('整体状态', statusBadge(h.status)));
    rows.push(healthRow('SearXNG', badge(h.searxng_available, '可用', '不可用')));
    rows.push(healthRow('搜索可用', badge(h.search_available, '可用', '不可用')));
    const up = String(h.upstream_status || '').toLowerCase();
    rows.push(healthRow('上游状态', up === 'ok' || up === 'healthy'
      ? '<span class="badge text-bg-success">正常</span>'
      : `<span class="badge text-bg-warning">${esc(h.upstream_status || '未知')}</span>`));
    const errs = Array.isArray(h.upstream_errors) ? h.upstream_errors : [];
    if (errs.length) rows.push(healthRow('上游错误', `<span class="text-danger">${esc(errs.join('；'))}</span>`));
    const unres = Array.isArray(h.unresponsive_engines) ? h.unresponsive_engines : [];
    if (unres.length) rows.push(healthRow('未响应引擎', `<span>${esc(unres.join(', '))}</span>`));
    rows.push(healthRow('出口路由', esc(routeLabel(data.network_route || h.network_route))));
    if (h.error) rows.push(healthRow('错误', `<span class="text-danger">${esc(h.error)}</span>`));
    $('overview-health').innerHTML = rows.join('');
  }

  function renderOverviewProxy(egress) {
    if (egress.error) {
      $('overview-proxy').innerHTML = `<div class="text-danger">读取失败：${esc(egress.error)}</div>`;
      return;
    }
    if (egress.read_error) {
      $('overview-proxy').innerHTML = `<div class="text-danger">读取失败：${esc(egress.read_error)}</div>`;
      return;
    }
    const ch = egress.channels || {};
    const chan = [['search', '搜索'], ['api', '正文抓取'], ['browser', '浏览器']]
      .map(([k, label]) => `<span class="badge ${ch[k] ? 'text-bg-primary' : 'text-bg-light border text-secondary'} me-1">${label}</span>`)
      .join('');
    const rows = [
      healthRow('总开关', egress.enabled ? '<span class="badge text-bg-success">已启用</span>' : '<span class="badge text-bg-secondary">直连</span>'),
      healthRow('上游地址', `<span class="mono">${esc(egress.proxy_url || '-')}</span>`),
      healthRow('启用通道', chan || '-'),
      healthRow('NO_PROXY', `<span class="mono">${esc(egress.no_proxy || '-')}</span>`),
      healthRow('最近修改', esc(fmtTime(egress.updated_at))),
    ];
    $('overview-proxy').innerHTML = rows.join('');
  }

  // ---------------------------------------------------------------- tokens
  async function loadTokens() {
    try {
      const data = await api('/tokens');
      const tokens = data.tokens || [];
      if (!tokens.length) {
        $('token-table-wrap').innerHTML = '<div class="card-body text-secondary small">还没有 API Token。创建后可用于其他 Agent 通过 Bearer Token 调用。</div>';
        return;
      }
      $('token-table-wrap').innerHTML = `<div class="table-responsive"><table class="table table-hover align-middle mb-0">
        <thead><tr><th>名称</th><th class="d-none d-md-table-cell">前缀</th><th>状态</th><th>调用次数</th><th class="d-none d-lg-table-cell">最近使用</th><th class="d-none d-xl-table-cell">创建时间</th><th class="text-end">操作</th></tr></thead>
        <tbody>${tokens.map(t => `
          <tr>
            <td><span class="fw-medium">${esc(t.name)}</span>${t.token_origin === 'legacy_env' ? ' <span class="badge text-bg-secondary">旧环境 Token</span>' : ''}</td>
            <td class="mono small d-none d-md-table-cell">${esc(t.token_prefix)}…</td>
            <td>${t.enabled ? '<span class="badge text-bg-success">启用</span>' : '<span class="badge text-bg-warning">已禁用</span>'}</td>
            <td>${esc(t.usage_count ?? 0)}</td>
            <td class="small d-none d-lg-table-cell">${fmtTime(t.last_used_at)}</td>
            <td class="small d-none d-xl-table-cell">${fmtTime(t.created_at)}</td>
            <td class="text-end">
              <div class="d-inline-flex flex-wrap gap-1 justify-content-end">
                <button class="btn btn-sm btn-outline-secondary" type="button" onclick="toggleToken(${t.id}, ${t.enabled ? 'false' : 'true'})">${t.enabled ? '禁用' : '启用'}</button>
                <button class="btn btn-sm btn-outline-secondary" type="button" data-name="${esc(t.name)}" onclick="renameToken(${t.id}, this.dataset.name)">重命名</button>
                <button class="btn btn-sm btn-outline-secondary" type="button" onclick="rotateToken(${t.id})">轮换</button>
                <button class="btn btn-sm btn-outline-danger" type="button" onclick="revokeToken(${t.id})">删除</button>
              </div>
            </td>
          </tr>`).join('')}</tbody></table></div>`;
    } catch (err) {
      $('token-table-wrap').innerHTML = `<div class="card-body text-danger small">加载失败：${esc(err.message)}</div>`;
    }
  }

  function showNewToken(title, token) {
    const box = $('new-token-box');
    box.classList.remove('d-none');
    box.innerHTML = `<strong>${esc(title)}</strong><div class="token-line"><code id="new-token-value"></code><button class="btn btn-sm btn-outline-success" type="button" onclick="copyElement('new-token-value')">复制</button></div><div class="small text-secondary mt-2">请现在复制保存，此完整 Token 不会再次显示。</div>`;
    $('new-token-value').textContent = token;
  }

  async function createToken() {
    const input = $('token-name');
    const name = input.value.trim() || 'API token';
    try {
      const data = await api('/tokens', { method: 'POST', body: { name } });
      input.value = '';
      showNewToken(`已创建：${data.name}`, data.token);
      await loadTokens();
      toast(`Token「${data.name}」已创建`);
    } catch (err) { toast('创建失败：' + err.message, 'danger'); }
  }
  async function toggleToken(id, enabled) {
    try {
      await api(`/tokens/${id}`, { method: 'PATCH', body: { enabled } });
      await loadTokens();
      toast(enabled ? 'Token 已启用' : 'Token 已禁用');
    } catch (err) { toast('操作失败：' + err.message, 'danger'); }
  }
  async function renameToken(id, oldName) {
    const name = await promptDialog({ title: '重命名 Token', value: oldName, okText: '保存' });
    if (!name || !name.trim()) return;
    try {
      await api(`/tokens/${id}`, { method: 'PATCH', body: { name: name.trim() } });
      await loadTokens();
      toast('Token 已重命名');
    } catch (err) { toast('重命名失败：' + err.message, 'danger'); }
  }
  async function rotateToken(id) {
    const ok = await confirmDialog({ title: '轮换 Token', message: '轮换后旧 Token 立即失效，确定继续？', okText: '轮换', okClass: 'btn-primary' });
    if (!ok) return;
    try {
      const data = await api(`/tokens/${id}/rotate`, { method: 'POST' });
      showNewToken(`已轮换：${data.name}`, data.token);
      await loadTokens();
      toast('Token 已轮换，请保存新 Token');
    } catch (err) { toast('轮换失败：' + err.message, 'danger'); }
  }
  async function revokeToken(id) {
    const ok = await confirmDialog({ title: '删除 Token', message: '删除后该 Token 立即失效，确定继续？', okText: '删除' });
    if (!ok) return;
    try {
      await api(`/tokens/${id}`, { method: 'DELETE' });
      await loadTokens();
      toast('Token 已删除');
    } catch (err) { toast('删除失败：' + err.message, 'danger'); }
  }

  // --------------------------------------------------------------- engines
  async function loadEngines() {
    try {
      const data = await api('/engines');
      state.engines = data;
      const categorySelect = $('engine-category');
      const current = categorySelect.value;
      const categories = new Set();
      (data.engines || []).forEach(e => (e.categories || []).forEach(c => categories.add(c)));
      categorySelect.innerHTML = '<option value="">全部分类</option>' + Array.from(categories).sort().map(c => `<option value="${esc(c)}">${esc(c)}</option>`).join('');
      if (Array.from(categories).includes(current)) categorySelect.value = current;
      state.enginePage = 1;
      renderEngineSummary();
      renderEngineTable();
    } catch (err) {
      $('engine-table-wrap').className = 'p-4 text-danger';
      $('engine-table-wrap').textContent = `加载失败：${err.message}`;
      $('engine-summary').innerHTML = '';
      $('engine-pagination').innerHTML = '';
    }
  }

  function renderEngineSummary() {
    if (!state.engines) return;
    const s = state.engines.summary || {};
    const active = $('engine-status').value;
    const chips = [
      { key: 'all', label: `全部 ${s.total ?? 0}` },
      { key: 'enabled', label: `已启用 ${s.enabled ?? 0}` },
      { key: 'agent_disabled', label: `已禁用 ${s.disabled_for_agentsearch ?? 0}` },
      { key: 'searxng_disabled', label: `原生未启用 ${s.disabled_in_searxng ?? 0}` },
    ];
    $('engine-summary').innerHTML = chips.map(c => `
      <button type="button" class="btn btn-sm ${active === c.key ? 'btn-primary' : 'btn-outline-secondary'}"
        onclick="setEngineStatusFilter('${c.key}')">${esc(c.label)}</button>`).join('');
  }

  function filteredEngines() {
    const keyword = ($('engine-filter').value || '').trim().toLowerCase();
    const category = $('engine-category').value;
    const status = $('engine-status').value;
    return (state.engines?.engines || []).filter(e => {
      if (category && !(e.categories || []).includes(category)) return false;
      if (status === 'enabled' && !e.agentsearch_enabled) return false;
      if (status === 'agent_disabled' && !(e.configurable && !e.agentsearch_enabled)) return false;
      if (status === 'searxng_disabled' && e.enabled) return false;
      if (keyword) {
        const hay = `${e.name || ''} ${e.shortcut || ''} ${(e.categories || []).join(' ')}`.toLowerCase();
        if (!hay.includes(keyword)) return false;
      }
      return true;
    });
  }

  function renderEngineTable() {
    if (!state.engines) return;
    const wrap = $('engine-table-wrap');
    const rows = filteredEngines();
    const total = rows.length;
    const pageSize = state.enginePageSize;
    const pages = Math.max(1, Math.ceil(total / pageSize));
    state.enginePage = Math.min(Math.max(1, state.enginePage), pages);
    const start = (state.enginePage - 1) * pageSize;
    const pageRows = rows.slice(start, start + pageSize);
    if (!total) {
      wrap.className = 'engine-table-wrap p-4 text-center text-secondary';
      wrap.innerHTML = '没有匹配的搜索引擎，试试调整筛选条件。';
    } else {
      wrap.className = 'table-responsive engine-table-wrap';
      wrap.innerHTML = `<table class="table table-hover align-middle mb-0 engine-table">
        <thead><tr><th>引擎</th><th class="d-none d-md-table-cell">快捷键</th><th class="d-none d-lg-table-cell">分类</th><th>SearXNG</th><th>AgentSearch 启用</th></tr></thead>
        <tbody>${pageRows.map(e => `
          <tr>
            <td>
              <div class="fw-medium">${esc(e.name)}</div>
              <div class="small text-secondary d-md-none">${esc(e.shortcut || '')}${(e.categories || []).length ? ' · ' + esc(e.categories.join(', ')) : ''}</div>
            </td>
            <td class="mono small d-none d-md-table-cell">${esc(e.shortcut || '-')}</td>
            <td class="small text-secondary d-none d-lg-table-cell">${esc((e.categories || []).join(', ') || '-')}</td>
            <td>${e.enabled ? '<span class="badge bg-success-subtle text-success-emphasis">已启用</span>' : '<span class="badge text-bg-secondary">原生未启用</span>'}</td>
            <td>${e.configurable
              ? `<div class="form-check form-switch mb-0"><input class="form-check-input" type="checkbox" role="switch" aria-label="AgentSearch 启用 ${esc(e.name)}" data-engine="${esc(e.name)}" ${e.agentsearch_enabled ? 'checked' : ''} onchange="setEnginePreference(this.dataset.engine, this.checked, this)"></div>`
              : '<span class="small text-secondary">需先在 SearXNG 原生配置启用</span>'}</td>
          </tr>`).join('')}</tbody></table>`;
    }
    renderEnginePagination(total, pages);
  }

  function renderEnginePagination(total, pages) {
    const sizes = [20, 50, 100].map(s => `<option value="${s}" ${s === state.enginePageSize ? 'selected' : ''}>每页 ${s}</option>`).join('');
    $('engine-pagination').innerHTML = `
      <div class="small text-secondary">第 ${state.enginePage} / ${pages} 页 · 共 ${total} 个匹配</div>
      <div class="d-flex align-items-center gap-2 flex-wrap">
        <select class="form-select form-select-sm w-auto" aria-label="每页数量" onchange="setEnginePageSize(Number(this.value))">${sizes}</select>
        <nav aria-label="搜索引擎分页">
          <ul class="pagination pagination-sm mb-0">
            <li class="page-item ${state.enginePage <= 1 ? 'disabled' : ''}"><button class="page-link" type="button" onclick="goEnginePage(${state.enginePage - 1})">上一页</button></li>
            <li class="page-item disabled"><span class="page-link">${state.enginePage} / ${pages}</span></li>
            <li class="page-item ${state.enginePage >= pages ? 'disabled' : ''}"><button class="page-link" type="button" onclick="goEnginePage(${state.enginePage + 1})">下一页</button></li>
          </ul>
        </nav>
      </div>`;
  }

  function goEnginePage(page) {
    state.enginePage = page;
    renderEngineTable();
  }
  function setEnginePageSize(size) {
    state.enginePageSize = [20, 50, 100].includes(Number(size)) ? Number(size) : 20;
    state.enginePage = 1;
    renderEngineTable();
  }
  function setEngineStatusFilter(status) {
    $('engine-status').value = status;
    state.enginePage = 1;
    renderEngineSummary();
    renderEngineTable();
  }
  function onEngineFilterChange() {
    state.enginePage = 1;
    renderEngineTable();
  }

  async function setEnginePreference(name, enabled, checkbox) {
    try {
      const data = await api('/engines', { method: 'PUT', body: { engines: { [name]: enabled } } });
      state.engines = data;
      renderEngineSummary();
      renderEngineTable();
      toast(`「${name}」已${enabled ? '启用' : '禁用'}`);
    } catch (err) {
      checkbox.checked = !enabled;
      toast('保存失败：' + err.message, 'danger');
    }
  }

  async function resetEngines() {
    const ok = await confirmDialog({
      title: '恢复默认引擎设置',
      message: '确定恢复为默认：让 AgentSearch 使用 SearXNG 当前启用的全部引擎？',
      okText: '恢复默认',
    });
    if (!ok) return;
    try {
      const data = await api('/engines/reset', { method: 'POST' });
      state.engines = data;
      state.enginePage = 1;
      renderEngineSummary();
      renderEngineTable();
      toast('引擎设置已恢复默认');
    } catch (err) { toast('重置失败：' + err.message, 'danger'); }
  }

  // ----------------------------------------------------------- search/read
  async function runSearch() {
    const status = $('search-status'); const box = $('search-result'); const btn = $('search-btn');
    const payload = {
      q: $('search-q').value.trim(),
      count: Math.min(50, Math.max(1, Number($('search-count').value) || 5)),
      mode: $('search-mode').value || null,
      engines: $('search-engines').value.trim() || null,
      domain: $('search-domain').value.trim() || null,
      exclude_domains: $('search-exclude').value.trim() || null,
      fetch: $('search-fetch').checked,
    };
    if (!payload.q) { status.textContent = '请输入查询词'; return; }
    status.textContent = '搜索中...'; box.innerHTML = ''; btn.disabled = true;
    try {
      const data = await api('/search-test', { method: 'POST', body: payload });
      status.textContent = `完成：${data.results?.length || 0} 条结果，${Math.round(data.meta?.response_time_ms || 0)} ms`;
      const items = (data.results || []).map(item => {
        const url = safeUrl(item.url);
        return `<div class="result-item">
          <div class="result-title">${esc(item.title || '(无标题)')}</div>
          ${url ? `<a class="result-url" href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(item.url)}</a>` : `<div class="result-url">${esc(item.url || '')}</div>`}
          <div class="result-snippet">${esc(item.snippet || item.content || '')}</div>
          <div class="result-meta">${esc((item.engines || []).join(', '))}${item.score !== undefined ? ` · score ${esc(item.score)}` : ''}</div>
        </div>`;
      }).join('');
      box.innerHTML = `<div class="card mb-3"><div class="card-body"><h2 class="h6 mb-3">结果</h2>${items || '<div class="text-secondary">没有结果</div>'}</div></div>
        <div class="card"><div class="card-body"><h2 class="h6 mb-3">元数据</h2><pre class="code-view">${esc(pretty(data.meta || {}))}</pre></div></div>`;
    } catch (err) {
      status.textContent = '失败';
      box.innerHTML = `<div class="alert alert-danger">${esc(err.message)}</div>`;
    } finally {
      btn.disabled = false;
    }
  }

  async function runRead() {
    const status = $('read-status'); const box = $('read-result'); const btn = $('read-btn');
    const payload = {
      url: $('read-url').value.trim(),
      max_chars: $('read-max-chars').value ? Number($('read-max-chars').value) : null,
      skip_cache: $('read-skip-cache').checked,
    };
    if (!payload.url) { status.textContent = '请输入 URL'; return; }
    status.textContent = '读取中...'; box.innerHTML = ''; btn.disabled = true;
    try {
      const data = await api('/read-test', { method: 'POST', body: payload });
      status.textContent = data.success ? `成功：${data.chars || 0} 字符，策略 ${data.strategy || '-'}` : '读取失败';
      box.innerHTML = `<div class="card mb-3"><div class="card-body"><h2 class="h6 mb-3">提取信息</h2><pre class="code-view">${esc(pretty({ success: data.success, strategy: data.strategy, chars: data.chars, fetched_url: data.fetched_url, error: data.error, trust: data.trust }))}</pre></div></div>
        <div class="card"><div class="card-body"><h2 class="h6 mb-3">正文内容</h2><pre class="code-view">${esc(data.content || '')}</pre></div></div>`;
    } catch (err) {
      status.textContent = '失败';
      box.innerHTML = `<div class="alert alert-danger">${esc(err.message)}</div>`;
    } finally {
      btn.disabled = false;
    }
  }

  // ------------------------------------------------------------------ proxy
  function updateProxyToggleState() {
    const on = $('proxy-enabled').checked;
    ['proxy-ch-search', 'proxy-ch-api', 'proxy-ch-browser'].forEach(id => {
      $(id).disabled = !on;
      $(id).closest('.form-check').classList.toggle('opacity-50', !on);
    });
  }

  async function loadProxy() {
    try {
      const cfg = await api('/proxy');
      state.proxy = cfg;
      $('proxy-enabled').checked = !!cfg.enabled;
      $('proxy-url').value = cfg.proxy_url || '';
      $('proxy-username').value = cfg.username || '';
      $('proxy-password').value = '';
      $('proxy-password').placeholder = cfg.password_set ? '已设置，留空保持不变' : '未设置';
      $('proxy-no-proxy').value = cfg.no_proxy || '';
      $('proxy-ch-search').checked = !!(cfg.channels || {}).search;
      $('proxy-ch-api').checked = !!(cfg.channels || {}).api;
      $('proxy-ch-browser').checked = !!(cfg.channels || {}).browser;
      $('proxy-status').textContent = cfg.updated_at ? `最近修改：${fmtTime(cfg.updated_at)}` : '';
      updateProxyToggleState();
    } catch (err) { $('proxy-status').textContent = `读取失败：${err.message}`; }
  }

  async function saveProxy() {
    const payload = {
      enabled: $('proxy-enabled').checked,
      proxy_url: $('proxy-url').value.trim(),
      username: $('proxy-username').value.trim(),
      no_proxy: $('proxy-no-proxy').value.trim(),
      channels: {
        search: $('proxy-ch-search').checked,
        api: $('proxy-ch-api').checked,
        browser: $('proxy-ch-browser').checked,
      },
    };
    const password = $('proxy-password').value;
    if (password) payload.password = password;
    try {
      const cfg = await api('/proxy', { method: 'PUT', body: payload });
      state.proxy = cfg;
      $('proxy-password').value = '';
      await loadProxy();
      toast('代理配置已保存，下一连接生效');
    } catch (err) { toast('保存失败：' + err.message, 'danger'); }
  }

  async function clearProxyPassword() {
    const ok = await confirmDialog({ title: '清除代理密码', message: '确定清除已保存的代理密码？', okText: '清除' });
    if (!ok) return;
    try {
      await api('/proxy', { method: 'PUT', body: { clear_password: true } });
      await loadProxy();
      toast('代理密码已清除');
    } catch (err) { toast('操作失败：' + err.message, 'danger'); }
  }

  async function testProxy() {
    const out = $('proxy-test-result'); const btn = $('proxy-test-btn');
    out.textContent = '测试中...'; btn.disabled = true;
    try {
      const data = await api('/proxy/test', { method: 'POST', body: {
        channel: $('proxy-test-channel').value, url: $('proxy-test-url').value.trim(),
      }});
      out.textContent = pretty(data);
      const ok = data && (data.ok ?? data.success ?? true);
      toast(ok ? '测试完成：通过' : '测试完成：未通过', ok ? 'success' : 'warning');
    } catch (err) {
      out.textContent = `测试失败：${err.message}`;
      toast('测试失败：' + err.message, 'danger');
    } finally {
      btn.disabled = false;
    }
  }

  // ------------------------------------------------------------------ guide
  function renderGuide() {
    const origin = window.location.origin;
    const insecureFlag = window.location.protocol === 'http:' ? ',\n        "--allow-insecure-http"' : '';
    const curl = `curl -sS '${origin}/search?q=OpenClaw&count=5' \\\n  -H 'Authorization: Bearer <TOKEN>'`;
    const read = `curl -sS '${origin}/read?url=https%3A%2F%2Fexample.com' \\\n  -H 'Authorization: Bearer <TOKEN>'`;
    // MCP equivalent: search tool arguments {"query": "小米汽车", "engines": "baidu-direct,quark"}
    const customEngine = `curl -sS -G '${origin}/search' --data-urlencode 'q=小米汽车' --data-urlencode 'engines=bing,baidu-direct' \\\n  -H 'Authorization: Bearer <TOKEN>'`;
    const mcpHttp = `{
  "mcp": {
    "servers": {
      "agent-search": {
        "url": "${origin}/mcp",
        "transport": "streamable-http",
        "headers": {
          "Authorization": "Bearer <TOKEN>"
        }
      }
    }
  }
}`;
    const mcp = `{
  "mcpServers": {
    "agent-search": {
      "command": "/path/to/agent-search-mcp",
      "args": [
        "--base-url",
        "${origin}"${insecureFlag}
      ],
      "env": {
        "AGENT_SEARCH_TOKEN": "<TOKEN>"
      }
    }
  }
}`;
    const openclaw = `openclaw mcp add agent-search \\
  --command /path/to/agent-search-mcp \\
  --arg=--base-url --arg=${origin}${window.location.protocol === 'http:' ? ' --arg=--allow-insecure-http' : ''}`;
    $('guide-content').innerHTML = `
      <div class="card guide-section"><div class="card-body"><h2>1. 基本调用</h2><p>基地址：<span class="mono">${esc(origin)}</span>。所有业务接口都要求 Bearer Token；<span class="mono">/health</span>、<span class="mono">/live</span>、<span class="mono">/ready</span> 免认证。</p>
        <div class="copy-wrap"><button class="btn btn-sm btn-outline-light copy-btn" type="button" onclick="copyElement('guide-code-1')">复制</button><pre class="code-block" id="guide-code-1">${esc(curl)}</pre></div></div></div>
      <div class="card guide-section"><div class="card-body"><h2>2. 读取正文</h2><p>抓取网页正文时会依次尝试多种提取策略。</p>
        <div class="copy-wrap"><button class="btn btn-sm btn-outline-light copy-btn" type="button" onclick="copyElement('guide-code-2')">复制</button><pre class="code-block" id="guide-code-2">${esc(read)}</pre></div></div></div>
      <div class="card guide-section"><div class="card-body"><h2>3. MCP 接入 — 远程 HTTP（推荐）</h2><p>不需要在本地安装任何包：地址 <span class="mono">${esc(origin)}/mcp</span>，传输 <span class="mono">streamable-http</span>，请求头 <span class="mono">Authorization: Bearer &lt;TOKEN&gt;</span>。与 API 共用同一套 Token，启用/禁用/轮换 Token 立即生效。下面是 OpenClaw 的配置片段（其他支持 Streamable HTTP 的客户端填 URL + Header 即可）。</p>
        <div class="copy-wrap"><button class="btn btn-sm btn-outline-light copy-btn" type="button" onclick="copyElement('guide-code-3')">复制</button><pre class="code-block" id="guide-code-3">${esc(mcpHttp)}</pre></div></div></div>
      <div class="card guide-section"><div class="card-body"><h2>4. MCP 接入 — 本地 stdio（可选）</h2><p>仅用于不支持远程 HTTP MCP 的旧客户端：需要在本机安装 <span class="mono">agent-search-mcp</span>（<span class="mono">pip install "git+https://github.com/yeweimei/agent-search.git#subdirectory=mcp-server"</span>）。Token 建议通过环境变量传入，不要写进命令行参数；如果服务地址是 HTTPS，去掉 <span class="mono">--allow-insecure-http</span>。</p>
        <div class="copy-wrap"><button class="btn btn-sm btn-outline-light copy-btn" type="button" onclick="copyElement('guide-code-4')">复制</button><pre class="code-block" id="guide-code-4">${esc(mcp)}</pre></div></div></div>
      <div class="card guide-section"><div class="card-body"><h2>5. OpenClaw 注册示例（stdio 版）</h2><p>当前实例已注册为 <span class="mono">agent-search</span>；在另一台机器上使用时请替换 MCP 可执行文件路径。</p>
        <div class="copy-wrap"><button class="btn btn-sm btn-outline-light copy-btn" type="button" onclick="copyElement('guide-code-5')">复制</button><pre class="code-block" id="guide-code-5">${esc(openclaw)}</pre></div></div></div>
      <div class="card guide-section"><div class="card-body"><h2>6. 可用 MCP 工具</h2><p>接入后可用的主要工具：</p><pre class="code-view">search / search_strategy / search_extract / deep_search / policy_search / source_search / source_institutions / read_url / browser_fetch / read_batch / news / search_jobs / health / engines / providers_health / providers_stats</pre></div></div>
      <div class="card guide-section"><div class="card-body"><h2>7. 可选补充引擎（baidu-direct / quark）</h2><p>这两个内置引擎默认<strong>不参与默认搜索</strong>（即使面板中为启用状态），避免它们的风控或渲染耗时拖慢常规查询。需要时在 <span class="mono">engines</span> 参数里显式指定（可单独用，也可与 bing 等引擎混用）：<span class="mono">baidu-direct</span> 为百度直连（内置 Cookie 预热、请求限频与验证码熔断冷却，默认不依赖代理）；<span class="mono">quark</span> 为夸克搜索（通过浏览器 worker 渲染，单次约数秒）。MCP 的 <span class="mono">search</span> 工具对应参数为 <span class="mono">{"query": "小米汽车", "engines": "baidu-direct"}</span>。</p>
        <div class="copy-wrap"><button class="btn btn-sm btn-outline-light copy-btn" type="button" onclick="copyElement('guide-code-7')">复制</button><pre class="code-block" id="guide-code-7">${esc(customEngine)}</pre></div></div></div>`;
  }

  async function copyElement(id) {
    const el = $(id); if (!el) return;
    const text = el.textContent || '';
    try { await navigator.clipboard.writeText(text); }
    catch (_) {
      const area = document.createElement('textarea'); area.value = text; document.body.appendChild(area); area.select();
      try { document.execCommand('copy'); } catch (__) { /* ignore */ }
      area.remove();
    }
    toast('已复制到剪贴板');
  }

  // ---------------------------------------------------------- searxng native
  function sxStatus(message, kind = 'info') {
    const el = $('sx-action-status');
    if (!message) { el.className = 'alert d-none small mb-3'; el.textContent = ''; return; }
    const cls = kind === 'danger' ? 'alert-danger' : kind === 'success' ? 'alert-success' : 'alert-info';
    el.className = `alert ${cls} small mb-3`;
    el.textContent = message;
  }

  function sxDirtyCount() { return Object.keys(state.sxDirty || {}).length; }

  function setSxBusy(busy) {
    state.sxBusy = busy;
    ['sx-global-save', 'sx-raw-save'].forEach(id => { if ($(id)) $(id).disabled = busy; });
    if ($('sx-engines-save')) $('sx-engines-save').disabled = busy || !sxDirtyCount();
    if ($('sx-engines-cancel')) $('sx-engines-cancel').disabled = busy || !sxDirtyCount();
  }

  function applySxSettings(settings, engineList) {
    state.sx = settings;
    state.sxEngines = engineList;
    state.sxDirty = {};
    state.sxEnginePage = 1;
    const g = settings.global || {};
    $('sx-instance-name').value = g.instance_name ?? '';
    $('sx-safe-search').value = String(g.safe_search ?? 0);
    $('sx-autocomplete').value = g.autocomplete ?? '';
    $('sx-default-lang').value = g.default_lang ?? '';
    $('sx-max-page').value = g.max_page ?? '';
    $('sx-request-timeout').value = g.request_timeout ?? '';
    $('sx-max-request-timeout').value = g.max_request_timeout ?? '';
    $('sx-limiter').checked = !!g.limiter;
    $('sx-image-proxy').checked = !!g.image_proxy;
    $('sx-raw').value = settings.raw || '';
    renderSxEngineTable();
  }

  async function loadSearxngPage() {
    setSxBusy(true);
    sxStatus('正在读取 SearXNG 配置…');
    try {
      const [settings, engines] = await Promise.all([api('/searxng/settings'), api('/engines')]);
      applySxSettings(settings, engines.engines || []);
      sxStatus('');
    } catch (err) {
      sxStatus(`读取失败：${err.message}`, 'danger');
    } finally {
      setSxBusy(false);
    }
    await loadSearxngBackups();
  }

  async function loadSearxngSettings() {
    setSxBusy(true);
    sxStatus('正在重新读取 SearXNG 配置…');
    try {
      const [settings, engines] = await Promise.all([api('/searxng/settings'), api('/engines')]);
      applySxSettings(settings, engines.engines || []);
      sxStatus('');
    } catch (err) {
      sxStatus(`读取失败：${err.message}`, 'danger');
    } finally {
      setSxBusy(false);
    }
  }

  async function refreshSxAfterApply(silent = false) {
    try {
      const [settings, engines, backups] = await Promise.all([
        api('/searxng/settings'), api('/engines'), api('/searxng/backups'),
      ]);
      applySxSettings(settings, engines.engines || []);
      renderSxBackups(backups);
    } catch (err) {
      if (!silent) toast('刷新配置失败：' + err.message, 'danger');
    }
  }

  async function saveSearxngGlobal() {
    const num = id => { const v = $(id).value.trim(); return v === '' ? null : Number(v); };
    const payload = {
      instance_name: $('sx-instance-name').value.trim() || null,
      safe_search: Number($('sx-safe-search').value),
      autocomplete: $('sx-autocomplete').value.trim(),
      default_lang: $('sx-default-lang').value.trim(),
      max_page: num('sx-max-page'),
      request_timeout: num('sx-request-timeout'),
      max_request_timeout: num('sx-max-request-timeout'),
      limiter: $('sx-limiter').checked,
      image_proxy: $('sx-image-proxy').checked,
    };
    if (!payload.default_lang) { sxStatus('默认语言不能为空', 'danger'); return; }
    const ok = await confirmDialog({
      title: '保存全局参数',
      message: '将写入 settings.yml 并重启 SearXNG（约 10–30 秒，期间搜索可能短暂不可用）。失败会自动回滚，确定继续？',
      okText: '保存并重启',
      okClass: 'btn-primary',
    });
    if (!ok) return;
    setSxBusy(true);
    sxStatus('正在写入配置并重启 SearXNG，等待健康检查…');
    try {
      await api('/searxng/global', { method: 'PUT', body: payload });
      toast('全局参数已保存，SearXNG 已重启并通过健康检查');
      sxStatus('全局参数已保存，SearXNG 已重启并通过健康检查', 'success');
      await refreshSxAfterApply();
    } catch (err) {
      sxStatus(err.message, 'danger');
      toast('保存失败，详情见页面提示', 'danger');
      await refreshSxAfterApply(true);
    } finally {
      setSxBusy(false);
    }
  }

  function sxOverrideMap() {
    const map = new Map();
    (state.sx?.engines || []).forEach(e => map.set(e.name, e));
    return map;
  }

  function sxToggleNative(name, checked, el) {
    if (state.sxBusy) { if (el) el.checked = !checked; return; }
    const cur = state.sxDirty[name];
    if (cur === null) { if (el) el.checked = !checked; return; }
    const entry = (cur && typeof cur === 'object') ? cur : {};
    entry.disabled = !checked;
    state.sxDirty[name] = entry;
    renderSxEngineTable();
  }

  function sxNumberChanged(name, key, el) {
    if (state.sxBusy) return;
    const cur = state.sxDirty[name];
    if (cur === null) return;
    const raw = el.value.trim();
    const entry = (cur && typeof cur === 'object') ? cur : {};
    if (raw === '') {
      entry[key] = null;
    } else {
      const value = Number(raw);
      const max = key === 'weight' ? 100 : 120;
      if (!Number.isFinite(value) || value < 0 || value > max || (key === 'timeout' && value <= 0)) {
        toast(key === 'weight' ? '权重必须是 0–100 的数字' : '超时必须是 0–120 秒之间的数字', 'danger');
        renderSxEngineTable();
        return;
      }
      entry[key] = value;
    }
    state.sxDirty[name] = entry;
    renderSxEngineTable();
  }

  function sxClearOverride(name) {
    if (state.sxBusy) return;
    state.sxDirty[name] = null;
    renderSxEngineTable();
  }

  function sxUndoRemove(name) {
    if (state.sxBusy) return;
    delete state.sxDirty[name];
    renderSxEngineTable();
  }

  function sxGoPage(page) {
    state.sxEnginePage = page;
    renderSxEngineTable();
  }

  function resetSxDirty() {
    state.sxDirty = {};
    renderSxEngineTable();
    toast('已放弃未保存的引擎修改', 'secondary');
  }

  function renderSxEngineTable() {
    if (!state.sx) return;
    const wrap = $('sx-engine-table-wrap');
    const engines = state.sxEngines || [];
    const overrides = sxOverrideMap();
    const keyword = ($('sx-engine-filter').value || '').trim().toLowerCase();
    const status = $('sx-engine-status').value;
    const rows = engines.filter(e => {
      if (status === 'enabled' && !e.enabled) return false;
      if (status === 'disabled' && e.enabled) return false;
      if (status === 'overridden' && !overrides.has(e.name)) return false;
      if (keyword) {
        const hay = `${e.name || ''} ${e.shortcut || ''} ${(e.categories || []).join(' ')}`.toLowerCase();
        if (!hay.includes(keyword)) return false;
      }
      return true;
    });
    const pageSize = 20;
    const pages = Math.max(1, Math.ceil(rows.length / pageSize));
    state.sxEnginePage = Math.min(Math.max(1, state.sxEnginePage), pages);
    const pageRows = rows.slice((state.sxEnginePage - 1) * pageSize, state.sxEnginePage * pageSize);
    if (!rows.length) {
      wrap.className = 'sx-engine-wrap p-4 text-center text-secondary';
      wrap.textContent = '没有匹配的引擎';
    } else {
      wrap.className = 'table-responsive sx-engine-wrap';
      wrap.innerHTML = `<table class="table table-hover align-middle mb-0">
        <thead><tr><th>引擎</th><th>原生启用</th><th>权重</th><th>超时(秒)</th><th class="d-none d-md-table-cell">覆盖状态</th><th class="text-end">操作</th></tr></thead>
        <tbody>${pageRows.map(e => {
          const ov = overrides.get(e.name);
          const dirty = state.sxDirty[e.name];
          const removed = dirty === null;
          const dObj = dirty && typeof dirty === 'object' ? dirty : {};
          const checked = 'disabled' in dObj ? !dObj.disabled : !!e.enabled;
          const weight = 'weight' in dObj ? (dObj.weight ?? '') : (ov ? (ov.weight ?? '') : '');
          const timeout = 'timeout' in dObj ? (dObj.timeout ?? '') : (ov ? (ov.timeout ?? '') : '');
          const isDirty = dirty !== undefined;
          const disabledAttr = removed ? 'disabled' : '';
          return `<tr class="${isDirty ? 'table-warning' : ''}">
            <td>
              <div class="fw-medium">${esc(e.name)}</div>
              <div class="small text-secondary d-md-none">${esc(e.shortcut || '')}${isDirty ? ' · 待保存' : ''}</div>
            </td>
            <td>
              <div class="form-check form-switch mb-0">
                <input class="form-check-input" type="checkbox" role="switch" aria-label="SearXNG 原生启用 ${esc(e.name)}" ${checked ? 'checked' : ''} ${disabledAttr} data-name="${esc(e.name)}" onchange="sxToggleNative(this.dataset.name, this.checked, this)">
              </div>
            </td>
            <td><input class="form-control form-control-sm sx-num" type="number" min="0" max="100" step="0.1" placeholder="默认" value="${weight === '' ? '' : esc(weight)}" ${disabledAttr} data-name="${esc(e.name)}" onchange="sxNumberChanged(this.dataset.name, 'weight', this)"></td>
            <td><input class="form-control form-control-sm sx-num" type="number" min="0.1" max="120" step="0.1" placeholder="默认" value="${timeout === '' ? '' : esc(timeout)}" ${disabledAttr} data-name="${esc(e.name)}" onchange="sxNumberChanged(this.dataset.name, 'timeout', this)"></td>
            <td class="d-none d-md-table-cell small">${removed ? '<span class="badge text-bg-warning">待移除覆盖</span>' : ov ? '<span class="badge bg-info-subtle text-info-emphasis">已覆盖</span>' : '<span class="text-secondary">默认</span>'}</td>
            <td class="text-end small">
              ${removed
                ? `<button class="btn btn-sm btn-outline-secondary" type="button" data-name="${esc(e.name)}" onclick="sxUndoRemove(this.dataset.name)">撤销移除</button>`
                : ov
                  ? `<button class="btn btn-sm btn-outline-secondary" type="button" data-name="${esc(e.name)}" onclick="sxClearOverride(this.dataset.name)">清除覆盖</button>`
                  : ''}
              ${isDirty && !removed ? ' <span class="badge text-bg-warning">待保存</span>' : ''}
            </td>
          </tr>`;
        }).join('')}</tbody></table>`;
    }
    $('sx-engine-pagination').innerHTML = rows.length ? `
      <div class="small text-secondary">第 ${state.sxEnginePage} / ${pages} 页 · 共 ${rows.length} 个匹配</div>
      <nav aria-label="SearXNG 引擎分页"><ul class="pagination pagination-sm mb-0">
        <li class="page-item ${state.sxEnginePage <= 1 ? 'disabled' : ''}"><button class="page-link" type="button" onclick="sxGoPage(${state.sxEnginePage - 1})">上一页</button></li>
        <li class="page-item disabled"><span class="page-link">${state.sxEnginePage} / ${pages}</span></li>
        <li class="page-item ${state.sxEnginePage >= pages ? 'disabled' : ''}"><button class="page-link" type="button" onclick="sxGoPage(${state.sxEnginePage + 1})">下一页</button></li>
      </ul></nav>` : '';
    const dirtyCount = sxDirtyCount();
    $('sx-engines-status').textContent = dirtyCount
      ? `有 ${dirtyCount} 个引擎有未保存的修改（保存后只重启 SearXNG 一次）。`
      : `共 ${engines.length} 个引擎，settings.yml 中覆盖 ${overrides.size} 个。`;
    setSxBusy(state.sxBusy);
  }

  async function saveSearxngEngines() {
    const changes = {};
    for (const [name, value] of Object.entries(state.sxDirty || {})) {
      if (value === null) { changes[name] = null; continue; }
      if (value && typeof value === 'object') {
        const patch = {};
        for (const k of ['disabled', 'weight', 'timeout']) if (k in value) patch[k] = value[k];
        if (Object.keys(patch).length) changes[name] = patch;
      }
    }
    const count = Object.keys(changes).length;
    if (!count) { toast('没有需要保存的修改', 'secondary'); return; }
    const ok = await confirmDialog({
      title: '保存引擎原生配置',
      message: `将修改 ${count} 个引擎的 SearXNG 原生配置并重启 SearXNG（约 10–30 秒）。失败会自动回滚，确定继续？`,
      okText: '保存并重启',
      okClass: 'btn-primary',
    });
    if (!ok) return;
    setSxBusy(true);
    sxStatus('正在写入引擎配置并重启 SearXNG，等待健康检查…');
    try {
      await api('/searxng/engines', { method: 'PUT', body: { engines: changes } });
      toast('引擎原生配置已保存，SearXNG 已重启并通过健康检查');
      sxStatus('引擎原生配置已保存，SearXNG 已重启并通过健康检查', 'success');
      await refreshSxAfterApply();
    } catch (err) {
      sxStatus(err.message, 'danger');
      toast('保存失败，详情见页面提示', 'danger');
      await refreshSxAfterApply(true);
    } finally {
      setSxBusy(false);
    }
  }

  async function saveSearxngRaw() {
    const raw = $('sx-raw').value;
    if (!raw.trim()) { sxStatus('原始配置不能为空', 'danger'); return; }
    const note = $('sx-raw-note').value.trim() || undefined;
    const ok = await confirmDialog({
      title: '保存原始配置',
      message: '将校验并写回 settings.yml，然后重启 SearXNG。若健康检查不通过会自动回滚，确定继续？',
      okText: '保存并重启',
      okClass: 'btn-primary',
    });
    if (!ok) return;
    setSxBusy(true);
    sxStatus('正在校验并保存原始配置，重启 SearXNG 并等待健康检查…');
    try {
      const body = note ? { yaml: raw, note } : { yaml: raw };
      await api('/searxng/raw', { method: 'PUT', body });
      toast('原始配置已保存，SearXNG 已重启并通过健康检查');
      sxStatus('原始配置已保存，SearXNG 已重启并通过健康检查', 'success');
      $('sx-raw-note').value = '';
      await refreshSxAfterApply();
    } catch (err) {
      sxStatus(err.message, 'danger');
      toast('保存失败，详情见页面提示', 'danger');
      await refreshSxAfterApply(true);
    } finally {
      setSxBusy(false);
    }
  }

  async function loadSearxngBackups() {
    try {
      const data = await api('/searxng/backups');
      renderSxBackups(data);
    } catch (err) {
      $('sx-backups-wrap').textContent = `读取失败：${err.message}`;
      $('sx-history-wrap').textContent = '';
    }
  }

  function describeSxHistory(h) {
    const when = h.ts ? new Date(h.ts).toLocaleString('zh-CN', { hour12: false }) : '-';
    let text;
    if (h.event === 'backup') text = `创建备份${h.note ? '：' + h.note : ''}`;
    else if (h.event === 'apply' && h.ok) text = `应用成功${h.note ? '：' + h.note : ''}`;
    else if (h.event === 'apply') text = `应用失败${h.note ? '：' + h.note : ''}${h.error ? ' — ' + h.error : ''}${h.rolled_back ? '（已自动回滚）' : ''}`;
    else text = `${h.event || '操作'}${h.note ? '：' + h.note : ''}`;
    const cls = h.ok === false ? 'text-danger' : h.event === 'apply' ? 'text-success' : 'text-body';
    return `<div class="d-flex justify-content-between gap-2 border-bottom py-1"><span class="${cls}">${esc(text)}</span><span class="text-nowrap text-secondary">${esc(when)}</span></div>`;
  }

  function renderSxBackups(data) {
    const backups = data.backups || [];
    $('sx-backups-wrap').innerHTML = backups.length
      ? `<div class="table-responsive"><table class="table table-sm align-middle mb-0">
          <thead><tr><th>备份文件</th><th class="d-none d-md-table-cell">大小</th><th>时间</th><th class="text-end">操作</th></tr></thead>
          <tbody>${backups.map(b => `<tr>
            <td class="mono small">${esc(b.name)}</td>
            <td class="d-none d-md-table-cell small">${Math.max(1, Math.ceil((b.size || 0) / 1024))} KB</td>
            <td class="small">${fmtTime(b.created_at)}</td>
            <td class="text-end"><button class="btn btn-sm btn-outline-danger" type="button" data-name="${esc(b.name)}" onclick="rollbackSearxng(this.dataset.name)">回滚</button></td>
          </tr>`).join('')}</tbody></table></div>`
      : '<div class="text-secondary">还没有备份。每次保存前会自动创建，也可以点「立即备份」。</div>';
    const history = (data.history || []).slice().reverse();
    $('sx-history-wrap').innerHTML = history.length ? history.map(describeSxHistory).join('') : '暂无操作记录';
  }

  async function createSearxngBackup() {
    try {
      const data = await api('/searxng/backups', { method: 'POST' });
      toast(`已创建备份：${data.backup}`);
      await loadSearxngBackups();
    } catch (err) {
      toast('备份失败：' + err.message, 'danger');
    }
  }

  async function rollbackSearxng(name) {
    const ok = await confirmDialog({
      title: '回滚 SearXNG 配置',
      message: `将把 settings.yml 恢复为备份 ${name} 并重启 SearXNG，确定继续？`,
      okText: '回滚并重启',
    });
    if (!ok) return;
    setSxBusy(true);
    sxStatus('正在回滚配置并重启 SearXNG，等待健康检查…');
    try {
      await api('/searxng/rollback', { method: 'POST', body: { name } });
      toast('已回滚到所选备份，SearXNG 已重启并通过健康检查');
      sxStatus('已回滚到所选备份，SearXNG 已重启并通过健康检查', 'success');
      await refreshSxAfterApply();
      await loadSearxngBackups();
    } catch (err) {
      sxStatus(err.message, 'danger');
      toast('回滚失败，详情见页面提示', 'danger');
      await refreshSxAfterApply(true);
      await loadSearxngBackups();
    } finally {
      setSxBusy(false);
    }
  }

  // ---------------------------------------------------------------- window
  window.copyElement = copyElement;
  window.toggleToken = toggleToken; window.renameToken = renameToken; window.rotateToken = rotateToken; window.revokeToken = revokeToken;
  window.createToken = createToken;
  window.loadOverview = loadOverview;
  window.changePassword = changePassword;
  window.loadProxy = loadProxy; window.saveProxy = saveProxy; window.clearProxyPassword = clearProxyPassword; window.testProxy = testProxy;
  window.loadEngines = loadEngines; window.setEnginePreference = setEnginePreference; window.resetEngines = resetEngines;
  window.goEnginePage = goEnginePage; window.setEnginePageSize = setEnginePageSize; window.setEngineStatusFilter = setEngineStatusFilter;
  window.loadSearxngPage = loadSearxngPage; window.loadSearxngSettings = loadSearxngSettings;
  window.saveSearxngGlobal = saveSearxngGlobal; window.saveSearxngEngines = saveSearxngEngines; window.resetSxDirty = resetSxDirty;
  window.saveSearxngRaw = saveSearxngRaw; window.createSearxngBackup = createSearxngBackup; window.rollbackSearxng = rollbackSearxng;
  window.sxToggleNative = sxToggleNative; window.sxNumberChanged = sxNumberChanged; window.sxClearOverride = sxClearOverride;
  window.sxUndoRemove = sxUndoRemove; window.sxGoPage = sxGoPage;

  async function init() {
    $('login-form').addEventListener('submit', handleLogin);
    $('login-eye').addEventListener('click', () => {
      const input = $('login-password');
      const show = input.type === 'password';
      input.type = show ? 'text' : 'password';
      $('login-eye').textContent = show ? '隐藏' : '显示';
    });
    $('logout-btn').addEventListener('click', handleLogout);
    $('search-form').addEventListener('submit', (e) => { e.preventDefault(); runSearch(); });
    $('read-form').addEventListener('submit', (e) => { e.preventDefault(); runRead(); });
    $('proxy-enabled').addEventListener('change', updateProxyToggleState);
    $('engine-filter').addEventListener('input', onEngineFilterChange);
    $('engine-category').addEventListener('change', onEngineFilterChange);
    $('engine-status').addEventListener('change', () => { state.enginePage = 1; renderEngineSummary(); renderEngineTable(); });
    $('sx-engine-filter').addEventListener('input', () => { state.sxEnginePage = 1; renderSxEngineTable(); });
    $('sx-engine-status').addEventListener('change', () => { state.sxEnginePage = 1; renderSxEngineTable(); });
    document.querySelectorAll('.nav-item').forEach(btn => btn.addEventListener('click', () => {
      const tab = btn.dataset.tab;
      if (window.location.hash === '#' + tab) activateTab(tab, { updateHash: false });
      else window.location.hash = tab;
    }));
    window.addEventListener('hashchange', () => activateTab(tabFromHash(), { updateHash: false }));

    $('confirm-ok').addEventListener('click', () => {
      const r = confirmResolver; confirmResolver = null;
      if (r) r(true);
      bootstrap.Modal.getOrCreateInstance($('confirm-modal')).hide();
    });
    $('confirm-modal').addEventListener('hidden.bs.modal', () => {
      const r = confirmResolver; confirmResolver = null;
      if (r) r(false);
    });
    $('input-modal-ok').addEventListener('click', () => {
      const r = inputResolver; inputResolver = null;
      if (r) r($('input-modal-input').value);
      bootstrap.Modal.getOrCreateInstance($('input-modal')).hide();
    });
    $('input-modal').addEventListener('hidden.bs.modal', () => {
      const r = inputResolver; inputResolver = null;
      if (r) r(null);
    });

    try {
      const session = await api('/auth/session');
      if (session.authenticated) { state.csrfToken = session.csrf_token; state.user = session.username; showApp(); }
      else showLogin();
    } catch (_) { showLogin(); }
  }
  document.addEventListener('DOMContentLoaded', init);
})();
