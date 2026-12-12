"use strict";

// 渲染层仅通过preload的业务方法访问后台，日志和服务器内容始终作为文本显示。
const api = window.watcher;
const state = {
  snapshot: null,
  page: "platform",
  settingsTab: "monitor",
  settingsLoaded: "",
  editingServer: null,
  temporaryServers: new Set(),
  showHistory: new Set(),
  network: null,
  networkFilter: "",
  networkView: "current",
  networkAutomatic: true,
  networkSort: null,
  networkDescending: false,
  networkError: "",
  refreshing: false,
  refreshQueued: false,
  viewGeneration: 0,
  loadedView: "",
  hostFilter: "",
  gpuFilter: "",
  resourcePage: 1,
  pageSize: 24,
  showRecent: true,
  logCursor: 0,
  logLines: [],
  jumpToLatest: false,
  renderingKey: "",
  navigationKey: "",
  aiSettings: null,
  toastTimer: null,
  desktopClosing: false,
  desktopMessage: "",
  dialogGeneration: 0,
  monitorEntry: "",
  updates: null,
  setupShown: false,
  setupConfig: null,
  settingsQuery: "",
  drafts: new Map(),
};
const $ = (selector, parent = document) => parent.querySelector(selector);
const escapeHtml = (value) => String(value ?? "").replace(/[&<>"']/g, (character) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
})[character]);
const number = (value, digits = 0) => Number.isFinite(Number(value)) && value !== null && value !== ""
  ? Number(value).toLocaleString("zh-CN", { maximumFractionDigits: digits }) : "—";
const dateTime = (value) => {
  if (!value) return "—";
  const date = new Date(typeof value === "number" ? value * 1000 : value);
  return Number.isNaN(date.getTime()) ? "—" : date.toLocaleString("zh-CN", { hour12: false });
};
const clock = (value) => {
  if (!value) return "—";
  const date = new Date(typeof value === "number" ? value * 1000 : value);
  return Number.isNaN(date.getTime()) ? "—" : date.toLocaleTimeString("zh-CN", { hour12: false });
};
const elapsed = (start, end) => {
  if (!start || !end) return "—";
  let seconds = Math.max(0, Math.floor(end - start));
  const days = Math.floor(seconds / 86400);
  seconds %= 86400;
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor(seconds % 3600 / 60);
  return `${days ? `${days}天 ` : ""}${String(hours).padStart(2, "0")}:${String(minutes).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
};
const empty = (title, detail = "") => `<div class="empty-state"><strong>${escapeHtml(title)}</strong>${detail ? `<small>${escapeHtml(detail)}</small>` : ""}</div>`;
const button = (action, label, options = "") => `<button type="button" data-action="${action}" ${options}>${label}</button>`;
const field = (id, label, value = "", type = "text", extra = "") => `<label for="${id}">${escapeHtml(label)}</label><input id="${id}" name="${id}" type="${type}" value="${escapeHtml(value)}" ${extra}>`;
const check = (id, label, checked = false) => `<label class="check-label full"><input type="checkbox" id="${id}" ${checked ? "checked" : ""}><span>${label}</span></label>`;
const select = (id, label, choices, value) => `<label for="${id}">${label}</label><select id="${id}">${choices.map(([key, text]) => `<option value="${escapeHtml(key)}" ${key === value ? "selected" : ""}>${escapeHtml(text)}</option>`).join("")}</select>`;

function toast(message, error = false) {
  const target = $("#toast");
  target.textContent = String(message);
  target.classList.toggle("error", error);
  target.hidden = false;
  clearTimeout(state.toastTimer);
  state.toastTimer = setTimeout(() => { target.hidden = true; }, error ? 9000 : 4000);
}

async function call(method, params = {}, clicked = null) {
  if (clicked) clicked.disabled = true;
  try {
    return await api.invoke(method, params);
  } catch (error) {
    toast(error.message || error, true);
    throw error;
  } finally {
    if (clicked?.isConnected) clicked.disabled = false;
  }
}

async function confirmAction(title, message) {
  return api.invoke("desktop.confirm", { title, message });
}

function updateStatus(value) {
  state.updates = value;
  const available = Boolean(value.canInstall && value.version);
  $("#app-menu-help .update-dot").hidden = !available;
  $("#app-menu-help").title = available ? `可更新到 ${value.version}` : "帮助";
  $("#update-status").textContent = value.message;
  $("#update-version").textContent = value.version ? `可用版本 ${value.version}` : "";
  const busy = ["checking", "downloading", "restarting"].includes(value.phase);
  $("#update-install").disabled = !value.canInstall;
  $("#update-check").disabled = busy;
  $("#update-close").disabled = ["downloading", "restarting"].includes(value.phase);
  $("#update-progress").hidden = !Number.isFinite(value.percent);
  if (Number.isFinite(value.percent)) $("#update-progress").value = value.percent;
}

async function checkUpdates() {
  if (!$("#update-dialog").open) $("#update-dialog").showModal();
  updateStatus(await call("desktop.update.check"));
}

async function requestUpdate() {
  if (state.drafts.size) {
    const choice = await call("desktop.confirmUnsaved");
    if (choice === 2) return;
    if (choice === 0) {
      for (const draft of [...state.drafts.values()]) {
        if (!draft.form.checkValidity() || !await saveSettingsForm(draft.form)) {
          state.settingsTab = draft.tab; state.editingServer = draft.serverId; navigate("settings");
          toast("请核对未保存的设置后重试更新。", true); return;
        }
      }
    } else { state.drafts.clear(); if (state.page === "settings") await renderSettingsContent(); }
  }
  if (!$("#update-dialog").open) $("#update-dialog").showModal();
  updateStatus(await call("desktop.update.install"));
}

async function showBasicSetup() {
  const response = await call("ai.settings");
  const config = response.settings || response.config;
  state.setupConfig = config;
  $("#setup-content").innerHTML = `<p class="detail-meta">已有设置和历史资料继续使用。可以调整主题，或填写自己的模型接口密钥。</p><form id="basic-setup-form"><div class="form-grid">${select("setup-theme", "界面主题", [["dark", "深色"], ["light", "浅色"]], state.snapshot.theme)}${field("setup-base", "API 基础地址", config.base_url || "https://api.openai.com/v1", "url")}${field("setup-model", "模型 ID", config.model || "")}${field("setup-key", "API 密钥", "", "password", `autocomplete="new-password" placeholder="${response.has_key ? "留空保留已存密钥" : "可稍后配置"}"`)}</div><p class="form-note">保存密钥时请填写对应模型ID。留空或跳过会沿用已有凭据，日常监控按原设置运行。</p><div class="form-actions"><button type="button" id="setup-skip" data-action="setup-skip">跳过并进入应用</button><button type="submit" id="setup-complete" class="primary">保存并进入应用</button></div></form>`;
  $("#setup-dialog").showModal();
}

async function finishSetup(save) {
  if (save) {
    const key = $("#setup-key").value;
    const base = $("#setup-base").value.trim();
    const model = $("#setup-model").value.trim();
    const apiChanged = base !== state.setupConfig.base_url || model !== (state.setupConfig.model || "");
    if (key.trim() || apiChanged) {
      if (!model) { toast("请输入密钥对应的模型 ID，或跳过后在全局设置中配置。", true); return false; }
      await call("ai.save", { settings: { base_url: base, model }, key });
      $("#setup-key").value = "";
    }
    const theme = $("#setup-theme").value;
    await call("preferences.save", { preferences: { ui: { theme } } });
    applyTheme(theme);
  }
  await call("desktop.setup.complete");
  $("#setup-key").value = "";
  $("#setup-dialog").close();
  await refresh();
  return true;
}

function applyTheme(theme) {
  const choice = theme === "light" ? "light" : "dark";
  document.documentElement.dataset.theme = choice;
  $("#theme-toggle").title = choice === "dark" ? "切换为浅色主题" : "切换为深色主题";
  api.invoke("desktop.theme", { theme: choice }).catch(() => {});
}

function viewParams() {
  if (state.page === "platform") return { view: "platform", show_log: state.showRecent, log_after: state.logCursor,
    filters: { entry: state.hostFilter, gpu_index: state.gpuFilter === "" ? null : Number(state.gpuFilter),
      page: state.resourcePage, page_size: state.pageSize } };
  if (state.page === "settings") return { view: "settings", section: state.settingsTab };
  if (state.page === "logs") return { view: "logs", log_after: state.logCursor };
  if (state.page === "network") return { view: "network" };
  const id = state.page.slice("server:".length);
  return { view: "server", server_id: id, show_history: state.showHistory.has(id) };
}

function navigate(page) {
  state.viewGeneration += 1;
  state.logCursor = 0;
  state.logLines = [];
  state.jumpToLatest = true;
  state.page = page;
  state.loadedView = "";
  state.renderingKey = "";
  state.navigationKey = "";
  $("#page").classList.toggle("platform-page", page === "platform");
  $("#page").scrollTop = 0;
  $("#page").innerHTML = empty("正在读取页面");
  if (state.snapshot) renderNavigation(state.snapshot);
  void refresh();
  if (page === "network") refreshNetwork();
}

function renderNavigation(snapshot) {
  const servers = snapshot.servers || [];
  const visible = servers.filter((server) => server.pinned || state.temporaryServers.has(server.id));
  const key = JSON.stringify([state.page, visible.map((server) => [server.id, server.name, server.status?.active])]);
  if (key === state.navigationKey) return;
  state.navigationKey = key;
  $("#navigation").innerHTML = `<button type="button" class="nav-item ${state.page === "platform" ? "active" : ""}" data-page="platform"><span aria-hidden="true">▦</span>AutoDL 平台</button>
    ${visible.length ? '<div class="nav-divider"></div><div class="nav-section">训练服务器</div>' : ""}
    ${visible.map((server) => `<button type="button" class="nav-item ${state.page === "server:" + server.id ? "active" : ""}" data-page="server:${escapeHtml(server.id)}"><span class="dot ${server.status?.active ? "running" : ""}"></span>${escapeHtml(server.name)}</button>`).join("")}
    ${!servers.length ? `<button type="button" class="nav-item" data-action="add-server">＋ 添加服务器</button>` : ""}`;
  $("#settings-nav").classList.toggle("active", state.page === "settings");
  $("#network-nav").classList.toggle("active", state.page === "network");
  $("#logs-nav").classList.toggle("active", state.page === "logs");
}

function meter(value, blue = false) {
  const percent = Number.isFinite(Number(value)) && value !== null ? Math.max(0, Math.min(100, Number(value))) : null;
  if (percent === null) return '<span class="subtle">—</span>';
  return `<span class="meter-wrap"><progress class="native-meter ${blue ? "blue" : ""}" max="100" value="${percent}"></progress><span class="meter-value">${number(percent)}%</span></span>`;
}

function platformOverview(snapshot) {
  const { platform, worker, session, preferences } = snapshot;
  const busy = worker.running;
  const refreshing = busy && (worker.job === "discover" || (worker.job === "login" && session.status === "valid"));
  const refreshLabel = refreshing ? (session.status === "valid" ? "正在补充资源…" : "正在刷新…") : "刷新服务器";
  const entries = platform.entries;
  const hasHostList = session.status === "valid" || entries.length > 0;
  const hasGpuSample = Boolean(platform.telemetry.collected_at || platform.gpu_count);
  const running = worker.monitor;
  const selected = running?.entry || state.monitorEntry || preferences?.entry;
  // 监控中即使本轮没有返回目标入口，也不能自动选中列表中的另一台服务器。
  const choices = running && !entries.includes(selected) ? [selected, ...entries] : entries;
  const options = choices.map(entry => `<option value="${escapeHtml(entry)}" ${entry === selected ? "selected" : ""}>${escapeHtml(entry)}</option>`).join("");
  const tone = session.status === "valid" ? "success" : session.status === "invalid" ? "error" : "warning";
  return `<div class="platform-commands">
    <div class="command-group"><select id="monitor-entry" aria-label="监控入口" ${running ? "disabled" : ""}>${options || '<option value="">选择入口</option>'}</select>
      ${button("monitor-start", "开始 GPU 监控", `class="primary" ${busy || !entries.length ? "disabled" : ""}`)}
      ${button("monitor-stop", "停止监控", busy && worker.job === "monitor" ? "" : "disabled")}</div>
    <div class="command-group">${button("platform-refresh", refreshLabel, busy ? "disabled" : "")}
      ${button("login-start", "登录 / 更新会话", busy ? "disabled" : "")}
      ${worker.job === "login" && busy && session.status === "checking" ? button("login-finish",
        worker.login_finishing ? "登录处理中…" : "完成登录并关闭窗口", worker.login_finishing ? "disabled" : 'class="primary"') : ""}</div>
    </div><div class="platform-readout"><dl class="platform-counts">
      <div><dt>可见服务器</dt><dd>${hasHostList ? entries.length : "—"}</dd></div>
      <div><dt>已采样 GPU</dt><dd>${hasGpuSample ? platform.gpu_count : "—"}</dd></div>
      <div><dt>空闲配额</dt><dd>${hasHostList ? platform.available : "—"}</dd></div></dl>
    <div class="inline-status ${tone}" role="status"><span class="signal"></span>${escapeHtml(session.message || "会话尚未核验")}${session.checked_at ? `<time>${clock(session.checked_at)}</time>` : ""}</div></div>`;
}

function platformResources(platform, poll, sessionStatus) {
  const { hosts, entries, indices, telemetry } = platform;
  const filterHosts = entries.map(entry => [entry, entry]);
  const filterCards = indices.map(index => [String(index), "GPU #" + index]);
  // 选中的入口或显卡本轮暂无数据时，筛选项仍可见。
  if (state.hostFilter && !entries.includes(state.hostFilter)) filterHosts.push([state.hostFilter, state.hostFilter + "（本轮未返回）"]);
  if (state.gpuFilter !== "" && !indices.includes(Number(state.gpuFilter))) filterCards.push([state.gpuFilter, "GPU #" + state.gpuFilter + "（本轮未返回）"]);
  const fault = telemetry.error && !["尚未采样", "等待采样"].includes(telemetry.error);
  const sampling = fault ? telemetry.error : telemetry.collected_at ? "最近采样 " + clock(telemetry.collected_at) : "等待 GPU 采样";
  return `<header class="platform-section-bar"><h2>服务器资源</h2><div class="resource-filters">
    ${select("filter-host", "主机", [["", "全部主机"], ...filterHosts], state.hostFilter)}
    ${select("filter-gpu", "显卡", [["", "全部显卡"], ...filterCards], state.gpuFilter)}</div>
    <span class="sampling-state ${fault ? "warning-text" : ""}" title="${escapeHtml(sampling)}">${escapeHtml(sampling)}${poll ? ` · 每 ${escapeHtml(poll)} 秒` : ""}</span></header>
    <div class="table-scroll resource-table"><table><thead><tr><th>服务器 / GPU</th><th>空闲 / 总数</th><th>显存占用</th><th>GPU 利用率</th><th>显存 / GiB</th><th>数据时间</th><th>采样状态</th></tr></thead><tbody>
    ${hosts.map((host) => `<tr class="server-row"><td>${escapeHtml(host.entry)}</td><td>${escapeHtml(host.slots)}</td><td colspan="4"></td><td>${escapeHtml(host.state || "等待采样")}</td></tr>${(host.rows || []).map((gpu) => `<tr><td class="gpu-name"><button class="gpu-link" type="button" data-action="gpu-detail" data-host="${escapeHtml(host.entry)}" data-gpu="${escapeHtml(gpu.gpu_index)}" aria-label="${escapeHtml(host.entry)} GPU #${escapeHtml(gpu.gpu_index)} 详情">GPU #${escapeHtml(gpu.gpu_index)}</button></td><td></td><td>${meter(gpu.memory_pct)}</td><td>${meter(gpu.util_pct, true)}</td><td>${gpu.used_mb == null ? "—" : `${number(gpu.used_mb / 1024, 1)} / ${number(gpu.total_mb / 1024, 1)}`}</td><td>${clock(gpu.observed_at)}</td><td class="${gpu.state === "正常" ? "" : "warning-text"}">${escapeHtml(gpu.state)}${gpu.physical ? " · 物理机" : ""}</td></tr>`).join("")}`).join("")}
    </tbody></table>${!hosts.length ? (entries.length ? empty("当前筛选没有匹配的资源") : sessionStatus === "valid" ? empty("当前账号没有可见服务器") : empty("等待平台资源", "登录 AutoDL 后将自动显示账号可见的服务器。")) : ""}</div>
    ${platform.pages > 1 ? `<div class="toolbar page-controls">${button("prev-resources", "上一页", platform.page === 1 ? "disabled" : "")}<span>第 ${platform.page} / ${platform.pages} 页</span>${button("next-resources", "下一页", platform.page === platform.pages ? "disabled" : "")}</div>` : ""}`;
}

function renderPlatform(snapshot) {
  const page = $("#page");
  let overview = $("#platform-overview");
  if (!overview) {
    page.innerHTML = `<div id="platform-overview"></div><section id="platform-resources" aria-label="服务器资源"></section>
      <section class="platform-console"><header class="platform-section-bar"><h2>实时监控</h2><div class="command-group">
      ${button("toggle-recent", "收起", 'aria-controls="realtime-output"')}${button("open-logs", "全部日志")}</div></header>${logOutput()}</section>`;
    overview = $("#platform-overview");
  }
  const { platform, worker, session, preferences } = snapshot;
  const focus = document.activeElement?.id;
  // 顶部操作、资源表、日志独立更新，追加日志不会打断筛选或替换表格。
  const overviewKey = JSON.stringify([platform.entries, platform.gpu_count, Boolean(platform.telemetry.collected_at), platform.available, worker.job, worker.running,
    worker.login_finishing, worker.monitor?.entry, session, preferences?.entry, state.monitorEntry]);
  if (overview.renderKey !== overviewKey) {
    overview.innerHTML = platformOverview(snapshot);
    overview.renderKey = overviewKey;
  }
  const resources = $("#platform-resources");
  const poll = worker.monitor?.poll;
  const resourceKey = JSON.stringify([platform, state.hostFilter, state.gpuFilter, poll, !platform.entries.length && session.status]);
  if (resources.renderKey !== resourceKey) {
    const table = $(".resource-table", resources);
    const top = table?.scrollTop || 0, left = table?.scrollLeft || 0;
    resources.innerHTML = platformResources(platform, poll, session.status);
    $(".resource-table", resources).scrollTo(left, top);
    resources.renderKey = resourceKey;
  }
  if (["monitor-entry", "filter-host", "filter-gpu"].includes(focus) && document.activeElement.id !== focus) {
    document.getElementById(focus)?.focus({ preventScroll: true });
  }
  const toggle = $('[data-action="toggle-recent"]', page);
  toggle.textContent = state.showRecent ? "收起" : "展开";
  toggle.setAttribute("aria-expanded", String(state.showRecent));
  page.classList.toggle("recent-collapsed", !state.showRecent);
  $("#realtime-output").hidden = !state.showRecent;
  if (state.showRecent) updateLogOutput();
}

function logOutput() {
  return '<div class="terminal" id="realtime-output" aria-label="实时监控输出" tabindex="0"></div>';
}

function updateLogOutput() {
  const output = $("#realtime-output");
  const lines = state.logLines;
  const first = lines[0]?.seq, last = lines.at(-1)?.seq;
  if (output.dataset.first === String(first) && output.dataset.last === String(last) && !state.jumpToLatest) return;
  const top = output.getBoundingClientRect().top;
  const follow = state.jumpToLatest || !output.childElementCount || output.scrollHeight - output.scrollTop - output.clientHeight < 30;
  const anchor = follow ? null : [...output.children].find(line => line.getBoundingClientRect().bottom > top);
  const offset = anchor ? anchor.getBoundingClientRect().top - top : 0;
  if (!lines.length) {
    output.innerHTML = empty("等待监控输出");
  } else {
    const previous = Number(output.lastElementChild?.dataset.seq);
    // 切页或日志游标重置时重读，通常只移除淘汰的旧行并追加新行。
    if (!Number.isFinite(previous) || previous > last || Number(output.dataset.first) > first) output.replaceChildren();
    while (output.firstElementChild && Number(output.firstElementChild.dataset.seq) < first) output.firstElementChild.remove();
    const after = Number(output.lastElementChild?.dataset.seq ?? -1);
    const additions = lines.filter(line => line.seq > after);
    output.insertAdjacentHTML("beforeend", additions.map(line =>
      `<div class="log-line ${escapeHtml(line.level)}" data-seq="${line.seq}">${escapeHtml(line.text)}</div>`).join(""));
  }
  output.dataset.first = String(first);
  output.dataset.last = String(last);
  if (follow) output.scrollTop = output.scrollHeight;
  else if (anchor?.isConnected) output.scrollTop += anchor.getBoundingClientRect().top - top - offset;
  else output.scrollTop = 0;
  state.jumpToLatest = false;
}

function logsPage() {
  return `<section class="panel full-logs"><div class="panel-header"><h2>本次运行</h2>${button("latest-logs", "查看最新")}</div>${logOutput()}</section>`;
}

function metrics(summary) {
  return Object.entries(summary?.metrics || {}).map(([name, value]) => `${name} ${number(value, Math.abs(value) < .0001 ? 8 : 4)}`).join(" · ") || "—";
}

function metricLine(label, summary) {
  return `<div class="metric-line"><span class="metric-label">${escapeHtml(label)}</span><div class="metric-values">${escapeHtml(metrics(summary))}<span class="subtle">${summary?.epoch != null ? ` · Epoch ${escapeHtml(summary.epoch)}` : ""}${summary?.step != null ? ` / Step ${number(summary.step)}` : ""}</span></div></div>`;
}

function trainingHealth(server) {
  const health = server.health || {};
  const last = health.last;
  const lastUrl = last?.checks.internet?.target || last?.internet_url;
  const url = health.internet_url || server.internet_url || lastUrl;
  const proxy = health.internet_proxy ?? server.internet_proxy ?? "";
  // 在途与历史记录都绑定网址和出站路径。
  const sameRoute = lastUrl === url && (last?.internet_proxy || "") === proxy;
  function lamp(key, name, target) {
    const matched = key === "nas" || sameRoute;
    const check = matched ? last?.checks[key] : null;
    const level = health.checking ? "" : check?.status === "ok" ? "success" : check?.status === "failed" ? "error" : "";
    const proxyLabel = { tunnel: "隧道已建立", tcp: "TCP 已连接", response: "HTTP 已应答", refused: "已拒绝" };
    const label = key === "nas" && !health.nas_path ? "未配置" : health.checking ? "检查中" :
      key === "proxy" && proxyLabel[check?.evidence] ? proxyLabel[check.evidence] :
      level === "success" ? "正常" : level === "error" ? "失败" : check?.status === "unmeasured" || (matched && last?.error) ? "未测到" : "待检查";
    const address = escapeHtml(target || (key === "nas" ? "在连接设置填写共享目录" : "在连接设置填写探测网址"));
    return `<div class="inline-status ${level}" data-health="${key}" title="${escapeHtml(check?.detail || "")}"><span class="signal" aria-hidden="true"></span><strong>${name}</strong><span>${label}</span>
      <span class="subtle health-target" title="${address}">${address}</span></div>`;
  }
  return `<div class="health-heading"><h2>服务器连通性</h2><div class="actions-group">
      ${button("training-check-health", "立即检查", server.status?.busy || server.status?.closing ? "disabled" : "")}
      ${button("training-health-report", "失败报告", health.failure ? "" : "disabled")}
    </div></div>
    <div class="health-items" role="status"><div class="health-item">${proxy ? lamp("proxy", "HTTP 代理", proxy) : ""}
      ${lamp("internet", proxy ? "目标站点" : "站点（默认网络）", url)}</div><div class="health-item">${lamp("nas", "NAS", health.nas_path)}</div></div>
    ${last ? `<p class="subtle health-time" title="${escapeHtml(dateTime(last.checked_at))}">上次检查 ${escapeHtml(clock(last.checked_at))}</p>` : ""}`;
}

function openHealthReport(server) {
  const report = server.health.failure;
  const lines = [`服务器 ${server.name}（${report.ssh_alias}）`, `检查时间 ${dateTime(report.checked_at)}`];
  lines.push("出站方式 · " + (report.internet_proxy ? "远端 HTTP 代理" : "服务器默认网络"));
  if (report.error) lines.push(`SSH 检查 · ${report.error}`);
  const items = [["internet", "目标站点", report.internet_url], ["nas", "NAS", report.nas_path]];
  if (report.internet_proxy) items.unshift(["proxy", "HTTP 代理", report.internet_proxy]);
  for (const [key, name, target] of items) {
    const check = report.checks[key];
    if (check) lines.push(`${name} · ${check.status === "ok" ? "正常" : check.status === "failed" ? "失败" : "未测到"}\n目标 ${check.target}\n${check.status === "ok" ? "结果" : "原因"} ${check.detail}`);
    else lines.push(target ? `${name} · 未测到\n目标 ${target}` : `${name} · 未配置`);
  }
  return openDialog("连通性失败报告", `<pre class="detail-pre wrap-pre">${escapeHtml(lines.join("\n\n"))}</pre>`);
}

function updateSection(node, html) {
  if (node.previousMarkup !== html) {
    node.innerHTML = html;
    node.previousMarkup = html;
  }
}

function renderTraining(server) {
  const page = $("#page");
  let overview = $(".training-overview", page);
  const status = server.status || {};
  const snapshot = server.snapshot;
  if (!overview || overview.dataset.server !== server.id) {
    // 输入控件、可拖动的 SSH 表格容器和任务区只在打开此服务器时创建。
    page.innerHTML = `<div class="training-overview" data-server="${escapeHtml(server.id)}"><div><div class="toolbar">
      ${button("training-start", "开始训练监控", 'class="primary"')}${button("training-stop", "停止")}
      <label>采样间隔 <input id="training-interval" type="number" min="1" value="${escapeHtml(status.interval || 60)}" aria-label="训练采样间隔"> 秒</label>
      </div><div id="training-summary"></div></div><section class="training-health" aria-label="服务器连通性"></section>
      <div class="training-settings">${button("server-settings", "连接设置")}${button("hide-server", "收起页面")}</div></div>
      <section class="panel"><div class="panel-header"><h2>GPU 与进程</h2><span id="gpu-scope" class="subtle"></span></div><div class="table-scroll training-output" aria-label="SSH监控面板"><table><thead><tr><th>GPU</th><th>整卡显存 / GiB</th><th>利用率</th><th>温度</th><th>用户</th><th>PID</th><th>进程 / GiB</th><th>进程 / 配置</th><th>进程开始</th><th>已运行</th></tr></thead><tbody></tbody></table><div id="training-gpu-empty"></div></div></section>
      ${button("toggle-history", "", 'class="quiet history-toggle" hidden')}<div class="training-cards"></div>`;
    overview = $(".training-overview", page);
  }
  const key = JSON.stringify([server, state.showHistory.has(server.id)]);
  if (overview.renderKey === key) return;
  overview.renderKey = key;
  $('[data-action="training-start"]', overview).disabled = Boolean(status.active || status.busy || status.closing);
  $('[data-action="training-stop"]', overview).disabled = !status.active;
  $('[data-action="hide-server"]', overview).hidden = Boolean(server.pinned);
  const interval = $("#training-interval");
  if (document.activeElement !== interval && interval.defaultValue === interval.value) {
    interval.defaultValue = interval.value = String(status.interval || 60);
  }
  const cards = snapshot?.cards || [];
  const visible = cards.filter(card => !card.history || state.showHistory.has(server.id));
  const history = snapshot?.history_count || 0;
  const historyButton = $('[data-action="toggle-history"]', page);
  historyButton.hidden = !history;
  historyButton.textContent = `${state.showHistory.has(server.id) ? "收起" : "查看"}历史运行（${history}）`;

  const waiting = status.active && snapshot && !status.last_sample_at;
  const warning = snapshot?.error || (status.closing ? "正在回收本程序的 SSH 连接" :
    waiting ? "等待本次首次采样，当前显示上一次监控的结果" : !status.active && snapshot ? "采集已停止，显示最近结果" : "");
  const ssh = !status.active ? "SSH 监控已停止" : status.failures ? "SSH 采集失败" :
    status.last_sample_at ? "SSH 最近成功采样 " + clock(status.last_sample_at) : "SSH 等待首次采样";
  const live = cards.filter(card => card.alive && !card.history);
  const known = live.filter(card => card.progress?.phase && card.progress.phase !== "unknown").length;
  updateSection($("#training-summary"), `<div class="inline-status training-status ${warning ? "warning" : status.active && status.last_sample_at ? "success" : ""}"><span class="signal"></span>${escapeHtml(ssh)}${snapshot?.user ? " · " + escapeHtml(snapshot.user) : ""}<span class="subtle">· 采集 ${status.samples || 0} 次 / 连接尝试 ${status.attempts || 0} 次${status.pending ? " · 新连接下次启动生效" : ""}</span></div>
    ${warning ? `<p class="warning-text">${escapeHtml(warning)}</p>` : ""}
    <p class="training-evidence">训练进度 · ${!status.last_sample_at ? "等待采样证据" : `最近采样有 ${live.length} 个存活任务，${known} 个已识别阶段`}</p>`);
  updateSection($(".training-health"), trainingHealth(server));
  $("#gpu-scope").textContent = snapshot?.container ? "容器编号与平台 GPU 编号独立" : "整卡与进程显存分列";
  const processes = snapshot?.gpu_processes || [];
  const gpuRows = (snapshot?.gpus || []).flatMap((gpu) => {
    const gpuProcesses = processes.filter((process) => process.gpu_index === gpu.index);
    return (gpuProcesses.length ? gpuProcesses : [{}]).map((process) => `<tr><td>${snapshot.container ? "容器" : "GPU"} #${escapeHtml(gpu.index)}</td><td>${number(gpu.memory_used / 1024, 2)} / ${number(gpu.memory_total / 1024, 2)}</td><td>${meter(gpu.util, true)}</td><td>${number(gpu.temperature)}°C</td><td>${escapeHtml(process.user || "—")}</td><td>${escapeHtml(process.pid || "—")}</td><td>${process.memory_used == null ? "—" : number(process.memory_used / 1024, 2)}</td><td>${escapeHtml(process.process || "未读到 GPU 进程")}${process.config ? ` [${escapeHtml(process.config)}]` : ""}</td><td>${dateTime(process.started_at)}</td><td title="截至最近存活采样">${elapsed(process.started_at, snapshot.observed_at)}</td></tr>`);
  }).join("");
  updateSection($(".training-output tbody"), gpuRows);
  updateSection($("#training-gpu-empty"), gpuRows ? "" : empty(snapshot?.gpu_error || "等待 SSH 采样", snapshot ? "采集器未返回可用 GPU 信息，训练进程状态见下方。" : "从 SSH 读取 GPU、本人进程和训练日志。"));
  updateTrainingCards($(".training-cards"), visible, server, Boolean(snapshot));
}

function updateTrainingCards(container, cards, server, hasSample) {
  if (!cards.length) {
    updateSection(container, `<section class="panel">${empty(hasSample ? "无匹配训练进程" : "等待训练采集", `范围 ${server.project || "当前 SSH 用户"} · 脚本 ${server.scripts}`)}</section>`);
    return;
  }
  // 保留其他任务的 DOM。当前卡片新增进度时，恢复其日志阅读位置和操作焦点。
  container.previousMarkup = null;
  const old = new Map([...container.children].map(node => [node.dataset.taskKey, node]));
  const focus = document.activeElement;
  for (const [i,card] of cards.entries()) {
    const markup = taskCard(card, server);
    let node = old.get(card.key);
    old.delete(card.key);
    if (!node || node.previousMarkup !== markup) {
      const previews = [...(node?.querySelectorAll(".preview") || [])].map(pre => [pre.scrollLeft, pre.scrollTop]);
      const template = document.createElement("template");
      template.innerHTML = markup;
      const next = template.content.firstElementChild;
      next.dataset.taskKey = card.key;
      next.previousMarkup = markup;
      if (node) node.replaceWith(next);
      node = next;
      if (!node.isConnected) container.insertBefore(node, container.children[i] || null);
      node.querySelectorAll(".preview").forEach((pre,j) => { if (previews[j]) pre.scrollTo(...previews[j]); });
    }
    if (node !== container.children[i]) container.insertBefore(node, container.children[i] || null);
  }
  for (const unused of old.values()) unused.remove();
  if (focus && !focus.isConnected && focus.dataset.task && focus.dataset.action) {
    container.querySelector(`[data-task="${CSS.escape(focus.dataset.task)}"][data-action="${CSS.escape(focus.dataset.action)}"]`)?.focus({preventScroll:true});
  }
}

function taskCard(card, server) {
  const progress = card.progress || {};
  const completed = progress.completed ? progress.total_epochs : Math.max(0, Number(progress.epoch || 1) - 1);
  const level = ["success", "warning", "error", "idle"].includes(card.level) ? card.level : "warning";
  let memory = "显存待核验";
  if (!card.alive) memory = "显存 —（已退出）";
  else if (card.gpu_memory_mb != null) memory = `显存 ${number(card.gpu_memory_mb / 1024, 2)} GiB`;
  else if (progress.peak_memory_bytes != null) memory = `日志显存峰值 ${number(progress.peak_memory_bytes / 1024 ** 3, 2)} GiB`;
  const rawEpoch = progress.raw_epoch != null && progress.raw_epoch !== progress.epoch ? `（日志 ${number(progress.raw_epoch)}）` : "";
  return `<article class="task-card ${level}"><div class="task-header"><h3>${escapeHtml(card.name)}</h3><span class="task-status">${escapeHtml(card.status)}</span></div>
    <div class="task-meta"><span>PID ${escapeHtml(card.pid)}</span><span>用户 ${escapeHtml(card.user || "—")}</span><span>GPU ${(card.gpu_indices || []).map((index) => `#${escapeHtml(index)}`).join(", ") || "待确认"}</span><span>${memory}</span><span>最近进展 ${clock(card.advanced_at)}</span></div>
    <div class="task-meta"><span>开始 ${dateTime(card.started_at)}</span><span>已运行 ${elapsed(card.started_at, card.last_alive_at)}</span>${card.tmux_session ? `<span>tmux ${escapeHtml(card.tmux_session)}</span>` : ""}</div>
    <div class="task-progress"><span class="subtle">Epoch ${number(progress.epoch)}${rawEpoch} / ${number(progress.total_epochs)} · Step ${number(progress.step)}${progress.total_steps ? ` / ${number(progress.total_steps)}` : ""}</span>${progress.total_epochs ? `<progress class="epoch-meter" max="${Number(progress.total_epochs)}" value="${completed}"></progress>` : ""}</div>
    ${metricLine("训练", progress.train)}${Object.entries(progress.tests || {}).map(([dataset, summary]) => metricLine(`测试 ${dataset}`, summary)).join("")}${Object.keys(progress.observations?.metrics || {}).length ? metricLine("其它指标", progress.observations) : ""}
    ${progress.phase === "unknown" ? `<pre class="preview">${escapeHtml(card.preview || "没有可读输出")}</pre>` : ""}${progress.error ? `<pre class="preview error-text">${escapeHtml(progress.error)}</pre>` : ""}
    <div class="task-actions"><span class="subtle ${String(card.rule_status).includes("不适用") ? "warning-text" : ""}">${escapeHtml(card.rule_status || "默认监控")}</span><div class="actions-group">${button("ai-explain", "生成 / 更新规则", `data-task="${escapeHtml(card.key)}"`)}${button("training-log", "训练原日志", `data-task="${escapeHtml(card.key)}"`)}</div></div></article>`;
}

function settingsPage() {
  const tabs = [["monitor", "AutoDL 监控"], ["servers", "服务器连接"], ["ai", "AI 规则"], ["usage", "用量与消费"], ["icon", "应用图标"]];
  return `<label class="settings-search">查找设置 <input id="settings-search" type="search" value="${escapeHtml(state.settingsQuery)}" placeholder="监控、SSH、密钥、费用…" /></label><div class="settings-tabs" role="tablist">${tabs.map(([id, label]) => `<button type="button" role="tab" aria-selected="${state.settingsTab === id}" class="tab-button ${state.settingsTab === id ? "active" : ""}" data-settings="${id}" data-keywords="${({monitor:"GPU Telemetry 密码 电源 开机 外观 主题",servers:"主机 SSH 固定 路径 NAS 共享 外网 探测 网址 代理 Clash",ai:"模型 密钥 接口 计价 提示词",usage:"Token 账本 费用",icon:"快捷方式 ICO"})[id]}">${label}</button>`).join("")}</div><div class="settings-content" id="settings-content"></div>`;
}

function monitorSettings(snapshot) {
  const preferences = snapshot.preferences || {};
  const telemetry = preferences.telemetry || {};
  return `<form id="monitor-form"><section class="form-section"><h2>监控与调度</h2><div class="form-grid">${field("monitor-user", "本人用户名", preferences.user)}${field("monitor-poll", "采样间隔 / 秒", preferences.poll || 60, "number", 'min="1" required')}
    ${check("monitor-live", "启用真实自动开机（会产生费用）", preferences.live)}${check("monitor-convert", "关闭本账号全部无卡实例（会中断实例）", preferences.convert_no_gpu)}</div><p class="form-note">已运行的监控沿用启动时配置，保存后下次启动生效。</p><div class="form-actions"><button class="primary" type="submit">保存监控设置</button></div></section></form>
    <form id="telemetry-form"><section class="form-section"><h2>GPU 采集站</h2><div class="form-grid">${field("telemetry-endpoint", "API 地址", telemetry.endpoint || "", "url")}${select("telemetry-mode", "认证方式", [["form", "站点密码登录（/login）"], ["basic", "HTTP Basic"]], telemetry.auth_mode || "form")}${field("telemetry-user", "用户名（Basic）", telemetry.username)}${field("telemetry-password", "站点密码", "", "password", 'autocomplete="new-password" placeholder="留空保留已保存密码"')}${check("telemetry-enabled", "启用站点密码认证", telemetry.password_auth)}</div><p class="form-note">密码保存在 Windows 凭据管理器，输入新密码后启用认证。保存完成后刷新服务器核验。</p></section>
    <div class="toolbar">${button("telemetry-delete-password", "删除此站点密码", 'class="quiet danger"')}<button type="submit">保存采集站</button></div></form>
    <section class="form-section"><h2>外观</h2><div class="form-grid">${select("theme-choice", "界面主题", [["dark", "深色"], ["light", "浅色"]], snapshot.theme || "dark")}</div></section>`;
}

function serverSettings(snapshot) {
  const servers = snapshot.servers || [];
  const existing = servers.find((server) => server.id === state.editingServer);
  const server = existing || { id: "", name: "", ssh_alias: "", python: "python3", project: "", entry: "", internet_url: snapshot.default_internet_url, internet_proxy: "", scripts: "train.py,trainer.py,train_*.py", stalled_minutes: 120, pinned: false };
  return `<div class="server-layout"><div class="server-list">${servers.map((item) => `<button type="button" class="${item.id === state.editingServer ? "active" : ""}" data-edit-server="${escapeHtml(item.id)}">${escapeHtml(item.name)}</button>`).join("")}${button("new-server", "＋ 添加服务器", 'class="add-server"')}</div><div><h2 class="form-section">${existing ? escapeHtml(existing.name) : "添加服务器"}</h2><form id="server-form" data-server="${escapeHtml(server.id)}"><div class="form-grid">${field("server-name", "显示名称", server.name, "text", "required")}${field("server-alias", "SSH 别名", server.ssh_alias, "text", "required")}${field("server-python", "远程 Python", server.python, "text", "required")}${field("server-project", "远程项目目录", server.project, "text", 'placeholder="可选，远程绝对路径"')}
    ${field("server-internet-url", "外网探测网址", server.internet_url, "url", "required")}
    ${field("server-internet-proxy", "远端 HTTP 代理", server.internet_proxy || "", "url", 'placeholder="http://127.0.0.1:7890（可选）"')}${field("server-nas-path", "NAS 共享目录", server.nas_path, "text", 'placeholder="/mnt/nas，留空跳过"')}${field("server-entry", "AutoDL 入口", server.entry, "text", 'placeholder="可选，例如 autodl-203-1"')}${field("server-scripts", "脚本 / 通配符", server.scripts, "text", "required")}${field("server-stalled", "无进展提醒 / 分钟", server.stalled_minutes, "number", 'min="1" required')}${check("server-pinned", "固定在导航栏", server.pinned)}</div><p class="form-note">代理地址按该 SSH 服务器的网络填写，留空使用默认网络。网址和代理单独保存后在下一次检查生效。SSH 连接修改在下次启动监控时生效。NAS 使用远程 Linux 绝对路径。</p><div class="form-actions">${existing ? button("open-server", "打开训练页") + button("delete-server", "删除服务器", 'class="danger"') : ""}<button type="submit" class="primary">保存连接</button></div></form></div></div>`;
}

function aiSettingsForm(config, hasKey) {
  const pricing = config.pricing?.base_url === config.base_url && config.pricing.model === config.model ? config.pricing : {};
  return `<form id="ai-form"><section class="form-section"><h2>全局模型接口</h2><div class="form-grid">${field("ai-base", "API 基础地址", config.base_url || "https://api.openai.com/v1", "url", "required")}${select("ai-protocol", "接口协议", [["responses", "Responses"], ["chat", "Chat Completions"]], config.protocol || "responses")}${field("ai-model", "模型 ID", config.model || "", "text", "required")}${select("ai-tier", "响应等级", [["flex", "Flex"], ["default", "Standard"]], config.service_tier || "flex")}${check("ai-auto", "新训练自动生成监控规则（每任务一次，会外发日志并产生费用）", config.auto_generate)}</div><p class="form-note">这些设置适用于所有服务器。保存完成后，生成规则时才会调用模型。</p></section>
    <section class="form-section"><h2>规则生成指令</h2><div class="form-grid">${field("ai-output", "输出预算 / Token（含推理）", config.max_output_tokens, "number", 'min="1" step="1" required')}${field("ai-max", "日志字符预算", config.max_log_chars || 200000, "number", 'min="1000" max="2000000" required')}<label for="ai-prompt">全局提示词</label><textarea id="ai-prompt" rows="7" required>${escapeHtml(config.prompt || "")}</textarea></div><p class="form-note">专用规则在本地复用于后续采样。手动发送前显示所选训练原日志，超出预算时明确拒绝。</p></section>
    <div class="form-actions"><button type="submit" class="primary">保存模型与规则设置</button></div></form>
    <form id="ai-key-form" data-base="${escapeHtml(config.base_url)}"><section class="form-section"><h2>接口密钥</h2><p class="detail-meta">${escapeHtml(config.base_url)}</p><div class="form-grid">${field("ai-key", "API 密钥", "", "password", `autocomplete="new-password" placeholder="${hasKey ? "留空保留此地址的已存密钥" : "输入自己的 API 密钥"}"`)}</div><div class="form-actions">${button("ai-delete-key", "删除此地址密钥", 'class="quiet danger"')}<button type="submit">替换密钥</button></div></section></form>
    <form id="pricing-form" data-base="${escapeHtml(config.base_url)}" data-model="${escapeHtml(config.model)}"><section class="form-section"><h2>估计消费单价</h2><p class="detail-meta">${escapeHtml(config.base_url)} · ${escapeHtml(config.model || "请先保存模型")}</p><div class="form-grid">${select("price-currency", "原币", [["USD", "USD · 美元"], ["CNY", "CNY · 人民币"]], pricing.currency || "USD")}${field("price-input", "输入 / 百万 Token", pricing.input ?? "", "number", 'min="0" step="any"')}${field("price-output", "输出 / 百万 Token", pricing.output ?? "", "number", 'min="0" step="any"')}${field("price-cached", "缓存命中 / 百万", pricing.cached ?? "", "number", 'min="0" step="any"')}${field("price-write", "缓存写入 / 百万", pricing.write ?? "", "number", 'min="0" step="any"')}${field("price-flex", "Flex 系数", pricing.flex_multiplier ?? "", "number", 'min="0.001" step="any"')}${field("price-cny", "美元 / 人民币汇率", pricing.usd_cny ?? "", "number", 'min="0.001" step="any"')}</div><p class="form-note">按服务商原币记录估算消费，汇率用于将美元折合人民币。</p></section><div class="form-actions"><button type="submit">保存计价</button></div></form>`;
}

function formKey(form) {
  return JSON.stringify([form.id, form.dataset.server || "", form.dataset.base || "", form.dataset.model || ""]);
}
function rememberEdit(input) {
  const form = input.closest("#settings-content form");
  if (!form || !input.id || (input.id === "server-pinned" && form.dataset.server)) return;
  const key = formKey(form);
  const draft = state.drafts.get(key) || { form, fields: new Set(), tab: state.settingsTab, serverId: state.editingServer };
  draft.fields.add(input.id);
  state.drafts.set(key, draft);
}
function renderSettings() {
  if (!$("#settings-search")) $("#page").innerHTML = settingsPage();
  const query = state.settingsQuery.trim().toLowerCase();
  const tabs = [...document.querySelectorAll("[data-settings]")];
  for (const tab of tabs) {
    tab.hidden = !(tab.textContent + " " + tab.dataset.keywords).toLowerCase().includes(query);
  }
  const selected = tabs.find(tab => !tab.hidden && tab.dataset.settings === state.settingsTab) || tabs.find(tab => !tab.hidden);
  for (const tab of tabs) {
    tab.setAttribute("aria-selected", String(tab === selected));
    tab.classList.toggle("active", tab === selected);
  }
  const content = $("#settings-content");
  if (!selected) {
    if (state.renderingKey !== "settings:empty") content.innerHTML = empty("没有匹配的设置", "可按 SSH、密钥、费用或图标查找。");
    state.renderingKey = "settings:empty";
    return;
  }
  const tab = selected.dataset.settings;
  if (state.settingsTab !== tab) {
    state.settingsTab = tab;
    state.viewGeneration++;
    void refresh();
  }
  if (state.settingsLoaded !== tab) {
    state.renderingKey = "settings:loading";
    content.innerHTML = empty("正在读取设置");
    return;
  }
  if (state.renderingKey !== "settings:" + tab) {
    state.renderingKey = "settings:" + tab;
    void renderSettingsContent();
  }
  const remove = $('[data-action="delete-server"]', content);
  if (remove) {
    const status = state.snapshot.servers.find(item => item.id === remove.form.dataset.server)?.status;
    remove.disabled = !status || status.active || status.busy || status.closing;
    remove.title = remove.disabled ? "等待此服务器停止监控并完成收尾" : "";
  }
}
async function renderSettingsContent() {
  const target = $("#settings-content");
  if (!target || !state.snapshot || state.renderingKey !== "settings:" + state.settingsTab) return;
  // 忽略跨标签、筛选为空及重新进入设置页之前发出的旧异步响应。
  const revision = target.contentRevision = (target.contentRevision || 0) + 1;
  const tab = state.settingsTab;
  const current = () => target.isConnected && target.contentRevision === revision && state.renderingKey === "settings:" + tab;
  if (state.settingsTab === "monitor") target.innerHTML = monitorSettings(state.snapshot);
  if (state.settingsTab === "servers") target.innerHTML = serverSettings(state.snapshot);
  if (state.settingsTab === "ai") {
    target.innerHTML = empty("正在读取 AI 设置");
    try {
      const response = await call("ai.settings");
      if (!current()) return;
      state.aiSettings = response.settings || response.config || response;
      target.innerHTML = `${response.error ? `<p class="warning-text form-section">${escapeHtml(response.error)}</p>` : ""}${aiSettingsForm(state.aiSettings, response.has_key || response.key_saved)}`;
    } catch (_) { if (current()) target.innerHTML = empty("AI 设置读取失败", "请检查底部错误信息后重新打开此页。"); }
  }
  if (state.settingsTab === "usage") {
    target.innerHTML = empty("正在读取用量账本");
    try {
      const usage = await call("ai.usage");
      if (!current()) return;
      renderUsage(target, usage);
    } catch (_) { if (current()) target.innerHTML = empty("用量读取失败"); }
  }
  if (state.settingsTab === "icon") {
    const icon = state.snapshot.icon || {};
    target.innerHTML = `<section class="panel"><div class="panel-header"><h2>应用程序图标</h2></div><div class="panel-content"><p>使用项目默认图标，或导入自己的 ICO / PNG。</p><p class="detail-meta top-gap">${escapeHtml(icon.path || icon.message || "项目默认图标")}</p><div class="toolbar">${button("icon-import", "选择图标", 'class="primary"')}${button("icon-reset", "恢复项目默认")}${button("icon-shortcut", "导出启动快捷方式")}</div><p class="form-note">ICO 保留作者提供的全部尺寸。窗口与磁盘 EXE 图标由各自入口加载。</p></div></section>`;
  }
  // 只恢复本窗口里编辑过的字段；其他项使用刚从后台读取的值。
  for (const form of target.querySelectorAll("form")) {
    const draft = state.drafts.get(formKey(form));
    if (!draft) continue;
    for (const id of draft.fields) {
      const old = draft.form.elements.namedItem(id), input = form.elements.namedItem(id);
      if (!old || !input) continue;
      if (input.type === "checkbox") input.checked = old.checked;
      else input.value = old.value;
    }
    draft.form = form;
  }
}

function renderUsage(target, usage) {
  target.innerHTML = `<div class="toolbar"><h2>Token 与估计消费</h2><span class="spacer"></span>${button("usage-refresh", "刷新用量")}</div><pre class="detail-pre wrap-pre">${escapeHtml(usage.summary)}</pre>`;
}

const NETWORK_COLUMNS = ["调用用途", "传输 / 上层", "请求网址 / SSH 目标", "状态", "进程 / PID", "源地址", "目标地址", "归因依据", "首次观测", "已观测时长"];
const networkCollator = new Intl.Collator("zh-CN", { numeric: true });
const SOCKET_STATES = { ESTABLISHED:"已建立（TCP）", SYN_SENT:"正在连接", SYN_RECEIVED:"等待握手", SYN_RCVD:"等待握手",
  LISTEN:"监听", CLOSE_WAIT:"对端已关闭，待本机关闭", FIN_WAIT1:"等待关闭确认", FIN_WAIT2:"等待对端关闭",
  CLOSING:"双方正在关闭", LAST_ACK:"等待最后确认", TIME_WAIT:"关闭后等待回收", CLOSED:"已关闭（TCP）", DELETE_TCB:"待删除", BOUND:"本机已绑定" };

function networkRow(record, snapshotError) {
  const closed = record.closed_at != null;
  const stale = !closed && (snapshotError || record.state === "UNKNOWN");
  const end = record.closed_at ?? record.last_seen;
  const duration = record.first_seen && end ? end - record.first_seen : null;
  const cells = [
    record.purpose || record.process_name,
    `${record.protocol} / ${record.application_protocol || "未核对"}${[1,2].includes(record.attribution_strength) ? "（候选）" : ""}`,
    record.request_urls?.[0] || record.logical_target || "未核对",
    closed ? "未再观察到" : stale ? "本轮未核实 · 上次观测" : SOCKET_STATES[record.state] || record.state,
    `${record.process_name} (${record.pid})`, endpoint(record.local_address, record.local_port),
    endpoint(record.remote_address, record.remote_port), record.attribution || "仅系统连接表",
    dateTime(record.first_seen), elapsed(record.first_seen, end),
  ];
  return { record, cells, stale, duration };
}

function updateNetworkRows(body, rows) {
  const old = new Map([...body.rows].map(node => [node.dataset.networkId, node]));
  const focused = document.activeElement?.dataset.networkId;
  for (const [i,{record,cells,stale}] of rows.entries()) {
    let node = old.get(record.id);
    if (!node) {
      node = document.createElement("tr");
      node.className = "network-row";
      node.dataset.networkId = record.id;
      node.tabIndex = 0;
      for (const _ of cells) node.insertCell();
      node.cells[2].className = "service";
    }
    old.delete(record.id);
    node.classList.toggle("stale", stale);
    cells.forEach((value,index) => {
      const cell = node.cells[index], text = String(value ?? "");
      if (cell.textContent !== text) cell.textContent = text;
    });
    const urls = record.request_urls?.join("\n") || cells[2];
    if (node.cells[2].title !== urls) node.cells[2].title = urls;
    if (body.rows[i] !== node) body.insertBefore(node, body.rows[i] || null);
  }
  for (const unused of old.values()) unused.remove();
  if (focused && document.activeElement?.dataset.networkId !== focused) {
    body.querySelector(`[data-network-id="${CSS.escape(focused)}"]`)?.focus({preventScroll:true});
  }
}

function renderNetwork() {
  const page = $("#page");
  if (!$("#network-view", page)) {
    page.innerHTML = `<div class="toolbar"><select id="network-view" aria-label="连接记录范围"><option value="current">当前记录</option><option value="closed">未再观察到</option><option value="all">全部记录</option></select><input id="network-filter" class="filter-input" placeholder="筛选用途、网址、进程或地址" aria-label="筛选网络连接"><label><input id="network-auto" type="checkbox"> 每 3 秒刷新</label>${button("network-refresh", "立即刷新")}</div>
      <div id="network-summary" class="inline-status"></div><p id="network-errors" class="warning-text top-gap" role="status" hidden></p>
      <section class="panel top-gap"><div class="panel-header"><h2>本实例连接</h2><span class="subtle">系统表与请求观测</span></div><div class="table-scroll network-table"><table><thead><tr>${NETWORK_COLUMNS.map((name,index)=>`<th scope="col"><button type="button" data-network-sort="${index}">${name}</button></th>`).join("")}</tr></thead><tbody></tbody></table><div id="network-empty"></div></div></section>
      <details class="panel network-note"><summary>服务地址与请求观测</summary><div class="table-scroll top-gap"><table><thead><tr><th>用途</th><th>协议</th><th>配置地址</th></tr></thead><tbody id="network-targets"></tbody></table></div>
      <div id="network-requests" class="table-scroll top-gap"><table><thead><tr><th>请求用途</th><th>PID</th><th>已观测请求网址</th><th>最近观测</th></tr></thead><tbody></tbody></table></div>
      <p class="top-gap">配置地址与逐连接请求证据分别显示。连接数按本机系统快照统计，HTTP 可复用 TCP，本机回环也显示 TCP。候选及未核对会明确标注。</p></details>`;
  }
  const snapshot = state.network;
  const table = $(".network-table", page);
  const display = JSON.stringify([state.networkFilter, state.networkView, state.networkAutomatic, state.networkSort, state.networkDescending, state.networkError]);
  if (table.snapshot === snapshot && table.display === display) return;
  table.snapshot = snapshot;
  table.display = display;
  $("#network-view").value = state.networkView;
  const input = $("#network-filter");
  if (input.value !== state.networkFilter) input.value = state.networkFilter;
  $("#network-auto").checked = state.networkAutomatic;
  const entries = snapshot?.entries || [];
  const query = state.networkFilter.trim().toLocaleLowerCase();
  const counts = { remote: 0, internal: 0, listener: 0, udp: 0 };
  let staleCount = 0, closedCount = 0;
  const rows = entries.map(entry => networkRow(entry, Boolean(state.networkError))).filter(row => {
    const closed = row.record.closed_at != null;
    if (closed) closedCount++;
    else if (row.stale) staleCount++;
    else if (Object.hasOwn(counts, row.record.classification)) counts[row.record.classification]++;
    return (state.networkView === "all" || closed === (state.networkView === "closed")) &&
      (!query || row.cells.concat(row.record.request_urls || []).join(" ").toLocaleLowerCase().includes(query));
  });
  const index = state.networkSort;
  if (index !== null) {
    const sortValue = row => index === 4 ? row.record.pid : index === 8 ? row.record.first_seen : index === 9 ? row.duration : row.cells[index];
    rows.sort((left, right) => {
      const a = sortValue(left), b = sortValue(right);
      // 未知时长始终排在有证据的时长之后。
      if (a == null || b == null) return Number(a == null) - Number(b == null);
      const order = typeof a === "number" ? a - b : networkCollator.compare(a, b);
      return state.networkDescending ? -order : order;
    });
  }
  for (const [i,th] of [...table.querySelectorAll("th")].entries()) {
    if (i === index) th.setAttribute("aria-sort", state.networkDescending ? "descending" : "ascending");
    else th.removeAttribute("aria-sort");
  }
  const errors = [state.networkError, ...(snapshot?.errors || [])].filter(Boolean);
  const warning = $("#network-errors");
  warning.hidden = !errors.length;
  warning.textContent = errors.join(" · ");
  const known = counts.remote + counts.internal + counts.listener + counts.udp;
  const summary = errors.length && !known ? "当前连接数未核实" : `远端 TCP ${counts.remote} · 回环 TCP ${counts.internal} · 监听 ${counts.listener} · UDP ${counts.udp}`;
  $("#network-summary").textContent = snapshot || errors.length
    ? `${summary}${errors.length && known ? "（本轮已核实）" : ""} · 未再观察 ${closedCount}${staleCount ? ` · 本轮未核实 ${staleCount}` : ""} · 快照 ${clock(snapshot?.captured_at)}${snapshot?.elapsed_seconds != null ? ` · 读取 ${number(snapshot.elapsed_seconds, 3)} 秒` : ""}`
    : "正在读取本机连接";
  // 固定表格、表头和仍在本页的连接行，只修改本轮发生变化的单元格。
  updateNetworkRows($("tbody", table), rows);
  updateSection($("#network-empty"), rows.length ? "" : empty(errors.length && !entries.length ? "读表未完成，连接数未知" : snapshot ? "当前没有匹配记录" : "正在读取本机连接"));
  updateSection($("#network-targets"), (snapshot?.targets || []).map(t=>`<tr><td>${escapeHtml(t.purpose)}</td><td>${escapeHtml(t.kind)}</td><td>${escapeHtml(t.target)}</td></tr>`).join(""));
  const observations = [...new Map((snapshot?.observations || []).map(item => [`${item.pid}/${item.url}`, item])).values()];
  $("#network-requests").hidden = !observations.length;
  updateSection($("#network-requests tbody"), observations.map(item=>`<tr><td>${escapeHtml(item.purpose)}</td><td>${escapeHtml(item.pid)}</td><td>${escapeHtml(item.url)}</td><td>${clock(item.observed_at)}</td></tr>`).join(""));
}

function endpoint(address, port) {
  if (!address) return "—";
  return `${String(address).includes(":") ? `[${address}]` : address}:${port}`;
}

function render() {
  const snapshot = state.snapshot;
  if (!snapshot || state.loadedView !== state.page) return;
  renderNavigation(snapshot);
  $("#version").textContent = `v${snapshot.app?.version || snapshot.version || ""}`;
  $("#backend-status").textContent = "Python 后台已就绪";
  $("#global-status").textContent = state.desktopMessage || snapshot.worker?.status || "后台就绪";
  const selected = selectedServer();
  const titles = { platform: "AutoDL 平台算力", logs: "监控日志", settings: "全局设置", network: "网络连接详情" };
  $("#page-title").textContent = titles[state.page] || selected?.name || "服务器";
  $("#eyebrow").textContent = selected ? "SSH 训练监控" : state.page === "settings" ? "配置与偏好" : "资源与训练";
  $("#page").classList.toggle("platform-page", state.page === "platform");
  if (state.page === "platform") return renderPlatform(snapshot);
  if (state.page === "logs") {
    if (!$(".full-logs")) $("#page").innerHTML = logsPage();
    updateLogOutput();
    return;
  }
  if (state.page === "settings") return renderSettings();
  if (state.page === "network") return renderNetwork();
  if (selected) return renderTraining(selected);
  $("#page").innerHTML = empty("服务器已移除", "在全局设置中添加连接。");
}

function refresh() {
  if (state.desktopClosing) return;
  if (state.refreshing) { state.refreshQueued = true; return state.refreshPromise; }
  state.refreshPromise = readPage();
  return state.refreshPromise;
}
async function readPage() {
  const generation = state.viewGeneration;
  const params = viewParams();
  state.refreshing = true;
  try {
    const snapshot = await api.invoke("snapshot", params);
    if (generation !== state.viewGeneration) return;
    state.loadedView = state.page;
    if (params.view === "settings") state.settingsLoaded = params.section;
    if (snapshot.platform) state.resourcePage = snapshot.platform.page;
    if (snapshot.log_batch) {
      const batch = snapshot.log_batch;
      state.logLines = (batch.reset ? batch.lines : state.logLines.concat(batch.lines)).slice(-batch.limit);
      state.logCursor = batch.cursor;
    }
    const oldTheme = state.snapshot?.theme;
    state.snapshot = snapshot;
    if (snapshot.theme !== oldTheme) applyTheme(snapshot.theme);
    render();
    if (snapshot.setupPending && !state.setupShown) {
      state.setupShown = true;
      await showBasicSetup();
    }
  } catch (error) {
    if (generation !== state.viewGeneration) return;
    $("#backend-status").textContent = "后台连接异常";
    $("#global-status").textContent = error.message || String(error);
    if (!state.snapshot || state.loadedView !== state.page) $("#page").innerHTML = empty("页面读取失败", error.message || String(error));
  } finally {
    state.refreshing = false;
    if (state.refreshQueued) { state.refreshQueued = false; return refresh(); }
  }
}

async function refreshNetwork() {
  if (state.page !== "network" || state.networkBusy || state.desktopClosing) return;
  const generation = state.viewGeneration;
  state.networkBusy = true;
  try {
    const snapshot = await api.invoke("network.snapshot");
    if (generation !== state.viewGeneration) return;
    state.network = snapshot;
    state.networkError = "";
  } catch (error) {
    // IPC 失败时保留最近快照，当前记录失去本轮核验证据。
    if (generation === state.viewGeneration) state.networkError = error.message || String(error);
  } finally {
    state.networkBusy = false;
    if (state.page === "network" && !state.desktopClosing) {
      if (generation === state.viewGeneration) render();
      else void refreshNetwork();  // 离开又返回时，旧操作结束后才为新页面读表。
    }
  }
}

function openDialog(title, content) {
  state.dialogGeneration += 1;
  $("#dialog-title").textContent = title;
  $("#dialog-content").innerHTML = content;
  if (!$("#detail-dialog").open) $("#detail-dialog").showModal();
}

async function showTrainingLog(server, card, explain = false) {
  const choices = (card.log_sources || []).map(source => source.path);
  if (card.log_path && !choices.includes(card.log_path)) choices.unshift(card.log_path);
  const picker = explain && choices.length
    ? `<div class="toolbar">${select("log-path", "训练日志", choices.map(path => [path, path]), card.log_path)}
        ${button("reload-log", "读取所选日志")}</div>` : "";
  const preview = explain
    ? `<textarea id="rule-source" aria-label="发送给AI的日志内容" spellcheck="false" hidden></textarea>
       <div class="form-actions">${button("generate-rule", "生成并应用规则（会产生费用）", 'class="primary" disabled')}</div>`
    : '<pre class="detail-pre" hidden></pre>';
  openDialog(`${card.name} · PID ${card.pid} · ${explain ? "生成监控规则" : "训练原日志"}`,
    `${picker}<p class="detail-meta"></p><p class="warning-text" role="status"></p>${preview}`);

  const dialog = $("#detail-dialog");
  const content = $("#dialog-content");
  const metadata = $(".detail-meta", content);
  const feedback = $('[role="status"]', content);
  const editor = $("#rule-source", content);
  const paths = $("#log-path", content);
  const reload = $('[data-action="reload-log"]', content);
  const generate = $('[data-action="generate-rule"]', content);
  const generation = state.dialogGeneration;
  const current = () => dialog.open && generation === state.dialogGeneration;
  const selectedPath = () => paths?.value || card.log_path || "";
  let loaded = null;

  function setBusy(working) {
    if (paths) paths.disabled = reload.disabled = working;
    if (!generate) return;
    const ready = !working && loaded?.full && loaded.path === selectedPath();
    generate.disabled = !ready || !editor.value.trim();
    editor.readOnly = !ready;
  }

  function updatePreview() {
    setBusy(false);
    feedback.textContent = editor.readOnly ? "请先读取所选日志，再核对待发送的内容。" : "";
    if (loaded) {
      const size = loaded.size == null ? "" : ` · 文件 ${number(loaded.size)} 字节`;
      const count = editor.value.length;
      metadata.textContent = `${loaded.path}${size} · 待发送 ${number(count)} 字符 · 约 ${number(Math.ceil(count / 4))} Token`;
    }
  }

  async function readLog() {
    const path = selectedPath();
    setBusy(true);
    feedback.textContent = explain ? "正在读取所选日志…" : "正在读取最近采样的日志片段…";
    try {
      const result = await call("training.log", { server_id: server.id, task_key: card.key, log_path: path, full: explain });
      if (!current()) return;
      if (explain) {
        if (!result.full || result.path !== path) throw new Error("返回的日志与所选文件不符，请重新读取。");
        loaded = result;
        editor.value = result.text;
        editor.hidden = false;
        updatePreview();
      } else {
        metadata.textContent = [result.path, result.note].filter(Boolean).join(" · ");
        feedback.textContent = "";
        const output = $("pre", content);
        output.textContent = result.text || "没有可读日志";
        output.hidden = false;
      }
    } catch (error) {
      if (!current()) return;
      loaded = null;
      feedback.textContent = error.message || String(error);
    } finally {
      if (current()) setBusy(false);
    }
  }

  paths?.addEventListener("change", updatePreview);
  reload?.addEventListener("click", readLog);
  editor?.addEventListener("input", updatePreview);
  generate?.addEventListener("click", async () => {
    // 选择、预览和二次确认绑定同一文件。读取失败或对话框已切换时禁止发送。
    if (!loaded?.full || loaded.path !== selectedPath()) return;
    const source = editor.value;
    setBusy(true);
    try {
      const { settings } = await call("ai.settings");
      if (!current()) return;
      const scope = { base_url: settings.base_url, model: settings.model, protocol: settings.protocol,
        service_tier: settings.service_tier, max_output_tokens: settings.max_output_tokens };
      const confirmed = await confirmAction("生成并应用监控规则",
        `${server.name} · PID ${card.pid}\n${loaded.path}\n${scope.base_url} · ${scope.model} · ${scope.service_tier} · 输出上限 ${scope.max_output_tokens} Token\n确认发送所选 ${number(source.length)} 字符日志？新请求可能产生费用。`);
      if (!confirmed || !current()) return;
      const outcome = await call("ai.generate", { server_id: server.id, task_key: card.key, log_path: loaded.path, source,
        log_identity: loaded.card.log_identity, confirmed_settings: scope, confirmed: true });
      if (!current()) return;
      toast(outcome.message);
      dialog.close();
      await refresh();
    } catch (error) {
      if (current()) feedback.textContent = error.message || String(error);
    } finally {
      if (current()) setBusy(false);
    }
  });
  await readLog();
}

function selectedServer() {
  return state.snapshot?.servers?.find((server) => "server:" + server.id === state.page);
}

// 全局事件委托保持表格刷新后的按钮可用，表单在后台状态轮询时保持用户输入。
document.addEventListener("click", async (event) => {
  const target = event.target.closest("button,[data-network-id]");
  if (!target || target.disabled) return;
  if (state.desktopClosing && target.id !== "dialog-close") return;
  try {
    if (target.dataset.page) return navigate(target.dataset.page);
    if (target.dataset.settings) {
      if (target.dataset.settings === state.settingsTab) return;
      state.settingsTab = target.dataset.settings;
      state.viewGeneration++;
      renderSettings();
      return refresh();
    }
    if (target.dataset.editServer) {
      state.editingServer = target.dataset.editServer;
      return renderSettingsContent();
    }
    if (target.dataset.networkSort != null) {
      const index = Number(target.dataset.networkSort);
      state.networkDescending = state.networkSort === index && !state.networkDescending;
      state.networkSort = index;
      return renderNetwork();
    }
    if (target.dataset.networkId) {
      const record = state.network.entries.find((item) => item.id === target.dataset.networkId);
      const row = networkRow(record, Boolean(state.networkError));
      const details = [`用途 ${record.purpose || "—"}`, `进程 ${record.process_name} · PID ${record.pid}`, `协议 ${record.protocol} / ${record.application_protocol || "未核对"}`, `状态 ${row.cells[3]}`, `源地址 ${endpoint(record.local_address, record.local_port)}`, `目标地址 ${endpoint(record.remote_address, record.remote_port)}`, `归因 ${record.attribution || "仅系统表"}`, `首次观察 ${dateTime(record.first_seen)}`, `最近观察 ${dateTime(record.last_seen)}`, `已观察 ${row.cells[9]}`, record.network_hint || "", ...(record.request_urls || [])];
      return openDialog("连接详情", `<pre class="detail-pre">${escapeHtml(details.filter(Boolean).join("\n"))}</pre>`);
    }
    const action = target.dataset.action;
    if (action === "open-logs") return navigate("logs");
    if (action === "latest-logs") { state.jumpToLatest = true; state.renderingKey = ""; return await refresh(); }
    if (action === "toggle-recent") {
      state.showRecent = !state.showRecent;
      state.viewGeneration++;
      render();
      return await refresh();
    }
    if (action === "prev-resources" || action === "next-resources") {
      state.resourcePage += action === "prev-resources" ? -1 : 1;
      state.viewGeneration++; return await refresh();
    }
    if (action === "gpu-detail") {
      const host = state.snapshot.platform.hosts.find(item => item.entry === target.dataset.host);
      const gpu = host?.rows.find(item => String(item.gpu_index) === target.dataset.gpu);
      if (!gpu) return;
      const values = [["显存占用", gpu.used_mb == null ? "—" : number(gpu.used_mb / 1024, 2) + " / " + number(gpu.total_mb / 1024, 2) + " GiB"], ["GPU 利用率", gpu.util_pct == null ? "—" : number(gpu.util_pct) + "%"], ["采样时间", dateTime(gpu.observed_at)], ["采样状态", gpu.state], ["来源", gpu.physical ? "物理主机 Telemetry" : "入口 Telemetry"]];
      return openDialog(host.entry + " · GPU #" + gpu.gpu_index, `<dl class="gpu-details">${values.map(([name, value]) => `<dt>${name}</dt><dd>${escapeHtml(value)}</dd>`).join("")}</dl>`);
    }
    if (action === "setup-skip") return await finishSetup(false);
    if (action === "update-check") return await checkUpdates();
    if (action === "update-install") return await requestUpdate();
    const server = selectedServer();
    if (action === "monitor-start") {
      state.monitorEntry = $("#monitor-entry").value;
      const entry = state.monitorEntry;
      const plan = await call("monitor.plan", { entry });
      if (plan.live) {
        const candidates = plan.release_candidates.map(row => row.entry + " · " + row.instance_uuid);
        const action = plan.convert_no_gpu ? "启动目标实例，本次可关闭的无卡实例：" + (candidates.length ? "\n" + candidates.join("\n") : "无") : "启动目标实例";
        if (!await confirmAction("确认电源监控", `${action}，可能产生费用。\n平台 ${plan.platform}\n租户 ${plan.account.tenant_uuid} · 账号 ${plan.account.user_uuid}\n${entry} · 实例 ${plan.instance_uuid} · 模式 ${plan.mode}\n占用用户名 ${plan.user} · 每 ${plan.poll} 秒采样`)) return;
      }
      await call("preferences.save", { preferences: { entry } });
      await call("monitor.start", { entry, confirmed_power: plan.live ? plan : null }, target);
    }
    if (action === "monitor-stop") await call("monitor.stop", {}, target);
    if (action === "platform-refresh") await call("monitor.refresh", {}, target);
    if (action === "login-start") await call("login.start", {}, target);
    if (action === "login-finish") {
      target.textContent = "正在关闭 Edge…";
      target.disabled = true;
      try {
        await call("login.finish");
      } catch (error) {
        target.textContent = "完成登录并关闭窗口";
        target.disabled = false;
        throw error;
      }
    }
    if (action === "training-start") {
      const interval = $("#training-interval"), submitted = interval.value;
      await call("training.start", { server_id: server.id, interval: Number(submitted) }, target);
      interval.defaultValue = submitted;
    }
    if (action === "training-stop") await call("training.stop", { server_id: server.id }, target);
    if (action === "training-check-health") await call("training.check_health", { server_id: server.id }, target);
    if (action === "training-health-report") return openHealthReport(server);
    if (action === "server-settings") {
      state.editingServer = server.id;
      state.settingsTab = "servers";
      state.settingsQuery = "";
      return navigate("settings");
    }
    if (action === "hide-server") {
      state.temporaryServers.delete(server.id);
      return navigate("platform");
    }
    if (action === "toggle-history") {
      if (state.showHistory.has(server.id)) state.showHistory.delete(server.id);
      else state.showHistory.add(server.id);
      state.viewGeneration++;
      return await refresh();
    }
    if (action === "training-log" || action === "ai-explain") {
      const card = server.snapshot.cards.find((item) => item.key === target.dataset.task);
      return await showTrainingLog(server, card, action === "ai-explain");
    }
    if (action === "new-server" || action === "add-server") {
      state.editingServer = null;
      state.settingsTab = "servers";
      if (state.page !== "settings") state.settingsQuery = "";
      if (state.page !== "settings") return navigate("settings");
      return renderSettingsContent();
    }
    if (action === "open-server") {
      state.temporaryServers.add(state.editingServer);
      return navigate("server:" + state.editingServer);
    }
    if (action === "delete-server") {
      const saved = state.snapshot.servers.find(item => item.id === target.form.dataset.server);
      if (!saved) return;
      const confirmed = { id: saved.id, name: saved.name, ssh_alias: saved.ssh_alias };
      if (!await confirmAction("删除服务器连接", `从本机移除「${saved.name}」及其导航入口？\nSSH 别名 ${saved.ssh_alias}\n服务器上的训练、已存规则和用量记录继续保留。`)) return;
      await call("servers.delete", { server_id: saved.id, confirmed }, target);
      state.temporaryServers.delete(saved.id);
      state.showHistory.delete(saved.id);
      for (const [key, draft] of state.drafts) {
        if (draft.tab === "servers" && draft.serverId === saved.id) state.drafts.delete(key);
      }
      if (state.editingServer === saved.id) state.editingServer = null;
      await refresh();
      if (state.page === "settings" && state.settingsTab === "servers") await renderSettingsContent();
      return toast("服务器连接已删除。");
    }
    if (action === "network-refresh") return await refreshNetwork();
    if (action === "usage-refresh") return await renderSettingsContent();
    if (action === "telemetry-delete-password") {
      const endpoint = $("#telemetry-endpoint").value.trim();
      if (!await confirmAction("删除采集站密码", "确认删除当前站点在 Windows 凭据管理器中保存的密码？")) return;
      await call("telemetry.delete_password", { endpoint }, target);
      toast("此站点密码已删除。");
    }
    if (action === "ai-delete-key") {
      if (!await confirmAction("删除 API 密钥", "确认删除当前接口地址已保存的 API 密钥？")) return;
      await call("ai.delete_key", { base_url: target.form.dataset.base }, target);
      toast("此地址密钥已删除。");
      return renderSettingsContent();
    }
    if (action === "icon-import") {
      const path = await api.chooseFile({ kind: "icon" });
      if (!path) return;
      await call("icon.import", { path }, target);
      toast("图标已导入。");
    }
    if (action === "icon-reset") {
      await call("icon.reset", {}, target);
      toast("已恢复项目默认图标。");
    }
    if (action === "icon-shortcut") {
      const path = await api.chooseFile({ kind: "shortcut" });
      if (!path) return;
      await call("icon.shortcut", { path }, target);
      toast("启动快捷方式已导出。");
    }
    if (action) await refresh();
    if (action?.startsWith("icon-")) renderSettingsContent();
  } catch (_) { /* call已显示具体错误，保留页面和输入供用户修正。 */ }
});

async function saveSettingsForm(form, submitter = null) {
  if (state.desktopClosing) return false;
  const val = id => form.elements.namedItem(id).value;
  const checked = id => form.elements.namedItem(id).checked;
  const key = formKey(form);
  try {
    if (form.id === "basic-setup-form") return await finishSetup(true);
    if (form.id === "monitor-form") {
      const live = checked("monitor-live");
      if (live && !form.elements.namedItem("monitor-live").defaultChecked && !await confirmAction("启用真实自动开机", "保存后，下次启动监控并确认时可以执行电源操作。")) return false;
      await call("preferences.save", { preferences: { user: val("monitor-user").trim(), poll: val("monitor-poll"),
        live, convert_no_gpu: live && checked("monitor-convert") } }, submitter);
      toast("已保存，下次启动监控时生效。");
    } else if (form.id === "telemetry-form") {
      await call("preferences.save", { preferences: { telemetry: {
        endpoint: val("telemetry-endpoint").trim(), username: val("telemetry-user").trim(),
        auth_mode: val("telemetry-mode"), password_auth: checked("telemetry-enabled") || Boolean(val("telemetry-password")),
        password: val("telemetry-password") } } }, submitter);
      form.elements.namedItem("telemetry-password").value = "";
      toast("采集站设置已保存。");
    } else if (form.id === "server-form") {
      const server = { id: form.dataset.server || crypto.randomUUID(), name: val("server-name").trim(), ssh_alias: val("server-alias").trim(),
        python: val("server-python").trim(), project: val("server-project").trim(), internet_url: val("server-internet-url").trim(), internet_proxy: val("server-internet-proxy").trim(), nas_path: val("server-nas-path").trim(), entry: val("server-entry").trim(),
        scripts: val("server-scripts").trim(), stalled_minutes: Number(val("server-stalled")) };
      if (!form.dataset.server) server.pinned = checked("server-pinned");
      await call("servers.save", { server }, submitter);
      if (form.isConnected) state.editingServer = server.id;
      toast("服务器连接已保存。");
    } else if (form.id === "ai-form") {
      const settings = { base_url: val("ai-base").trim(), protocol: val("ai-protocol"), model: val("ai-model").trim(),
        service_tier: val("ai-tier"), auto_generate: checked("ai-auto"), prompt: val("ai-prompt"), max_log_chars: Number(val("ai-max")), max_output_tokens: Number(val("ai-output")) };
      if (settings.auto_generate && !form.elements.namedItem("ai-auto").defaultChecked && !await confirmAction("自动生成训练规则", "新任务会向 AI 接口发送日志并产生费用。确认开启？")) return false;
      await call("ai.save", { settings }, submitter);
      toast("模型与规则设置已保存。");
    } else if (form.id === "pricing-form") {
      const pricing = { model: form.dataset.model, base_url: form.dataset.base, currency: val("price-currency") };
      for (const [field, id] of [["input", "price-input"], ["output", "price-output"], ["cached", "price-cached"], ["write", "price-write"], ["flex_multiplier", "price-flex"], ["usd_cny", "price-cny"]]) {
        pricing[field] = val(id) === "" ? null : Number(val(id));
      }
      await call("ai.save", { settings: { pricing } }, submitter);
      toast("计价已保存。");
    } else if (form.id === "ai-key-form") {
      if (val("ai-key").trim()) await call("ai.save_key", { base_url: form.dataset.base, key: val("ai-key") }, submitter);
      form.elements.namedItem("ai-key").value = "";
      toast("接口凭据已确认。");
    }
    state.drafts.delete(key);
    await refresh();
    if (form.isConnected && ["server-form", "ai-form", "ai-key-form"].includes(form.id)) await renderSettingsContent();
    return true;
  } catch (_) { return false; }
}
document.addEventListener("submit", event => {
  event.preventDefault();
  void saveSettingsForm(event.target, event.submitter);
});

document.addEventListener("change", async (event) => {
  rememberEdit(event.target);
  if (event.target.id === "filter-host" || event.target.id === "filter-gpu") {
    if (event.target.id === "filter-host") state.hostFilter = event.target.value;
    else state.gpuFilter = event.target.value;
    state.resourcePage = 1; state.viewGeneration++; return await refresh();
  }
  if (event.target.id === "monitor-entry") state.monitorEntry = event.target.value;
  if (event.target.id === "network-view") {
    state.networkView = event.target.value;
    render();
  }
  if (event.target.id === "network-auto") state.networkAutomatic = event.target.checked;
  if (event.target.id === "monitor-live" && !event.target.checked) { $("#monitor-convert").checked = false; rememberEdit($("#monitor-convert")); }
  if (event.target.id === "telemetry-password" && event.target.value) { $("#telemetry-enabled").checked = true; rememberEdit($("#telemetry-enabled")); }
  if (["theme-choice", "setup-theme"].includes(event.target.id)) {
    try {
      const theme = event.target.value;
      await call("preferences.save", { preferences: { ui: { theme } } });
      applyTheme(theme);
      await refresh();
      toast("主题已保存。");
    } catch (_) { event.target.value = state.snapshot.theme; }
  }
  if (event.target.id === "server-pinned" && state.editingServer) {
    const saved = state.snapshot.servers.find((server) => server.id === state.editingServer);
    if (!saved) return;
    try {
      await call("servers.pin", { server_id: saved.id, pinned: event.target.checked });
      await refresh();
      toast(event.target.checked ? "已固定到导航栏。" : "已取消固定，监控继续。");
    } catch (_) { event.target.checked = saved.pinned; }
  }
});

document.addEventListener("input", (event) => {
  rememberEdit(event.target);
  if (event.target.id === "settings-search") { state.settingsQuery = event.target.value; renderSettings(); }
  if (event.target.id === "network-filter") {
    state.networkFilter = event.target.value;
    render();
  }
});
document.addEventListener("keydown", (event) => {
  const menu = event.altKey && !event.ctrlKey && !event.metaKey
    ? { f: "file", e: "edit", v: "view", h: "help" }[event.key.toLowerCase()] : null;
  if (menu) {
    event.preventDefault();
    $("#app-menu-" + menu).click();
    return;
  }
  if (event.target.dataset.networkId && ["Enter", " "].includes(event.key)) {
    event.preventDefault();
    event.target.click();
  }
});
for (const trigger of document.querySelectorAll(".titlebar-menu")) {
  trigger.addEventListener("mousedown", (event) => event.preventDefault()); // 保留编辑框焦点，让原生复制、粘贴和撤销作用于当前输入。
  trigger.addEventListener("click", async () => {
    const bounds = trigger.getBoundingClientRect();
    trigger.setAttribute("aria-expanded", "true");
    try {
      await call("desktop.menu", { menu: trigger.dataset.menu, x: Math.round(bounds.left), y: Math.round(bounds.bottom) });
    } catch (_) { /* 原生菜单失败沿用统一错误反馈。 */ }
    finally { trigger.setAttribute("aria-expanded", "false"); }
  });
}
$("#settings-nav").addEventListener("click", () => navigate("settings"));
$("#network-nav").addEventListener("click", () => navigate("network"));
$("#logs-nav").addEventListener("click", () => navigate("logs"));
$("#dialog-close").addEventListener("click", () => $("#detail-dialog").close());
$("#detail-dialog").addEventListener("close", () => { state.dialogGeneration += 1; });
$("#setup-dialog").addEventListener("cancel", (event) => { event.preventDefault(); void finishSetup(false).catch(() => {}); });
$("#update-close").addEventListener("click", () => { if (!$("#update-close").disabled) $("#update-dialog").close(); });
$("#update-dialog").addEventListener("cancel", (event) => {
  if (["downloading", "restarting"].includes(state.updates?.phase)) event.preventDefault();
});
$("#theme-toggle").addEventListener("click", async () => {
  try {
    const theme = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    await call("preferences.save", { preferences: { ui: { theme } } });
    applyTheme(theme);
    await refresh();
    if (state.page === "settings" && $("#theme-choice")) $("#theme-choice").value = theme;
  } catch (_) { /* 保存失败保留原主题。 */ }
});

if (!api) {
  $("#backend-status").textContent = "桌面通信不可用";
  $("#page").innerHTML = empty("请通过 Electron 入口启动应用", "当前页面没有加载桌面通信接口。");
} else {
  api.onEvent((event) => {
    const name = event.event || event.type;
    if (name === "platform.changed" && state.page === "platform" && !document.hidden) return void refresh();
    const message = event.data?.message || event.message;
    if (name === "update") updateStatus(event.data);
    if (name === "check-update") checkUpdates().catch(() => {});
    if (name === "request-update") requestUpdate().catch(() => {});
    if (name === "navigate" && ["platform", "network", "logs", "settings"].includes(event.data?.page)) {
      navigate(event.data.page);
    }
    if (name === "toggle-theme") $("#theme-toggle").click();
    if (name === "closing") {
      state.desktopClosing = true;
      state.desktopMessage = message || "正在停止采集并等待 AI 用量入账，请稍候…";
      document.body.classList.add("closing");
    }
    if (name === "close.cancelled") {
      state.desktopClosing = false;
      state.desktopMessage = "";
      document.body.classList.remove("closing");
      toast(message || "请先完成正在进行的操作后再退出。", true);
    }
    if (["error", "backend.error", "backend.exit"].includes(name)) {
      state.desktopMessage = message || "Python 后台连接已结束，请重新启动应用。";
      $("#backend-status").textContent = "后台连接异常";
      toast(state.desktopMessage, true);
    }
    $("#global-status").textContent = state.desktopMessage || state.snapshot?.worker?.status || "后台就绪";
  });
  refresh();
  call("desktop.update.status").then(updateStatus).catch(() => {});
  let snapshotTimer, networkTimer;
  function schedulePolling() {
    clearInterval(snapshotTimer);
    clearInterval(networkTimer);
    // 窗口隐藏时降低快照频率，暂停本机读表。后台业务采样仍按用户间隔运行。
    snapshotTimer = setInterval(refresh, document.hidden ? 15000 : 1500);
    if (!document.hidden) networkTimer = setInterval(() => {
      if (state.page === "network" && state.networkAutomatic) void refreshNetwork();
    }, 3000);
  }
  schedulePolling();
  document.addEventListener("visibilitychange", () => {
    schedulePolling();
    if (!document.hidden) {
      void refresh();
      if (state.page === "network" && state.networkAutomatic) void refreshNetwork();
    }
  });
}
