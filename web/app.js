/* SyncFlow 前端逻辑：原生 JS，无第三方依赖。 */

let state = { jobs: [], settings: {}, bg: false, version: "" };
let selectedId = null;
let logSeq = 0;
let editingId = null;
let rules = [];
let pickTarget = null;
let remoteTarget = null;

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok || data.ok === false) throw new Error(data.error || `请求失败 ${res.status}`);
  return data;
}

function toast(msg, isError = false) {
  const el = $("toast");
  el.textContent = msg;
  el.className = "toast" + (isError ? " error" : "");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.add("hidden"), 2600);
}

function fmtTime(ts) {
  if (!ts) return "从未";
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

const MODE_LABEL = { two_way: "双向同步", a_to_b: "单向 A→B", b_to_a: "单向 B→A" };
const DELETE_LABEL = { propagate: "同步删除", keep: "保留孤立文件", archive: "归档后删除" };
const CONFLICT_LABEL = { newest: "较新优先", a_wins: "以 A 为准", b_wins: "以 B 为准", skip: "跳过并记录" };
const SCHEDULE_LABEL = { disabled: "不定时", interval: "按间隔", daily: "每天", weekly: "每周" };
const WEEK = ["一", "二", "三", "四", "五", "六", "日"];
const PHASE_LABEL = {
  init: "准备中", scan: "扫描目录", plan: "分析差异", execute: "同步文件",
  save: "记录状态", done: "已完成", error: "出错", idle: "空闲",
};
const KIND_LABEL = {
  copy: "复制", mkdir: "建目录", delete: "删除", archive: "归档",
  conflict: "冲突", skip: "跳过",
};

/* ------------------------------------------------------------ 状态渲染 */

async function loadState() {
  try {
    state = await api("/api/state");
    renderTasks();
    renderDetail();
    renderProgress();
    syncLogFilter();
    const badge = $("bgBadge");
    badge.textContent = state.bg ? "后台监控中" : "后台已暂停";
    badge.className = "badge" + (state.bg ? "" : " off");
    $("btnToggleBg").textContent = state.bg ? "暂停后台" : "启动后台";
  } catch (e) {
    console.error(e);
  }
}

function findJob(id) { return state.jobs.find((j) => j.id === id); }

function renderTasks() {
  const list = $("taskList");
  $("taskCount").textContent = `(${state.jobs.length})`;
  if (!state.jobs.length) {
    list.innerHTML = '<div class="empty"><div class="empty-icon">⇄</div><p>还没有任务</p><span>点击「+ 新建」添加</span></div>';
    $("taskStats").textContent = "";
    return;
  }
  list.innerHTML = state.jobs.map((j) => {
    let status = "就绪", cls = "blue";
    if (j.running) { status = "同步中 ↻"; cls = "orange"; }
    else if (!j.enabled) { status = "已停用"; cls = ""; }
    else if (j.realtime || j.schedule_type !== "disabled") { status = "自动"; cls = "green"; }
    const p = j.progress || {};
    let bar = "";
    if (j.running && p.total > 0) {
      const pct = Math.min(100, Math.round((p.done || 0) / p.total * 100));
      bar = `<div class="task-progress"><div class="task-progress-fill" style="width:${pct}%"></div></div>
             <div class="task-progress-text">${esc(PHASE_LABEL[p.phase] || p.detail || "处理中")} · ${p.done || 0}/${p.total}</div>`;
    } else if (j.running) {
      bar = `<div class="task-progress-text">${esc(p.detail || "准备中…")}</div>`;
    }
    return `<div class="task-item ${j.id === selectedId ? "active" : ""} ${j.enabled ? "" : "disabled"}" data-id="${esc(j.id)}">
      <div class="task-top">
        <span class="task-name" title="${esc(j.name)}">${esc(j.name)}</span>
        <span class="tag ${cls}">${status}</span>
      </div>
      <div class="task-meta">
        <span class="tag">${MODE_LABEL[j.mode] || j.mode}</span>
        <span>${esc(fmtTime(j.last_sync))}</span>
      </div>
      ${bar}
    </div>`;
  }).join("");
  list.querySelectorAll(".task-item").forEach((el) => {
    el.addEventListener("click", () => { selectedId = el.dataset.id; renderTasks(); renderDetail(); });
  });
  const enabled = state.jobs.filter((j) => j.enabled).length;
  const auto = state.jobs.filter((j) => j.enabled && (j.realtime || j.schedule_type !== "disabled")).length;
  $("taskStats").textContent = `共 ${state.jobs.length} 个任务 · 启用 ${enabled} · 自动 ${auto}`;
}

function renderDetail() {
  const job = findJob(selectedId);
  $("detailEmpty").classList.toggle("hidden", !!job);
  $("detailBody").classList.toggle("hidden", !job);
  if (!job) return;

  $("dName").textContent = job.name + (job.enabled ? "" : "（已停用）");
  $("dMode").textContent = MODE_LABEL[job.mode] + (job.last_result ? ` · ${esc(job.last_result)}` : "");
  $("dPaths").innerHTML =
    `<span class="path">A：${esc(job.path_a)}</span><span class="path">B：${esc(job.path_b)}</span>`;

  const filterParts = (job.filters || []).filter((f) => f.enabled).map((f) =>
    `${f.kind === "include" ? "包含" : "排除"} ${esc(f.pattern)}`);
  if (!filterParts.length) filterParts.push("无过滤规则");
  if (job.include_only) filterParts.push("仅同步包含项");
  if (job.exclude_hidden) filterParts.push("排除隐藏文件");
  if (job.max_size_mb) filterParts.push(`最大 ${job.max_size_mb} MB`);
  $("dFilters").innerHTML = filterParts.map((p) => `<div>${p}</div>`).join("");

  $("dPolicy").innerHTML =
    `<div>删除：${DELETE_LABEL[job.delete_policy] || job.delete_policy}</div>
     <div>冲突：${CONFLICT_LABEL[job.conflict_policy] || job.conflict_policy}</div>
     <div>哈希校验：${job.verify_hash ? "开启" : "关闭"}</div>`;

  let sched = SCHEDULE_LABEL[job.schedule_type] || job.schedule_type;
  if (job.schedule_type === "interval") sched += `（每 ${job.schedule_interval} 分钟）`;
  if (job.schedule_type === "daily") sched += `（${esc(job.schedule_time)}）`;
  if (job.schedule_type === "weekly") {
    const days = (job.schedule_days || []).map((d) => "周" + WEEK[d]).join("、");
    sched += `（${days} ${esc(job.schedule_time)}）`;
  }
  if (job.realtime) sched += `；实时检测每 ${job.realtime_interval} 秒`;
  $("dSchedule").textContent = sched;

  $("dArchive").innerHTML = job.archive_enabled
    ? `已启用<br><span class="path">${esc(job.archive_dir)}</span>`
    : "未启用";

  $("dResult").innerHTML = `<div>${esc(fmtTime(job.last_sync))}</div>
    <div class="muted">${esc(job.last_result || "尚无同步记录")}</div>`;
}

/* ------------------------------------------------------------ 实时进度 */

function renderProgress() {
  const job = findJob(selectedId);
  const panel = $("liveProgress");
  if (!job || !job.running) { panel.classList.add("hidden"); return; }
  const p = job.progress || {};
  panel.classList.remove("hidden");
  $("lpPhase").textContent = PHASE_LABEL[p.phase] || p.phase || "处理中";
  const total = p.total || 0, done = p.done || 0;
  $("lpCount").textContent = total > 0
    ? `${done} / ${total} 项 · ${Math.min(100, Math.round(done / total * 100))}%`
    : (p.elapsed ? `已用时 ${p.elapsed} 秒` : "");
  $("lpFill").style.width = total > 0 ? (Math.min(100, done / total * 100) + "%") : "4%";
  const side = p.side ? `目录 ${String(p.side).toUpperCase()} · ` : "";
  const kind = p.kind ? (KIND_LABEL[p.kind] || p.kind) + " " : "";
  $("lpCurrent").textContent = p.current ? (side + kind + p.current) : (p.detail || "");
  $("lpDetail").textContent = p.elapsed ? `已运行 ${p.elapsed} 秒` : "";
}

function syncLogFilter() {
  const sel = $("logFilter");
  if (!sel) return;
  const ids = state.jobs.map((j) => j.id);
  // 移除已删除任务的选项
  Array.from(sel.options).forEach((o) => {
    if (o.value && !ids.includes(o.value)) sel.removeChild(o);
  });
  // 添加新任务选项
  state.jobs.forEach((j) => {
    if (!Array.from(sel.options).some((o) => o.value === j.id)) {
      const opt = document.createElement("option");
      opt.value = j.id;
      opt.textContent = j.name;
      sel.appendChild(opt);
    }
  });
}

/* ------------------------------------------------------------ 日志 */

async function loadLogs() {
  try {
    const data = await api("/api/logs?since=" + logSeq);
    logSeq = data.seq;
    if (!data.items.length) return;
    const box = $("logBox");
    const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 40;
    for (const item of data.items) {
      const div = document.createElement("div");
      div.className = "l-" + item.level;
      const m = /^\[([^\]]+)\]/.exec(item.msg || "");
      if (m) div.dataset.job = m[1];
      div.textContent = `[${item.time}] [${item.level}] ${item.msg}`;
      box.appendChild(div);
    }
    while (box.childNodes.length > 2500) box.removeChild(box.firstChild);
    applyLogFilter();
    if (atBottom) box.scrollTop = box.scrollHeight;
  } catch (e) { console.error(e); }
}

function applyLogFilter() {
  const sel = $("logFilter");
  if (!sel) return;
  const name = sel.value ? (findJob(sel.value)?.name || "") : "";
  for (const div of $("logBox").children) {
    if (!name) { div.style.display = ""; continue; }
    div.style.display = div.dataset.job === name ? "" : "none";
  }
}

/* ------------------------------------------------------------ 同步操作 */

async function runSync(id, dry) {
  try {
    await api("/api/sync", { method: "POST", body: JSON.stringify({ id, dry }) });
    toast(dry ? "已提交预览任务，请查看运行日志" : "已提交同步任务");
    if (dry) switchTab("logs");
    setTimeout(loadState, 500);
  } catch (e) { toast(e.message, true); }
}

/* ------------------------------------------------------------ 任务编辑器 */

function renderRules() {
  $("ruleRows").innerHTML = rules.map((r, i) => `
    <tr>
      <td>${r.kind === "include" ? "包含" : "排除"}</td>
      <td><code>${esc(r.pattern)}</code></td>
      <td>${{ both: "两者", file: "仅文件", dir: "仅目录" }[r.target] || "两者"}</td>
      <td><button class="rm" data-i="${i}" title="删除">✕</button></td>
    </tr>`).join("") || '<tr><td colspan="4" class="muted">暂无规则</td></tr>';
  $("ruleRows").querySelectorAll(".rm").forEach((b) => {
    b.addEventListener("click", () => { rules.splice(Number(b.dataset.i), 1); renderRules(); });
  });
}

function openEditor(job) {
  editingId = job ? job.id : null;
  $("editorTitle").textContent = job ? "编辑同步任务" : "新建同步任务";
  const j = job || {};
  $("fName").value = j.name || "";
  $("fA").value = j.path_a || "";
  $("fB").value = j.path_b || "";
  $("fMode").value = j.mode || "two_way";
  $("fEnabled").checked = j.enabled !== false;
  $("fDelete").value = j.delete_policy || "propagate";
  $("fConflict").value = j.conflict_policy || "newest";
  $("fHash").checked = j.verify_hash !== false;
  $("fArchive").checked = !!j.archive_enabled;
  $("fArcDir").value = j.archive_dir || "";
  $("fSchedule").value = j.schedule_type || "disabled";
  $("fInterval").value = j.schedule_interval || 60;
  $("fTime").value = j.schedule_time || "09:00";
  $("fRealtime").checked = !!j.realtime;
  $("fRtInterval").value = j.realtime_interval || 10;
  $("fIncludeOnly").checked = !!j.include_only;
  $("fHidden").checked = j.exclude_hidden !== false;
  $("fMaxSize").value = j.max_size_mb || 0;
  rules = (j.filters || []).filter((f) => f.enabled !== false).map((f) => ({
    pattern: f.pattern, kind: f.kind, target: f.target, enabled: true,
  }));
  const days = j.schedule_days || [];
  $("fDays").innerHTML = WEEK.map((w, i) =>
    `<label><input type="checkbox" value="${i}" ${days.includes(i) ? "checked" : ""}> 周${w}</label>`).join("");
  renderRules();
  $("editorModal").classList.remove("hidden");
}

async function saveJob() {
  const name = $("fName").value.trim();
  const a = $("fA").value.trim().replace(/[\\/]+$/, "");
  const b = $("fB").value.trim().replace(/[\\/]+$/, "");
  if (!name || !a || !b) return toast("请填写任务名称和两个目录", true);
  if (a.toLowerCase() === b.toLowerCase()) return toast("两个目录不能相同", true);

  const job = {
    id: editingId || "", name, path_a: a, path_b: b,
    mode: $("fMode").value, enabled: $("fEnabled").checked,
    delete_policy: $("fDelete").value, conflict_policy: $("fConflict").value,
    verify_hash: $("fHash").checked,
    archive_enabled: $("fArchive").checked, archive_dir: $("fArcDir").value.trim(),
    schedule_type: $("fSchedule").value,
    schedule_interval: Number($("fInterval").value) || 60,
    schedule_time: $("fTime").value.trim() || "09:00",
    schedule_days: [...$("fDays").querySelectorAll("input:checked")].map((x) => Number(x.value)),
    realtime: $("fRealtime").checked,
    realtime_interval: Number($("fRtInterval").value) || 10,
    filters: rules, include_only: $("fIncludeOnly").checked,
    exclude_hidden: $("fHidden").checked,
    max_size_mb: Number($("fMaxSize").value) || 0,
  };
  if (job.archive_enabled && !job.archive_dir) return toast("启用归档时请设置归档目录", true);
  try {
    if (editingId) await api("/api/jobs/" + editingId, { method: "PUT", body: JSON.stringify(job) });
    else await api("/api/jobs", { method: "POST", body: JSON.stringify(job) });
    $("editorModal").classList.add("hidden");
    toast("任务已保存");
    selectedId = editingId || selectedId;
    await loadState();
  } catch (e) { toast(e.message, true); }
}

async function deleteJob(id) {
  const job = findJob(id);
  if (!job || !confirm(`确定删除任务「${job.name}」吗？\n被同步的文件本身不会删除。`)) return;
  try {
    await api("/api/jobs/" + id, { method: "DELETE" });
    if (selectedId === id) selectedId = null;
    toast("任务已删除");
    await loadState();
  } catch (e) { toast(e.message, true); }
}

/* ------------------------------------------------------------ 目录选择 */

function openDirPicker(inputId) {
  pickTarget = inputId;
  $("dirPath").value = $(inputId).value || "";
  $("dirModal").classList.remove("hidden");
  loadDirs($("dirPath").value);
}

// 服务端在根目录返回的是完整盘符路径（如 E:\），子目录里返回的是目录名。
// 拼接前先判断条目本身是否已是绝对路径，避免把 E:\ 拼成 \E:\。
function isAbsoluteDir(p) {
  return /^[A-Za-z]:[\\/]/.test(p) || p.startsWith("\\\\") || p.startsWith("/");
}

function joinDirPath(base, name) {
  if (isAbsoluteDir(name)) return name;
  const b = (base || "").replace(/[\\/]+$/, "");
  // Windows 盘符/UNC 用反斜杠，macOS/Linux 用正斜杠
  const sep = /^[A-Za-z]:/.test(base || "") || (base || "").startsWith("\\\\") ? "\\" : "/";
  return b + sep + name;
}

async function loadDirs(path) {
  try {
    const data = await api("/api/dirs?path=" + encodeURIComponent(path || ""));
    $("dirPath").value = data.path || "";
    let html = "";
    if (data.parent !== undefined && data.parent !== "") {
      html += `<div class="dir-item" data-path="${esc(data.parent)}">↑ 上级目录</div>`;
    }
    for (const name of data.dirs || []) {
      const full = joinDirPath(data.path, name);
      html += `<div class="dir-item" data-path="${esc(full)}">📁 ${esc(name)}</div>`;
    }
    if (!html) html = '<div class="dir-item muted">（无子目录）</div>';
    $("dirList").innerHTML = html;
    $("dirList").querySelectorAll("[data-path]").forEach((el) => {
      el.addEventListener("dblclick", () => loadDirs(el.dataset.path));
    });
  } catch (e) { toast(e.message, true); }
}

/* ------------------------------------------------------------ 远程连接 */

function openRemoteModal(inputId) {
  remoteTarget = inputId;
  const current = $(inputId).value || "";
  const m = current.match(/^(sftp|ftp):\/\/([^@/]*)@?([^/:]+)(?::(\d+))?(\/.*)?$/);
  $("rProto").value = m ? m[1] : "sftp";
  if (m) {
    const auth = decodeURIComponent(m[2] || "");
    const at = auth.indexOf(":");
    $("rUser").value = at >= 0 ? auth.slice(0, at) : auth;
    $("rPass").value = at >= 0 ? auth.slice(at + 1) : "";
    $("rHost").value = m[3];
    $("rPort").value = m[4] || ($("rProto").value === "ftp" ? 21 : 22);
    $("rPath").value = decodeURIComponent(m[5] || "/");
  } else {
    $("rHost").value = ""; $("rPort").value = 22;
    $("rUser").value = ""; $("rPass").value = "";
    $("rPath").value = "/";
  }
  $("rKey").value = "";
  syncRemoteProto();
  $("remoteModal").classList.remove("hidden");
}

function syncRemoteProto() {
  const isFtp = $("rProto").value === "ftp";
  $("rPort").value = isFtp ? 21 : 22;
  $("rKeyRow").classList.toggle("hidden", isFtp);
}

function buildRemoteUrl() {
  const proto = $("rProto").value;
  const host = $("rHost").value.trim();
  if (!host) { toast("请填写主机地址", true); return null; }
  const port = Number($("rPort").value) || (proto === "ftp" ? 21 : 22);
  const user = encodeURIComponent($("rUser").value.trim());
  const pass = $("rPass").value;
  let auth = user;
  if (pass) auth += ":" + encodeURIComponent(pass);
  let path = $("rPath").value.trim() || "/";
  if (!path.startsWith("/")) path = "/" + path;
  path = path.split("/").map((seg, i) => (i === 0 ? "" : encodeURIComponent(seg))).join("/");
  let url = `${proto}://${auth ? auth + "@" : ""}${host}:${port}${path}`;
  if (proto === "sftp" && $("rKey").value.trim()) {
    url += "?key=" + encodeURIComponent($("rKey").value.trim());
  }
  return url;
}

/* ------------------------------------------------------------ 标签页 */

function switchTab(name) {
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
  document.querySelectorAll(".tabpage").forEach((p) => p.classList.toggle("active", p.id === "tab-" + name));
}

/* ------------------------------------------------------------ 设置 */

function fillSettings() {
  $("setBg").checked = !!state.settings.background_enabled;
  $("setConfirm").checked = !!state.settings.confirm_on_delete;
  $("setInterval").value = state.settings.check_interval || 3;
  $("setWorkers").value = state.settings.copy_workers || 4;
}

async function saveSettings() {
  try {
    await api("/api/settings", {
      method: "POST",
      body: JSON.stringify({
        background_enabled: $("setBg").checked,
        confirm_on_delete: $("setConfirm").checked,
        check_interval: Number($("setInterval").value) || 3,
        copy_workers: Math.max(1, Math.min(16, Number($("setWorkers").value) || 4)),
      }),
    });
    toast("设置已保存");
    await loadState();
  } catch (e) { toast(e.message, true); }
}

/* ------------------------------------------------------------ 事件绑定 */

function bind() {
  document.querySelectorAll("[data-close]").forEach((b) => {
    b.addEventListener("click", () => $(b.dataset.close).classList.add("hidden"));
  });
  document.querySelectorAll(".modal").forEach((m) => {
    m.addEventListener("click", (e) => { if (e.target === m) m.classList.add("hidden"); });
  });
  document.querySelectorAll(".tab").forEach((t) => t.addEventListener("click", () => switchTab(t.dataset.tab)));

  $("btnNew").addEventListener("click", () => openEditor(null));
  $("btnEdit").addEventListener("click", () => { const j = findJob(selectedId); if (j) openEditor(j); });
  $("btnDel").addEventListener("click", () => deleteJob(selectedId));
  $("btnSync").addEventListener("click", () => runSync(selectedId, false));
  $("btnPreview").addEventListener("click", () => runSync(selectedId, true));
  $("btnSyncAll").addEventListener("click", () => runSync("all", false));
  $("btnPreviewAll").addEventListener("click", () => runSync("all", true));
  $("btnToggleBg").addEventListener("click", async () => {
    try {
      await api("/api/settings", {
        method: "POST",
        body: JSON.stringify({ background_enabled: !state.bg }),
      });
      await loadState(); fillSettings();
    } catch (e) { toast(e.message, true); }
  });

  $("btnAddRule").addEventListener("click", () => {
    const p = $("fPattern").value.trim();
    if (!p) return;
    rules.push({ pattern: p, kind: $("fKind").value, target: $("fTarget").value, enabled: true });
    $("fPattern").value = "";
    renderRules();
  });
  $("fPattern").addEventListener("keydown", (e) => { if (e.key === "Enter") $("btnAddRule").click(); });
  $("btnSaveJob").addEventListener("click", saveJob);

  document.querySelectorAll("[data-pick]").forEach((b) =>
    b.addEventListener("click", () => {
      const value = $(b.dataset.pick).value || "";
      if (/^(ftp|sftp):\/\//i.test(value)) openRemoteModal(b.dataset.pick);
      else openDirPicker(b.dataset.pick);
    }));
  document.querySelectorAll("[data-remote]").forEach((b) =>
    b.addEventListener("click", () => openRemoteModal(b.dataset.remote)));
  $("rProto").addEventListener("change", syncRemoteProto);
  $("btnRemoteOk").addEventListener("click", () => {
    const url = buildRemoteUrl();
    if (!url) return;
    if (remoteTarget) $(remoteTarget).value = url;
    $("remoteModal").classList.add("hidden");
    toast("远程地址已填入");
  });
  $("btnDirGo").addEventListener("click", () => loadDirs($("dirPath").value));
  $("dirPath").addEventListener("keydown", (e) => { if (e.key === "Enter") loadDirs($("dirPath").value); });
  $("btnDirPick").addEventListener("click", () => {
    if (pickTarget) $(pickTarget).value = $("dirPath").value;
    $("dirModal").classList.add("hidden");
  });

  $("btnClearLog").addEventListener("click", () => { $("logBox").innerHTML = ""; });
  $("logFilter").addEventListener("change", applyLogFilter);
  $("btnSaveSettings").addEventListener("click", saveSettings);
  $("btnExport").addEventListener("click", () => { window.location.href = "/api/config"; });
  $("btnImport").addEventListener("click", () => $("importFile").click());
  $("importFile").addEventListener("change", async (e) => {
    const file = e.target.files[0];
    if (!file) return;
    if (!confirm("导入会覆盖当前所有任务配置，确定继续吗？")) return;
    try {
      const data = JSON.parse(await file.text());
      await api("/api/config", { method: "POST", body: JSON.stringify(data) });
      toast("配置已导入");
      await loadState(); fillSettings();
    } catch (err) { toast("导入失败：" + err.message, true); }
    e.target.value = "";
  });
  $("btnOpenData").addEventListener("click", async () => {
    try { await api("/api/open?path=" + encodeURIComponent("data")); } catch (e) { toast(e.message, true); }
  });
  $("btnOpenA").addEventListener("click", () => openPath((findJob(selectedId) || {}).path_a));
  $("btnOpenB").addEventListener("click", () => openPath((findJob(selectedId) || {}).path_b));
}

async function openPath(p) {
  if (!p) return toast("目录未设置", true);
  try { await api("/api/open?path=" + encodeURIComponent(p)); }
  catch (e) { toast(e.message, true); }
}

/* ------------------------------------------------------------ 安全归档 */

const ARCHIVE_LABEL = { pack: "打包", restore: "恢复", verify: "校验" };
const ARCHIVE_STATUS = {
  pending: "等待中", running: "进行中", ok: "成功",
  fail: "失败", cancelled: "已取消",
};

async function loadArchives() {
  try {
    const data = await api("/api/archive/state");
    const list = data.sessions || [];
    $("arCount").textContent = `共 ${list.length} 条`;
    if (!list.length) {
      $("archiveList").innerHTML = '<div class="empty small">暂无归档记录</div>';
      return;
    }
    $("archiveList").innerHTML = list.map((s) => {
      const cls = s.status === "ok" ? "ok" : (s.status === "fail" ? "fail" : "run");
      const detail = s.archive ? esc(s.archive.split(/[\\/]/).pop()) : (s.source || s.target || "");
      const steps = (s.steps || []).map((x) =>
        `<li class="${x.status === "fail" ? "fail" : ""}"><span>${esc(x.at)}</span> ${esc(x.name)}${x.detail ? " — " + esc(x.detail) : ""}</li>`).join("");
      const canRollback = s.kind === "restore" && s.backup && s.status === "ok";
      return `<div class="archive-item">
        <div class="archive-head">
          <span class="pill ${cls}">${ARCHIVE_STATUS[s.status] || s.status}</span>
          <b>${ARCHIVE_LABEL[s.kind] || s.kind}</b>
          <span class="muted">${esc(s.created_str || "")}</span>
          <span class="grow"></span>
          ${["pending", "running"].includes(s.status) ? `<button class="btn tiny" data-arc-cancel="${s.id}">取消</button>` : ""}
          ${canRollback ? `<button class="btn tiny" data-arc-rollback="${s.id}">回滚</button>` : ""}
          ${s.archive ? `<button class="btn tiny" data-arc-fill="${esc(s.archive)}">填入路径</button>` : ""}
        </div>
        <div class="archive-detail">${detail}${s.error ? `<span class="fail-text">${esc(s.error)}</span>` : ""}</div>
        ${steps ? `<ul class="archive-steps">${steps}</ul>` : ""}
      </div>`;
    }).join("");
    $("archiveList").querySelectorAll("[data-arc-cancel]").forEach((b) =>
      b.addEventListener("click", () => api("/api/archive/cancel", {
        method: "POST", body: JSON.stringify({ id: b.dataset.arcCancel }),
      }).then(loadArchives).catch((e) => toast(e.message, true))));
    $("archiveList").querySelectorAll("[data-arc-rollback]").forEach((b) =>
      b.addEventListener("click", async () => {
        if (!confirm("确定回滚？当前目标目录会被换出，恢复为备份状态。")) return;
        try {
          await api("/api/archive/rollback", {
            method: "POST", body: JSON.stringify({ id: b.dataset.arcRollback }),
          });
          toast("已开始回滚");
          loadArchives();
        } catch (e) { toast(e.message, true); }
      }));
    $("archiveList").querySelectorAll("[data-arc-fill]").forEach((b) =>
      b.addEventListener("click", () => { $("arFile").value = b.dataset.arcFill; switchTab("archive"); }));
  } catch (e) {
    console.error(e);
  }
}

function bindArchive() {
  $("btnArchivePack").addEventListener("click", async () => {
    const source = $("arSource").value.trim();
    const archive_dir = $("arDest").value.trim();
    if (!source || !archive_dir) return toast("请填写源目录和归档目录", true);
    try {
      await api("/api/archive/pack", {
        method: "POST",
        body: JSON.stringify({ source, archive_dir, name: $("arName").value.trim(),
                               check_meta: $("arMeta").checked }),
      });
      toast("已开始打包，可在历史记录查看进度");
      loadArchives();
    } catch (e) { toast(e.message, true); }
  });
  $("btnArchiveVerify").addEventListener("click", async () => {
    const archive = $("arFile").value.trim();
    if (!archive) return toast("请选择压缩包", true);
    try {
      await api("/api/archive/verify", {
        method: "POST", body: JSON.stringify({ archive }),
      });
      toast("已开始校验"); loadArchives();
    } catch (e) { toast(e.message, true); }
  });
  $("btnArchiveRestore").addEventListener("click", async () => {
    const archive = $("arFile").value.trim();
    const target = $("arTarget").value.trim();
    if (!archive || !target) return toast("请选择压缩包并填写恢复目标", true);
    if (!confirm("恢复会先备份现有目标目录，确认继续？")) return;
    try {
      await api("/api/archive/restore", {
        method: "POST", body: JSON.stringify({ archive, target,
                                               check_meta: $("arMeta").checked }),
      });
      toast("已开始恢复"); loadArchives();
    } catch (e) { toast(e.message, true); }
  });
}

/* ------------------------------------------------------------ 启动 */

bind();
bindArchive();
loadState().then(fillSettings);
loadLogs();
loadArchives();
setInterval(loadState, 1800);
setInterval(loadLogs, 700);
setInterval(loadArchives, 1200);
