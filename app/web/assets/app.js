/* AgentSearch admin panel — vanilla JS, no external dependencies. */
(() => {
  const state = { csrfToken: null, user: null, tab: 'overview', proxy: null, engines: null };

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
      throw new Error(typeof detail === 'string' ? detail : `请求失败 (${response.status})`);
    }
    return body;
  }

  function showLogin() {
    state.csrfToken = null; state.user = null;
    $('app-view').classList.add('hidden');
    $('login-view').classList.remove('hidden');
    $('login-password').value = '';
    setTimeout(() => $('login-username').focus(), 20);
  }

  function showApp() {
    $('login-view').classList.add('hidden');
    $('app-view').classList.remove('hidden');
    $('user-label').textContent = state.user || '';
    activateTab(state.tab || 'overview');
  }

  function activateTab(tab) {
    state.tab = tab;
    document.querySelectorAll('.nav-item').forEach(btn => btn.classList.toggle('active', btn.dataset.tab === tab));
    document.querySelectorAll('.tab-panel').forEach(p => p.classList.toggle('hidden', p.id !== `tab-${tab}`));
    if (tab === 'overview') loadOverview();
    if (tab === 'tokens') loadTokens();
    if (tab === 'engines') loadEngines();
    if (tab === 'proxy') loadProxy();
    if (tab === 'guide') renderGuide();
  }

  // ------------------------------------------------------------------ auth
  async function handleLogin(event) {
    event.preventDefault();
    const errorBox = $('login-error');
    errorBox.classList.add('hidden');
    const username = $('login-username').value.trim();
    const password = $('login-password').value;
    try {
      const data = await api('/auth/login', { method: 'POST', body: { username, password } });
      state.csrfToken = data.csrf_token; state.user = data.username;
      $('login-password').value = '';
      showApp();
    } catch (err) {
      errorBox.textContent = err.message;
      errorBox.classList.remove('hidden');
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
    if (next.length < 8) { status.textContent = '新密码至少 8 位'; return; }
    try {
      await api('/auth/password', { method: 'POST', body: { current_password: current, new_password: next } });
      $('current-password').value = ''; $('new-password').value = '';
      status.textContent = '密码已修改，其他登录会话已失效';
    } catch (err) { status.textContent = `修改失败：${err.message}`; }
  }

  // --------------------------------------------------------------- overview
  async function loadOverview() {
    try {
      const data = await api('/overview');
      const health = data.health || {};
      const tokens = data.tokens || {};
      const egress = data.egress || {};
      const enabledChannels = Object.entries(egress.channels || {}).filter(([, v]) => v).map(([k]) => k).join(' / ') || '-';
      const cards = [
        ['服务状态', health.status || 'unknown', `SearXNG ${health.searxng_available ? '可用' : '不可用'}`],
        ['版本', data.version || '-', `network route: ${data.network_route || '-'}`],
        ['运行时间', fmtDuration(data.uptime_seconds), `Token 鉴权：${data.auth_required ? '已启用' : '未启用'}`],
        ['API Token', `${tokens.enabled ?? 0} 个启用`, `共 ${tokens.total ?? 0} 个，禁用 ${tokens.disabled ?? 0} 个`],
        ['出站代理', egress.enabled ? '已启用' : '直连', egress.enabled ? `${egress.proxy_url || '-'}｜${enabledChannels}` : '总开关关闭'],
      ];
      $('overview-cards').innerHTML = cards.map(([label, value, sub]) => `
        <div class="stat-card"><div class="stat-label">${esc(label)}</div><div class="stat-value">${esc(value)}</div><div class="stat-sub">${esc(sub)}</div></div>
      `).join('');
      $('overview-health').textContent = pretty(health);
      $('overview-proxy').textContent = pretty(egress);
    } catch (err) {
      $('overview-cards').innerHTML = `<div class="card">加载失败：${esc(err.message)}</div>`;
    }
  }

  // ----------------------------------------------------------------- tokens
  async function loadTokens() {
    try {
      const data = await api('/tokens');
      const tokens = data.tokens || [];
      if (!tokens.length) {
        $('token-table-wrap').innerHTML = '<div class="muted">还没有 API Token。创建后可用于其他 Agent 通过 Bearer Token 调用。</div>';
        return;
      }
      $('token-table-wrap').innerHTML = `<table>
        <thead><tr><th>名称</th><th>前缀</th><th>状态</th><th>使用</th><th>最近使用</th><th>创建时间</th><th>操作</th></tr></thead>
        <tbody>${tokens.map(t => `
          <tr>
            <td>${esc(t.name)}${t.token_origin === 'legacy_env' ? ' <span class="badge">旧环境 Token</span>' : ''}</td>
            <td class="mono">${esc(t.token_prefix)}…</td>
            <td>${t.enabled ? '<span class="badge ok">启用</span>' : '<span class="badge warn">已禁用</span>'}</td>
            <td>${esc(t.usage_count ?? 0)}</td>
            <td>${fmtTime(t.last_used_at)}</td>
            <td>${fmtTime(t.created_at)}</td>
            <td class="actions-cell">
              <button class="btn small" onclick="toggleToken(${t.id}, ${t.enabled ? 'false' : 'true'})">${t.enabled ? '禁用' : '启用'}</button>
              <button class="btn small" data-name="${esc(t.name)}" onclick="renameToken(${t.id}, this.dataset.name)">重命名</button>
              <button class="btn small" onclick="rotateToken(${t.id})">轮换</button>
              <button class="btn small danger" onclick="revokeToken(${t.id})">删除</button>
            </td>
          </tr>`).join('')}</tbody></table>`;
    } catch (err) {
      $('token-table-wrap').textContent = `加载失败：${err.message}`;
    }
  }

  function showNewToken(title, token) {
    const box = $('new-token-box');
    box.classList.remove('hidden');
    box.innerHTML = `<strong>${esc(title)}</strong><div class="token-line"><code id="new-token-value"></code><button class="btn small" onclick="copyElement('new-token-value')">复制</button></div><div class="muted small-note">请现在复制保存，此完整 Token 不会再次显示。</div>`;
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
    } catch (err) { alert(err.message); }
  }
  async function toggleToken(id, enabled) {
    try { await api(`/tokens/${id}`, { method: 'PATCH', body: { enabled } }); await loadTokens(); }
    catch (err) { alert(err.message); }
  }
  async function renameToken(id, oldName) {
    const name = prompt('新的 Token 名称', oldName);
    if (!name || !name.trim()) return;
    try { await api(`/tokens/${id}`, { method: 'PATCH', body: { name: name.trim() } }); await loadTokens(); }
    catch (err) { alert(err.message); }
  }
  async function rotateToken(id) {
    if (!confirm('轮换后旧 Token 立即失效，确定继续？')) return;
    try {
      const data = await api(`/tokens/${id}/rotate`, { method: 'POST' });
      showNewToken(`已轮换：${data.name}`, data.token);
      await loadTokens();
    } catch (err) { alert(err.message); }
  }
  async function revokeToken(id) {
    if (!confirm('删除后该 Token 立即失效，确定继续？')) return;
    try { await api(`/tokens/${id}`, { method: 'DELETE' }); await loadTokens(); }
    catch (err) { alert(err.message); }
  }

  // ---------------------------------------------------------------- engines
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
      const s = data.summary || {};
      $('engine-summary').textContent = `共 ${s.total ?? 0} 个引擎：AgentSearch 启用 ${s.enabled ?? 0} 个，AgentSearch 已禁用 ${s.disabled_for_agentsearch ?? 0} 个，SearXNG 原生未启用 ${s.disabled_in_searxng ?? 0} 个`;
      renderEngineTable();
    } catch (err) {
      $('engine-table-wrap').textContent = `加载失败：${err.message}`;
    }
  }

  function renderEngineTable() {
    if (!state.engines) return;
    const keyword = ($('engine-filter').value || '').trim().toLowerCase();
    const category = $('engine-category').value;
    const onlyEnabled = $('engine-enabled-only').checked;
    const rows = (state.engines.engines || []).filter(e => {
      if (onlyEnabled && !e.enabled) return false;
      if (category && !(e.categories || []).includes(category)) return false;
      if (keyword) {
        const hay = `${e.name || ''} ${e.shortcut || ''} ${(e.categories || []).join(' ')}`.toLowerCase();
        if (!hay.includes(keyword)) return false;
      }
      return true;
    });
    if (!rows.length) {
      $('engine-table-wrap').innerHTML = '<div class="muted">没有匹配的搜索引擎</div>';
      return;
    }
    $('engine-table-wrap').innerHTML = `<table>
      <thead><tr><th>引擎</th><th>快捷键</th><th>分类</th><th>SearXNG</th><th>AgentSearch 启用</th></tr></thead>
      <tbody>${rows.map(e => `
        <tr>
          <td>${esc(e.name)}</td>
          <td class="mono">${esc(e.shortcut || '-')}</td>
          <td>${esc((e.categories || []).join(', ') || '-')}</td>
          <td>${e.enabled ? '<span class="badge ok">已启用</span>' : '<span class="badge">SearXNG 未启用</span>'}</td>
          <td>${e.configurable
            ? `<label class="check"><input type="checkbox" data-engine="${esc(e.name)}" ${e.agentsearch_enabled ? 'checked' : ''} onchange="setEnginePreference(this.dataset.engine, this.checked, this)"> 启用</label>`
            : '<span class="badge warn">需先在 SearXNG 原生配置启用</span>'}</td>
        </tr>`).join('')}</tbody></table>`;
  }

  async function setEnginePreference(name, enabled, checkbox) {
    try {
      const data = await api('/engines', { method: 'PUT', body: { engines: { [name]: enabled } } });
      state.engines = data;
      const s = data.summary || {};
      $('engine-summary').textContent = `共 ${s.total ?? 0} 个引擎：AgentSearch 启用 ${s.enabled ?? 0} 个，AgentSearch 已禁用 ${s.disabled_for_agentsearch ?? 0} 个，SearXNG 原生未启用 ${s.disabled_in_searxng ?? 0} 个`;
      renderEngineTable();
    } catch (err) {
      checkbox.checked = !enabled;
      alert(`保存失败：${err.message}`);
    }
  }

  async function resetEngines() {
    if (!confirm('确定恢复为默认：让 AgentSearch 使用 SearXNG 当前启用的全部引擎？')) return;
    try {
      const data = await api('/engines/reset', { method: 'POST' });
      state.engines = data;
      const s = data.summary || {};
      $('engine-summary').textContent = `共 ${s.total ?? 0} 个引擎：AgentSearch 启用 ${s.enabled ?? 0} 个，AgentSearch 已禁用 ${s.disabled_for_agentsearch ?? 0} 个`;
      renderEngineTable();
    } catch (err) { alert(`重置失败：${err.message}`); }
  }

  // ----------------------------------------------------------- search/read
  async function runSearch() {
    const status = $('search-status'); const box = $('search-result');
    status.textContent = '搜索中...'; box.innerHTML = '';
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
      box.innerHTML = `<div class="card"><div class="card-title">结果</div>${items || '<div class="muted">没有结果</div>'}</div>
        <div class="card"><div class="card-title">元数据</div><pre class="code-view">${esc(pretty(data.meta || {}))}</pre></div>`;
    } catch (err) {
      status.textContent = '失败'; box.innerHTML = `<div class="card form-error">${esc(err.message)}</div>`;
    }
  }

  async function runRead() {
    const status = $('read-status'); const box = $('read-result');
    status.textContent = '读取中...'; box.innerHTML = '';
    const payload = {
      url: $('read-url').value.trim(),
      max_chars: $('read-max-chars').value ? Number($('read-max-chars').value) : null,
      skip_cache: $('read-skip-cache').checked,
    };
    if (!payload.url) { status.textContent = '请输入 URL'; return; }
    try {
      const data = await api('/read-test', { method: 'POST', body: payload });
      status.textContent = data.success ? `成功：${data.chars || 0} 字符，策略 ${data.strategy || '-'}` : '读取失败';
      box.innerHTML = `<div class="card"><div class="card-title">提取信息</div><pre class="code-view">${esc(pretty({ success: data.success, strategy: data.strategy, chars: data.chars, fetched_url: data.fetched_url, error: data.error, trust: data.trust }))}</pre></div>
        <div class="card"><div class="card-title">正文内容</div><pre class="code-view">${esc(data.content || '')}</pre></div>`;
    } catch (err) {
      status.textContent = '失败'; box.innerHTML = `<div class="card form-error">${esc(err.message)}</div>`;
    }
  }

  // ------------------------------------------------------------------ proxy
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
      state.proxy = cfg; $('proxy-status').textContent = '已保存，下一连接生效';
      $('proxy-password').value = ''; $('proxy-password').placeholder = cfg.password_set ? '已设置，留空保持不变' : '未设置';
      await loadProxy();
    } catch (err) { $('proxy-status').textContent = `保存失败：${err.message}`; }
  }
  async function clearProxyPassword() {
    if (!confirm('确定清除已保存的代理密码？')) return;
    try { await api('/proxy', { method: 'PUT', body: { clear_password: true } }); await loadProxy(); $('proxy-status').textContent = '密码已清除'; }
    catch (err) { $('proxy-status').textContent = `操作失败：${err.message}`; }
  }
  async function testProxy() {
    $('proxy-test-result').textContent = '测试中...';
    try {
      const data = await api('/proxy/test', { method: 'POST', body: {
        channel: $('proxy-test-channel').value, url: $('proxy-test-url').value.trim(),
      }});
      $('proxy-test-result').textContent = pretty(data);
    } catch (err) { $('proxy-test-result').textContent = `测试失败：${err.message}`; }
  }

  // ------------------------------------------------------------------ guide
  function renderGuide() {
    const origin = window.location.origin;
    const insecureFlag = window.location.protocol === 'http:' ? ',\n        "--allow-insecure-http"' : '';
    const curl = `curl -sS '${origin}/search?q=OpenClaw&count=5' \\\n  -H 'Authorization: Bearer <TOKEN>'`;
    const read = `curl -sS '${origin}/read?url=https%3A%2F%2Fexample.com' \\\n  -H 'Authorization: Bearer <TOKEN>'`;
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
      <div class="card guide-section"><h2>1. 基本调用</h2><p>基地址：<span class="mono">${esc(origin)}</span>。所有业务接口都要求 Bearer Token；<span class="mono">/health</span>、<span class="mono">/live</span>、<span class="mono">/ready</span> 免认证。</p>
        <div class="copy-wrap"><button class="btn small copy-btn" onclick="copyElement('guide-code-1')">复制</button><pre class="code-block" id="guide-code-1">${esc(curl)}</pre></div></div>
      <div class="card guide-section"><h2>2. 读取正文</h2><p>抓取网页正文时会依次尝试多种提取策略。</p>
        <div class="copy-wrap"><button class="btn small copy-btn" onclick="copyElement('guide-code-2')">复制</button><pre class="code-block" id="guide-code-2">${esc(read)}</pre></div></div>
      <div class="card guide-section"><h2>3. MCP 接入（任意 MCP 客户端）</h2><p>Token 建议通过环境变量传入，不要写进命令行参数；如果服务地址是 HTTPS，去掉 <span class="mono">--allow-insecure-http</span>。</p>
        <div class="copy-wrap"><button class="btn small copy-btn" onclick="copyElement('guide-code-3')">复制</button><pre class="code-block" id="guide-code-3">${esc(mcp)}</pre></div></div>
      <div class="card guide-section"><h2>4. OpenClaw 注册示例</h2><p>当前实例已注册为 <span class="mono">agent-search</span>；在另一台机器上使用时请替换 MCP 可执行文件路径。</p>
        <div class="copy-wrap"><button class="btn small copy-btn" onclick="copyElement('guide-code-4')">复制</button><pre class="code-block" id="guide-code-4">${esc(openclaw)}</pre></div></div>
      <div class="card guide-section"><h2>5. 可用 MCP 工具</h2><p>接入后可用的主要工具：</p><pre class="code-view">search / search_strategy / search_extract / deep_search / policy_search / source_search / read_url / browser_fetch / read_batch / news / search_jobs / health / engines / providers_health / providers_stats</pre></div>`;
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
  }

  window.copyElement = copyElement;
  window.toggleToken = toggleToken; window.renameToken = renameToken; window.rotateToken = rotateToken; window.revokeToken = revokeToken;
  window.createToken = createToken; window.runSearch = runSearch; window.runRead = runRead;
  window.loadOverview = loadOverview; window.changePassword = changePassword; window.loadProxy = loadProxy; window.saveProxy = saveProxy; window.clearProxyPassword = clearProxyPassword; window.testProxy = testProxy;
  window.loadEngines = loadEngines; window.setEnginePreference = setEnginePreference; window.resetEngines = resetEngines;

  async function init() {
    $('login-form').addEventListener('submit', handleLogin);
    $('logout-btn').addEventListener('click', handleLogout);
    $('engine-filter').addEventListener('input', renderEngineTable);
    $('engine-category').addEventListener('change', renderEngineTable);
    $('engine-enabled-only').addEventListener('change', renderEngineTable);
    document.querySelectorAll('.nav-item').forEach(btn => btn.addEventListener('click', () => activateTab(btn.dataset.tab)));
    try {
      const session = await api('/auth/session');
      if (session.authenticated) { state.csrfToken = session.csrf_token; state.user = session.username; showApp(); }
      else showLogin();
    } catch (_) { showLogin(); }
  }
  document.addEventListener('DOMContentLoaded', init);
})();
