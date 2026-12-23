import {
  configureRenderer,
  renderTokens,
  renderSegments,
  renderDisplayMath,
  buildSourceBlock,
} from "./render.js";

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));
const pad2 = (n) => String(n).padStart(2, "0");

const TYPE_LABEL = {
  modified: "改写",
  added: "新增",
  removed: "删去",
  moved: "移动",
  moved_modified: "移动并改写",
  unchanged: "未改",
  move_origin: "移动",
};
const KIND_LABEL = {
  paragraph: "段落",
  heading: "标题",
  figure: "插图",
  table: "表格",
  equation: "公式",
  abstract: "摘要",
  keywords: "关键词",
  title: "题目",
  author: "作者",
  list: "列表",
  algorithm: "算法",
  environment: "环境",
  preamble: "导言区",
  bibliography: "参考文献",
  date: "日期",
};
const MODE_LABEL = { markup: "修订标记", revised: "修订后", original: "原稿" };
const PROOF_LABEL = { diff: "修订标记版", current: "修订稿", base: "原稿" };
const TYPE_ORDER = ["modified", "added", "removed", "moved", "moved_modified"];

const state = {
  projects: [],
  capabilities: {},
  project: null,
  round: null,
  review: null,
  scope: "previous",
  mode: "markup",
  focusOnly: false,
  tab: "review",
  rightTab: "changes",
  activeChange: null,
  loadingReview: false,
  reviewError: null,
  proof: null,
  proofVariant: null,
  proofByVariant: {},
  proofLoading: false,
  proofPendingKind: null,
  proofError: null,
  uploadMode: "new",
  selectedOriginalFiles: [],
  selectedRevisedFiles: [],
  uploading: false,
  sourceText: "",
  sourceSavedText: "",
  sourceLoadedKey: null,
  sourceEditable: false,
  sourceLoading: false,
  sourceError: null,
  sourceDirty: false,
  sourceSaving: false,
  sourceSavedAt: null,
  sourceFlushPromise: null,
  cloningRound: false,
  deletingCopy: false,
  aiSettings: null,
  preferences: { auto_card_on_create: false, card_update_interval: 1 },
};
let reviewRequestId = 0;
let proofRequestId = 0;
let sourceLoadSeq = 0;
let sourceSaveTimer = null;
let loadingMarkup = "";
let lastFocused = null;
let mathCacheClearedByReview = 0;
let aiSession = null;
let aiMenuState = null;
let aiSuggestSeq = 0;
let sourceLineNumberRaf = 0;
let sourceLineNumberSignature = "";
let sourceLineHeightsCache = [];
let sourceOriginAnchor = null;
let sourceOriginView = null;
let roundMetaViewAnchor = null;
let revertState = null;

function el(tag, className = "", text = null) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== null && text !== undefined) node.textContent = text;
  return node;
}

function svgIcon(name, className = "icon") {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("class", className);
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", "#i-" + name);
  svg.appendChild(use);
  return svg;
}

function formatBytes(bytes) {
  if (!Number.isFinite(bytes)) return "";
  if (bytes < 1024) return bytes + " B";
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KB";
  return (bytes / 1024 / 1024).toFixed(1) + " MB";
}

function fmtDate(iso, withYear = false) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const y = d.getFullYear();
  const m = pad2(d.getMonth() + 1);
  const day = pad2(d.getDate());
  const hh = pad2(d.getHours());
  const mm = pad2(d.getMinutes());
  return (withYear ? y + "/" : "") + m + "/" + day + " " + hh + ":" + mm;
}

function fmtClock(iso) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds());
}

function escapeRegExp(s) {
  return String(s).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

async function api(path, options = {}) {
  let response;
  try {
    response = await fetch(path, options);
  } catch (err) {
    const e = new Error("无法连接 TexProof 本地服务。请确认启动窗口仍在运行。");
    e.cause = err;
    throw e;
  }
  let data = null;
  const text = await response.text();
  try { data = text ? JSON.parse(text) : {}; } catch { data = null; }
  if (!response.ok) {
    const message = (data && data.error && data.error.message) || ("请求失败（HTTP " + response.status + "）");
    const err = new Error(message);
    err.code = data && data.error && data.error.code;
    err.status = response.status;
    throw err;
  }
  return data;
}

function readJsonStorage(key, fallback) {
  try {
    const raw = localStorage.getItem(key);
    return raw ? JSON.parse(raw) : fallback;
  } catch { return fallback; }
}

function writeStorage(key, value) {
  try { localStorage.setItem(key, typeof value === "string" ? value : JSON.stringify(value)); } catch { /* ignore */ }
}

function savePrefs() {
  writeStorage("texproof:prefs", { scope: state.scope, mode: state.mode, focusOnly: state.focusOnly });
}

function saveLast() {
  if (state.project && state.round) writeStorage("texproof:last", { projectId: state.project.id, roundId: state.round.id });
}

function toast(message, type = "success", duration = 4500) {
  const box = $("#toasts");
  const item = el("div", "toast" + (type === "error" ? " is-error" : ""));
  item.setAttribute("role", "status");
  item.appendChild(svgIcon(type === "error" ? "info" : "check"));
  item.appendChild(el("span", "", message));
  box.appendChild(item);
  window.setTimeout(() => {
    item.classList.add("is-leaving");
    window.setTimeout(() => item.remove(), 300);
  }, duration);
}

/* --------------------------------------------------------------------------
   Modals, popovers, responsive drawers
   -------------------------------------------------------------------------- */

function visibleModal() {
  const layers = $$(".modal-layer").filter((m) => !m.hidden);
  return layers.length ? layers[layers.length - 1] : null;
}

function openModal(id) {
  lastFocused = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  $$(".modal-layer").forEach((m) => { m.hidden = true; });
  const layer = document.getElementById(id);
  if (!layer) return;
  layer.hidden = false;
  document.body.classList.add("modal-open");
  const modal = $(".modal", layer);
  window.setTimeout(() => {
    if (!modal) return;
    const focusable = modal.querySelector('input[type="text"]:not([hidden]), button:not(:disabled):not(.modal-close)');
    (focusable || modal.querySelector(".modal-close"))?.focus({ preventScroll: true });
  }, 35);
}

function closeModal(id) {
  const layer = id ? document.getElementById(id) : visibleModal();
  if (!layer) return;
  layer.hidden = true;
  if (!visibleModal()) {
    document.body.classList.remove("modal-open");
    if (lastFocused && document.contains(lastFocused)) {
      try { lastFocused.focus({ preventScroll: true }); } catch { /* ignore */ }
    }
  }
}

function openHelp() {
  openModal("helpModal");
}

function openProjectLibrary() {
  renderProjectList();
  openModal("projectModal");
}

function openAssets() {
  renderAssetList();
  openModal("assetModal");
}

function openLightbox(src, caption) {
  const box = $("#lightbox");
  $("#lightboxImage").src = src;
  $("#lightboxCaption").textContent = caption || "";
  box.hidden = false;
  $(".lightbox-close", box).focus({ preventScroll: true });
}

function closeLightbox() {
  $("#lightbox").hidden = true;
  $("#lightboxImage").removeAttribute("src");
}

function closeMenus() {
  const menu = $("#exportMenu");
  menu.hidden = true;
  $("#exportBtn").setAttribute("aria-expanded", "false");
}

function toggleRail(open) {
  document.body.classList.toggle("rail-open", open);
  if (open) document.body.classList.remove("right-open");
}

function toggleRight(open) {
  document.body.classList.toggle("right-open", open);
  if (open) document.body.classList.remove("rail-open");
}

function isTypingTarget(target) {
  if (!(target instanceof HTMLElement)) return false;
  const tag = target.tagName;
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || target.isContentEditable;
}

/* --------------------------------------------------------------------------
   Boot and top-level selection
   -------------------------------------------------------------------------- */

async function refreshState() {
  const data = await api("/api/state");
  state.projects = data.projects || [];
  state.capabilities = data.capabilities || {};
  return data;
}

function findProject(pid) {
  return state.projects.find((p) => p.id === pid) || null;
}

async function init() {
  loadingMarkup = $("#reviewLoading").innerHTML;
  bindEvents();
  const prefs = readJsonStorage("texproof:prefs", {});
  if (["previous", "cumulative"].includes(prefs.scope) || (typeof prefs.scope === "string" && /^r-[0-9a-f]+$/.test(prefs.scope))) {
    state.scope = prefs.scope;
  }
  if (["markup", "revised", "original"].includes(prefs.mode)) state.mode = prefs.mode;
  state.focusOnly = prefs.focusOnly === true;
  syncModeButtons();
  try {
    if (!window.katex && document.readyState !== "complete") {
      await new Promise((resolve) => window.addEventListener("load", resolve, { once: true }));
    }
    await loadAISettings();
    await loadPreferences();
    await refreshState();
    const last = readJsonStorage("texproof:last", null);
    let project = last ? findProject(last.projectId) : null;
    if (project && project.archived) project = null;
    if (!project) project = state.projects.find((p) => !p.archived) || null;
    if (!project) {
      showNoProject();
      finishBoot();
      return;
    }
    let round = last && project.rounds.find((r) => r.id === last.roundId);
    if (!round) round = project.rounds[project.rounds.length - 1];
    enterSelection(project, round, { closeModals: false });
    finishBoot();
  } catch (err) {
    finishBoot();
    toast("无法载入审阅台：" + err.message, "error", 8000);
  }
}

function finishBoot() {
  $("#app").classList.remove("is-loading");
  const splash = $("#bootSplash");
  splash.classList.add("is-hidden");
  window.setTimeout(() => splash.remove(), 420);
}

function showNoProject() {
  closeAiUI();
  resetSourceState();
  state.project = null;
  state.round = null;
  state.review = null;
  state.activeChange = null;
  state.loadingReview = false;
  $("#app").classList.add("no-project");
  $("#welcomeState").hidden = false;
  $("#reviewContent").hidden = true;
  $("#reviewLoading").hidden = true;
  $("#proofState").replaceChildren();
  const sourceEditor = document.getElementById("sourceEditor");
  if (sourceEditor) sourceEditor.hidden = true;
  $("#railProjectTitle").textContent = "还没有论文";
  $("#railProjectMeta").textContent = "选择论文文件夹开始";
  $("#topProject").textContent = "TexProof 审阅台";
  $("#topRound").textContent = "尚未载入";
  $("#roundCount").textContent = "0 个版本";
  $("#timeline").replaceChildren();
  $("#changeList").replaceChildren();
  $("#outlineList").replaceChildren();
  $("#assetNotice").hidden = true;
  $("#changeCountBadge").textContent = "0";
  $("#addRevisionBtn").disabled = true;
  $("#duplicateRoundBtn").disabled = true;
  syncDeleteLatestCopyButton();
  $("#exportTexLink").removeAttribute("href");
  $("#exportZipLink").removeAttribute("href");
  document.title = "TexProof · LaTeX 论文修订审阅台";
  $("#stageScroll").scrollTop = 0;
}

function enterSelection(project, round, { closeModals = true } = {}) {
  closeAiUI();
  resetSourceState();
  state.project = project;
  state.round = round;
  normalizeScopeForSelection(state.project, state.round);
  state.activeChange = null;
  state.proof = null;
  state.proofVariant = null;
  state.proofByVariant = {};
  state.proofError = null;
  state.proofLoading = false;
  state.proofPendingKind = null;
  state.tab = "review";
  proofRequestId += 1;
  $("#app").classList.remove("no-project");
  saveLast();
  renderShell();
  $("#welcomeState").hidden = true;
  if (closeModals) {
    $$(".modal-layer").forEach((m) => { m.hidden = true; });
    document.body.classList.remove("modal-open");
    toggleRail(false);
    toggleRight(false);
  }
  $("#stageScroll").scrollTop = 0;
  return loadReview();
}

async function chooseProject(pid, rid = null) {
  const project = findProject(pid);
  if (!project) return;
  if (state.sourceDirty || state.sourceFlushPromise) {
    const saved = await flushSourceSave();
    if (!saved) {
      toast("当前修改还没有保存成功，暂时不能切换论文。", "error");
      return;
    }
  }
  const freshProject = findProject(pid) || project;
  const round = (rid && freshProject.rounds.find((r) => r.id === rid)) || freshProject.rounds[freshProject.rounds.length - 1];
  await enterSelection(freshProject, round);
}

async function chooseRound(rid) {
  if (!state.project) return;
  if (state.round && state.round.id === rid) {
    toggleRail(false);
    return;
  }
  if (state.sourceDirty || state.sourceFlushPromise) {
    const saved = await flushSourceSave();
    if (!saved) {
      toast("当前修改还没有保存成功，暂时不能切换版本。", "error");
      return;
    }
  }
  const round = state.project.rounds.find((r) => r.id === rid);
  if (!round) return;
  resetSourceState();
  state.round = round;
  normalizeScopeForSelection(state.project, state.round);
  state.activeChange = null;
  state.proof = null;
  state.proofVariant = null;
  state.proofByVariant = {};
  state.proofError = null;
  state.proofLoading = false;
  state.proofPendingKind = null;
  state.tab = "review";
  proofRequestId += 1;
  saveLast();
  renderShell();
  toggleRail(false);
  $("#stageScroll").scrollTop = 0;
  await loadReview();
}

/* --------------------------------------------------------------------------
   Shell: rail, header, tabs, toolbar
   -------------------------------------------------------------------------- */

function renderShell() {
  const p = state.project;
  const r = state.round;
  if (!p || !r) { showNoProject(); return; }
  $("#app").classList.remove("no-project");
  $("#railProjectTitle").textContent = p.title;
  $("#railProjectMeta").textContent = p.rounds.length + " 个版本 · 主文件 " + p.main_file;
  $("#projectSwitch").title = "切换论文 · " + p.title;
  $("#roundCount").textContent = p.rounds.length + " 个版本";
  $("#topProject").textContent = p.title;
  $("#topRound").textContent = r.label;
  $("#addRevisionBtn").disabled = false;
  $("#addRevisionBtn").querySelector("small").textContent = "叠加到当前最新版本";
  $("#duplicateRoundBtn").disabled = false;
  $("#duplicateRoundBtn").classList.remove("is-busy");
  const latestRound = p.rounds[p.rounds.length - 1];
  $("#duplicateRoundBtn").title = `复制最新版「${latestRound.label}」为新的一轮可编辑副本` + (latestRound.editable ? "（当前最新版已可直接编辑；复制会另起一轮相同内容）" : "");
  $("#exportTexLink").href = `/api/projects/${encodeURIComponent(p.id)}/rounds/${encodeURIComponent(r.id)}/download/main`;
  $("#exportZipLink").href = `/api/projects/${encodeURIComponent(p.id)}/rounds/${encodeURIComponent(r.id)}/download/zip`;
  $("#printHeaderMeta").textContent = `${p.title} · ${r.label} · ${new Date().toLocaleDateString("zh-CN")}`;
  document.title = `${r.label} · ${p.title} — TexProof`;
  renderTimeline();
  renderToolbarState();
  syncDeleteLatestCopyButton();
}

function renderTimeline() {
  const box = $("#timeline");
  box.replaceChildren();
  if (!state.project) return;
  const rounds = state.project.rounds;
  const latestId = rounds[rounds.length - 1]?.id;
  rounds.forEach((r) => {
    const btn = el("button", "timeline-item" + (state.round && state.round.id === r.id ? " is-active" : "") + (r.seq === 0 ? " is-baseline" : ""));
    btn.type = "button";
    btn.dataset.roundId = r.id;
    btn.title = r.note || r.label;
    const node = el("span", "timeline-node");
    node.appendChild(el("span", "timeline-dot"));
    const copy = el("span", "timeline-copy");
    const label = el("span", "timeline-label", r.label);
    if (r.id === latestId && r.seq > 0) label.appendChild(el("span", "timeline-now", "最新"));
    if (r.editable) label.appendChild(el("span", "timeline-edit", "可编辑"));
    const stats = state.review && state.review.to_round && state.review.to_round.id === r.id ? state.review.stats : null;
    let meta;
    if (r.seq === 0) meta = "审阅基准 · " + fmtDate(r.created_at);
    else if (stats) meta = `${stats.changes} 处修订 · ${fmtDate(r.created_at)}`;
    else meta = `第 ${r.seq} 轮 · ${fmtDate(r.created_at)}`;
    copy.append(label, el("span", "timeline-meta", meta));
    if (r.note) copy.appendChild(el("span", "timeline-note", r.note));
    btn.append(node, copy);
    btn.addEventListener("click", () => chooseRound(r.id));
    box.appendChild(btn);
  });
}

function syncModeButtons() {
  $$(".display-switch button").forEach((b) => b.classList.toggle("is-active", b.dataset.mode === state.mode));
}

function renderToolbarState() {
  if (!state.project || !state.round) return;
  const r = state.round;
  const review = state.review;
  $("#app").dataset.tab = state.tab;
  $("#app").dataset.mode = state.mode;
  $$(".view-tab").forEach((b) => {
    const active = b.dataset.tab === state.tab;
    b.classList.toggle("is-active", active);
    b.setAttribute("aria-selected", active ? "true" : "false");
  });
  $("#reviewPane").hidden = state.tab !== "review";
  $("#proofPane").hidden = state.tab !== "proof";
  $$(".scope-switch button").forEach((b) => {
    b.classList.toggle("is-active", b.dataset.scope === state.scope);
    b.disabled = r.seq === 0 || state.mode === "source";
  });
  renderScopeVersionSelect();
  syncModeButtons();
  const focus = $("#focusToggle");
  const hasChanges = Boolean(review && review.changes && review.changes.length);
  const sourceMode = state.mode === "source";
  focus.checked = state.focusOnly && hasChanges && !sourceMode;
  focus.disabled = !hasChanges || sourceMode;
  focus.closest(".focus-switch").classList.toggle("is-disabled", !hasChanges || sourceMode);
  const total = hasChanges ? review.changes.length : 0;
  $("#changeCountBadge").textContent = String(total);
  const active = state.activeChange && review && review.changes.some((c) => c.seq === state.activeChange) ? state.activeChange : 0;
  $("#changePosition").textContent = `${pad2(active)} / ${pad2(total)}`;
  $("#prevChangeBtn").disabled = !hasChanges || sourceMode;
  $("#nextChangeBtn").disabled = !hasChanges || sourceMode;
  $$(".right-tab").forEach((b) => {
    const activeTab = b.dataset.rightTab === state.rightTab;
    b.classList.toggle("is-active", activeTab);
    b.setAttribute("aria-selected", activeTab ? "true" : "false");
  });
  $("#changePanel").hidden = state.rightTab !== "changes";
  $("#outlinePanel").hidden = state.rightTab !== "outline";
  $("#rightbar").classList.toggle("show-outline", state.rightTab === "outline");
}

function updatePrintHeader() {
  const review = state.review;
  if (!review || !state.round) return;
  let text = `${state.project.title} · ${state.round.label}`;
  if (review.changes && review.changes.length) text += ` · ${review.changes.length} 处修订`;
  if (state.focusOnly) text += " · 仅显示改动";
  $("#printHeaderMeta").textContent = text + " · " + new Date().toLocaleDateString("zh-CN");
}

/* --------------------------------------------------------------------------
   Loading and errors
   -------------------------------------------------------------------------- */

function showReviewLoading() {
  state.loadingReview = true;
  state.reviewError = null;
  const loading = $("#reviewLoading");
  loading.innerHTML = loadingMarkup;
  loading.hidden = false;
  $("#reviewContent").hidden = true;
  $("#welcomeState").hidden = true;
  $("#changeList").replaceChildren(panelEmpty("layers", "正在整理修订", "逐块比对正文、公式、图注与附录移动…", null));
  $("#outlineList").replaceChildren();
  $("#assetNotice").hidden = true;
}

function showReviewError(message, code) {
  const loading = $("#reviewLoading");
  loading.replaceChildren();
  const card = el("div", "proof-error-card review-error");
  card.appendChild(svgIcon("info", "icon icon-lg"));
  card.appendChild(el("h3", "", "审阅数据没有载入"));
  card.appendChild(el("p", "", "本地服务返回了一个错误，当前稿件没有被改动。"));
  card.appendChild(el("pre", "error-detail", message || "未知错误"));
  const actions = el("div", "proof-actions");
  const retry = el("button", "btn btn-accent", "重新载入");
  retry.type = "button";
  retry.addEventListener("click", () => loadReview());
  actions.appendChild(retry);
  card.appendChild(actions);
  loading.appendChild(card);
  loading.hidden = false;
  $("#reviewContent").hidden = true;
  $("#welcomeState").hidden = true;
  $("#changeList").replaceChildren(panelEmpty("info", "暂时无法显示修订", code === "round_not_found" ? "这个版本可能已不存在，请从左侧重新选择版本。" : "请重新载入审阅数据。", null));
  $("#outlineList").replaceChildren();
  $("#assetNotice").hidden = true;
  $("#reviewLoading").dataset.error = "1";
}

async function loadReview() {
  if (!state.project || !state.round) return;
  const requestId = ++reviewRequestId;
  state.proofByVariant = {};
  state.proof = null;
  state.proofVariant = null;
  state.proofError = null;
  state.proofLoading = false;
  state.proofPendingKind = null;
  proofRequestId += 1;
  showReviewLoading();
  renderToolbarState();
  try {
    const p = state.project;
    const r = state.round;
    const review = await api(
      `/api/projects/${encodeURIComponent(p.id)}/rounds/${encodeURIComponent(r.id)}/review?scope=${encodeURIComponent(state.scope)}`,
    );
    if (requestId !== reviewRequestId) return;
    state.review = review;
    state.loadingReview = false;
    const changes = review.changes || [];
    state.activeChange = changes.length ? 1 : null;
    configureRenderer(review);
    mathCacheClearedByReview += 1;
    $("#reviewLoading").hidden = true;
    $("#reviewContent").hidden = false;
    $("#welcomeState").hidden = true;
    renderReviewAll();
    saveLast();
    savePrefs();
    if (state.mode === "source") {
      await ensureSourceLoaded();
      renderPaper();
      renderSummary();
      renderToolbarState();
      updatePrintHeader();
      return;
    }
    if (state.tab === "proof") {
      state.proofVariant = null;
      ensureProof();
    }
  } catch (err) {
    if (requestId !== reviewRequestId) return;
    state.loadingReview = false;
    state.review = null;
    state.reviewError = err;
    showReviewError(err.message, err.code);
    renderToolbarState();
  }
}

function renderReviewAll() {
  renderToolbarState();
  renderSummary();
  renderPaper();
  renderChangeList();
  renderOutline();
  renderAssetNotice();
  renderToolbarState();
  updatePrintHeader();
  renderTimeline();
  if (state.tab === "proof") renderProofState();
}

/* --------------------------------------------------------------------------
   Summary, notices, and mode controls
   -------------------------------------------------------------------------- */

function reviewRangeText(scope = state.scope) {
  const r = state.review;
  if (!r) return "";
  return `${r.from_round.label} → ${r.to_round.label}`;
}

function renderSummary() {
  const r = state.review;
  const title = $("#summaryTitle");
  const subline = $("#summarySubline");
  const statsBox = $("#trayStats");
  statsBox.replaceChildren();
  if (!r) return;
  const stats = r.stats || { changes: 0, by_type: {}, inserted: 0, deleted: 0 };
  const same = r.is_same;
  if (same) {
    title.textContent = "这是审阅基准原稿";
    subline.textContent = `${r.to_round.label} · 尚无更早的版本可比较。添加一份修改稿后，这里会出现逐处修订。`;
    return;
  }
  const n = stats.changes || 0;
  if (!n) {
    if (r.to_round && r.to_round.editable && !r.is_same) {
      title.textContent = "这是可编辑的工作副本，还没有新修订";
      subline.textContent = "切到「修订后tex」直接修改 LaTeX 源码；停止输入后会自动保存，差异也会同步到这里。";
      return;
    }
    title.textContent = r.assets && r.assets.length ? "正文与公式没有差异" : "这一轮没有可显示的修订";
    subline.textContent = `${reviewRangeText()} · ${r.main_file}`;
    if (r.assets && r.assets.length) {
      const chip = el("span", "stat-chip", `${r.assets.length} 个附属文件更新`);
      statsBox.appendChild(chip);
    }
    return;
  }
  const scope = r.scope || state.scope;
  const scopeText = scope === "cumulative"
    ? "累计对照原稿"
    : (scope === "previous" ? "相较上一轮" : `对比「${r.from_round.label}」`);
  title.replaceChildren(document.createTextNode(scopeText + "，共发现 "), el("strong", "", String(n)), document.createTextNode(" 处修订"));
  subline.textContent = `${reviewRangeText()} · 主文件 ${r.main_file}` + (stats.by_type && stats.by_type.modified ? "" : "");
  for (const type of TYPE_ORDER) {
    const count = stats.by_type[type] || 0;
    if (count) {
      const chip = el("span", "stat-chip type-" + type);
      chip.append(document.createTextNode(TYPE_LABEL[type] + " "), el("b", "", String(count)));
      statsBox.appendChild(chip);
    }
  }
  if (stats.inserted || stats.deleted) {
    statsBox.appendChild(el("span", "stat-divider"));
    const delta = el("span", "stat-chip stat-delta");
    delta.title = "按词与公式等可比较单元计数";
    delta.append(
      el("span", "delta-ins", "+" + stats.inserted),
      document.createTextNode(" "),
      el("span", "delta-del", "−" + stats.deleted),
      document.createTextNode(" 词元"),
    );
    statsBox.appendChild(delta);
  }
}

function renderPaperNotice() {
  const box = $("#paperNotice");
  box.replaceChildren();
  const r = state.review;
  if (!r) { box.hidden = true; return; }
  if (state.mode === "source") { box.hidden = true; return; }
  let icon = null;
  let text = "";
  let action = null;
  const changes = r.changes || [];
  if (r.is_same) {
    icon = "spark";
    text = "当前显示的是审阅基准。添加一份修改稿，TexProof 会在这里标出每一处增、删、改与移动。";
    action = { label: "添加修改稿", fn: () => openFolderRevisionModal() };
  } else if (!changes.length && r.to_round && r.to_round.editable) {
    icon = "file";
    text = "这是刚创建的工作副本，内容与上一版暂时相同。切到「修订后tex」即可直接修改这一版的 LaTeX 源码。";
    action = { label: "打开 TeX 编辑器", fn: () => setMode("source") };
  } else if (!changes.length) {
    icon = "check";
    text = r.assets && r.assets.length
      ? `正文与公式没有差异，但 ${r.assets.length} 个附属文件发生了更新。`
      : "两份稿件的正文、公式与结构一致，没有可显示的修订。";
  } else if (state.focusOnly) {
    icon = "spark";
    text = `只看改动：已收起未改动内容，仅保留 ${changes.length} 处修订与所在小节作为上下文。`;
    action = { label: "显示全文", fn: () => setFocusOnly(false) };
  } else {
    box.hidden = true;
    return;
  }
  box.appendChild(svgIcon(icon));
  const span = el("span", "", text);
  box.appendChild(span);
  if (action) {
    const b = el("button", "text-link", action.label);
    b.type = "button";
    b.addEventListener("click", action.fn);
    box.appendChild(b);
  }
  box.hidden = false;
}

function setFocusOnly(value) {
  if (!state.review || state.mode === "source") return;
  state.focusOnly = Boolean(value);
  savePrefs();
  renderPaper();
  renderPaperNotice();
  renderToolbarState();
  updatePrintHeader();
}

function reviewViewportTop() {
  const tray = document.querySelector(".review-tray");
  if (tray && !tray.hidden) return tray.getBoundingClientRect().bottom + 8;
  const scroller = $("#stageScroll");
  return scroller ? scroller.getBoundingClientRect().top + 8 : 0;
}

function blockForSourceLine(line) {
  if (!state.review || !Number.isFinite(line)) return null;
  const blocks = state.review.blocks || [];
  const withNew = blocks.filter((b) => b.new && Number.isFinite(b.new.line));
  return (
    withNew.find((b) => b.new.line <= line && line <= (b.new.end_line || b.new.line))
    || withNew.find((b) => b.new.line >= line)
    || withNew[withNew.length - 1]
    || null
  );
}

function captureReviewViewAnchor() {
  if (!state.review) return null;
  if (state.mode === "source") {
    const ta = $("#sourceTextarea");
    if (!ta || !state.sourceLoadedKey) return null;
    if (sourceOriginAnchor && sourceOriginView) {
      const scroller = $("#stageScroll");
      if (
        Math.abs(ta.scrollTop - sourceOriginView.textScroll) <= 2
        && scroller
        && Math.abs(scroller.scrollTop - sourceOriginView.stageScroll) <= 2
      ) {
        return { ...sourceOriginAnchor };
      }
    }
    refreshSourceLineNumbers(ta, $("#sourceLineNumbers"));
    const paddingTop = parseFloat(window.getComputedStyle(ta).paddingTop) || 0;
    let remaining = Math.max(0, ta.scrollTop - paddingTop);
    let line = 1;
    for (let i = 0; i < sourceLineHeightsCache.length; i += 1) {
      const height = sourceLineHeightsCache[i] || 20;
      if (remaining < height) { line = i + 1; break; }
      remaining -= height;
      line = i + 2;
    }
    return { sourceLine: Math.min(line, Math.max(1, sourceLineHeightsCache.length)) };
  }
  const blocks = Array.from(document.querySelectorAll("#paper .block"));
  if (!blocks.length) return null;
  const topY = reviewViewportTop();
  let chosen = blocks.find((b) => b.getBoundingClientRect().bottom > topY + 1) || blocks[blocks.length - 1];
  const uid = chosen.dataset.uid || null;
  const view = uid ? blockByUid(uid) : null;
  const rect = chosen.getBoundingClientRect();
  const offset = Math.max(0, Math.min(rect.height, topY - rect.top));
  return { uid, line: view && view.new ? view.new.line : null, offset };
}

function sourceLineForAnchor(anchor) {
  if (!anchor || !state.review) return 1;
  if (Number.isFinite(anchor.line)) return anchor.line;
  const blocks = state.review.blocks || [];
  const index = anchor.uid ? blocks.findIndex((b) => b.uid === anchor.uid) : -1;
  if (index >= 0) {
    for (let i = index; i < blocks.length; i += 1) {
      if (blocks[i].new && Number.isFinite(blocks[i].new.line)) return blocks[i].new.line;
    }
    for (let i = index - 1; i >= 0; i -= 1) {
      if (blocks[i].new && Number.isFinite(blocks[i].new.line)) return blocks[i].new.line;
    }
  }
  return 1;
}

function restoreReviewViewAnchor(anchor) {
  if (!anchor) return;
  if (state.mode === "source") {
    const ta = $("#sourceTextarea");
    if (!ta) return;
    const line = Math.max(1, Number(anchor.sourceLine) || sourceLineForAnchor(anchor));
    ta.scrollTop = sourceLineScrollTop(line, 0);
    ta.dispatchEvent(new Event("scroll"));
    const editor = $("#sourceEditor");
    if (editor) {
      const scroller = $("#stageScroll");
      if (scroller) scroller.scrollTop += editor.getBoundingClientRect().top - reviewViewportTop();
    }
    return;
  }
  let element = anchor.uid ? document.querySelector(`#paper .block[data-uid="${CSS.escape(anchor.uid)}"]`) : null;
  if (!element) {
    const block = blockForSourceLine(Number.isFinite(anchor.sourceLine) ? anchor.sourceLine : anchor.line);
    if (block) element = document.querySelector(`#paper .block[data-uid="${CSS.escape(block.uid)}"]`);
  }
  if (!element) return;
  const scroller = $("#stageScroll");
  if (!scroller) return;
  const rect = element.getBoundingClientRect();
  const offset = Math.min(anchor.offset || 0, Math.max(0, rect.height - 12));
  scroller.scrollTop += rect.top - reviewViewportTop() + offset;
}

function sourceSpanStartForBlock(block) {
  const view = block && block.new;
  if (view && Number.isInteger(view.raw_start)) return view.raw_start;
  const tokens = view && Array.isArray(view.tokens) ? view.tokens : [];
  let start = null;
  for (const token of tokens) {
    if (Number.isFinite(token.s) && (start === null || token.s < start)) start = token.s;
  }
  return start;
}

function captureAiApplyAnchor() {
  const anchor = captureReviewViewAnchor();
  if (!anchor || Number.isFinite(anchor.sourceLine)) return anchor;
  const block = anchor.uid ? blockByUid(anchor.uid) : null;
  return { ...anchor, sourceStart: sourceSpanStartForBlock(block) };
}

function blockForSourcePoint(point) {
  if (!Number.isFinite(point) || !state.review) return null;
  for (const block of state.review.blocks || []) {
    const view = block && block.new;
    if (view && Number.isInteger(view.raw_start)) {
      const start = view.raw_start;
      if (start <= point && point <= start + String(view.raw || "").length) return block;
      continue;
    }
    const tokens = view && Array.isArray(view.tokens) ? view.tokens : [];
    let low = Infinity;
    let high = -Infinity;
    for (const token of tokens) {
      if (Number.isFinite(token.s)) low = Math.min(low, token.s);
      if (Number.isFinite(token.e)) high = Math.max(high, token.e);
    }
    if (low <= point && point <= high) return block;
  }
  return null;
}

function restoreAiApplyView(anchor, applied) {
  if (!anchor) return;
  if (Number.isFinite(anchor.sourceLine)) {
    restoreReviewViewAnchor(anchor);
    return;
  }
  let target = blockForSourcePoint(anchor.sourceStart);
  if (!target && applied && Number.isFinite(applied.start)) {
    target = blockForSourcePoint(applied.start);
  }
  if (target) {
    restoreReviewViewAnchor({
      uid: target.uid,
      line: target.new && Number.isFinite(target.new.line) ? target.new.line : anchor.line,
      offset: anchor.offset || 0,
    });
  } else {
    restoreReviewViewAnchor(anchor);
  }
}

async function setMode(mode) {
  if (!["markup", "revised", "original", "source"].includes(mode) || state.mode === mode) return;
  closeAiMenu();
  const viewAnchor = captureReviewViewAnchor();
  if (state.mode === "source") {
    const saved = await flushSourceSave();
    if (!saved) {
      toast("源码还没有保存成功，请先处理保存问题再切换视图。", "error");
      return;
    }
  }
  if (mode === "source") {
    state.mode = "source";
    savePrefs();
    syncModeButtons();
    renderToolbarState();
    renderPaper();
    await ensureSourceLoaded();
    renderPaper();
    renderPaperNotice();
    updatePrintHeader();
    renderToolbarState();
    restoreReviewViewAnchor(viewAnchor);
    sourceOriginAnchor = viewAnchor && !Number.isFinite(viewAnchor.sourceLine) ? { ...viewAnchor } : null;
    sourceOriginView = sourceOriginAnchor
      ? {
          textScroll: $("#sourceTextarea")?.scrollTop || 0,
          stageScroll: $("#stageScroll")?.scrollTop || 0,
        }
      : null;
    return;
  }
  state.mode = mode;
  savePrefs();
  syncModeButtons();
  renderPaper();
  renderPaperNotice();
  updatePrintHeader();
  updateChangeCardStates();
  renderToolbarState();
  restoreReviewViewAnchor(viewAnchor);
  sourceOriginAnchor = null;
  sourceOriginView = null;
}

function normalizeScopeForSelection(project, round) {
  if (!project || !round) return;
  const rounds = project.rounds || [];
  const toIndex = rounds.findIndex((r) => r.id === round.id);
  const wasCustom = !["previous", "cumulative"].includes(state.scope);
  let next = state.scope;
  if (wasCustom) {
    const fromIndex = rounds.findIndex((r) => r.id === state.scope);
    if (toIndex <= 0 || fromIndex < 0 || fromIndex >= toIndex) next = "previous";
    else if (fromIndex === toIndex - 1) next = "previous";
    else if (fromIndex === 0) next = "cumulative";
  }
  if (next !== state.scope) {
    state.scope = next;
    savePrefs();
    if (wasCustom) toast("所选对比版本已不在当前版本之前，已切回更合适的比较范围。", "info", 3800);
  }
}

function renderScopeVersionSelect() {
  const select = $("#scopeVersionSelect");
  if (!select) return;
  const project = state.project;
  const round = state.round;
  const others = [];
  if (project && round) {
    const index = project.rounds.findIndex((r) => r.id === round.id);
    // Skip the immediate previous (its own button) and the baseline
    // (the "对照原稿" button); every other earlier round is selectable.
    for (let i = index - 2; i > 0; i -= 1) others.push(project.rounds[i]);
  }
  select.replaceChildren();
  const placeholder = document.createElement("option");
  placeholder.value = "";
  placeholder.textContent = others.length ? "对比其他版本…" : ((project && round && round.seq > 0) ? "没有其他历史版本" : "对比其他版本…");
  select.appendChild(placeholder);
  others.forEach((r) => {
    const opt = document.createElement("option");
    opt.value = r.id;
    opt.textContent = `第 ${r.seq} 轮 · ${r.label}`;
    select.appendChild(opt);
  });
  const custom = Boolean(project && round && !["previous", "cumulative"].includes(state.scope)
    && others.some((r) => r.id === state.scope));
  select.value = custom ? state.scope : "";
  select.disabled = !project || !round || !others.length || round.seq === 0 || state.mode === "source";
  select.classList.toggle("is-active", custom);
  select.title = custom
    ? `当前对比：${(project.rounds.find((r) => r.id === state.scope) || {}).label || ""}`
    : (others.length ? "选择任意更早的版本作为比较基准" : "没有其他更早版本；可用上面的两个按钮");
}

async function setScope(scope) {
  if (!state.project || !state.round || state.round.seq === 0) return;
  if (state.mode === "source") return;
  if (!["previous", "cumulative"].includes(scope)) {
    const rounds = state.project.rounds || [];
    const toIndex = rounds.findIndex((r) => r.id === state.round.id);
    const fromIndex = rounds.findIndex((r) => r.id === scope);
    if (!(toIndex > 0 && fromIndex >= 0 && fromIndex < toIndex)) {
      renderScopeVersionSelect();
      return;
    }
  }
  if (state.scope === scope) return;
  state.scope = scope;
  savePrefs();
  await loadReview();
}

async function setTab(tab) {
  if (!["review", "proof"].includes(tab) || state.tab === tab) return;
  closeAiMenu();
  if (tab !== "review" && state.mode === "source") {
    const saved = await flushSourceSave();
    if (!saved) {
      toast("源码还没有保存成功，请先处理保存问题再离开。", "error");
      return;
    }
  }
  state.tab = tab;
  renderToolbarState();
  $("#stageScroll").scrollTop = 0;
  closeMenus();
  if (tab === "proof") ensureProof();
}

function setRightTab(tab) {
  if (!["changes", "outline"].includes(tab)) return;
  state.rightTab = tab;
  renderToolbarState();
}

/* --------------------------------------------------------------------------
   Source workbench: editable latest working copy
   -------------------------------------------------------------------------- */

function replaceProjectInState(updatedProject) {
  if (!updatedProject || !updatedProject.id) return;
  const idx = state.projects.findIndex((p) => p.id === updatedProject.id);
  if (idx >= 0) state.projects[idx] = updatedProject;
  else state.projects.push(updatedProject);
  if (state.project && state.project.id === updatedProject.id) {
    const currentRoundId = state.round ? state.round.id : null;
    state.project = updatedProject;
    state.round = updatedProject.rounds.find((r) => r.id === currentRoundId) || updatedProject.rounds[updatedProject.rounds.length - 1];
  }
}

function resetSourceState() {
  if (sourceSaveTimer) {
    clearTimeout(sourceSaveTimer);
    sourceSaveTimer = null;
  }
  sourceLoadSeq += 1;
  state.sourceText = "";
  state.sourceSavedText = "";
  state.sourceLoadedKey = null;
  state.sourceEditable = false;
  state.sourceLoading = false;
  state.sourceError = null;
  state.sourceDirty = false;
  state.sourceSaving = false;
  state.sourceSavedAt = null;
  state.sourceFlushPromise = null;
  sourceOriginAnchor = null;
  sourceOriginView = null;
  const ta = document.getElementById("sourceTextarea");
  if (ta) {
    ta.value = "";
    ta.readOnly = true;
    ta.disabled = false;
    ta.placeholder = "";
  }
  resetSourceLineNumbers();
}

function resetSourceLineNumbers() {
  if (sourceLineNumberRaf) {
    cancelAnimationFrame(sourceLineNumberRaf);
    sourceLineNumberRaf = 0;
  }
  sourceLineNumberSignature = "";
  sourceLineHeightsCache = [];
  const box = document.getElementById("sourceLineNumbers");
  const inner = document.getElementById("sourceLineNumbersInner");
  if (inner) inner.replaceChildren();
  if (box) {
    box.scrollTop = 0;
    delete box.dataset.lines;
  }
}

function measureSourceLineHeights(ta, lines) {
  const cs = window.getComputedStyle(ta);
  const lineHeight = parseFloat(cs.lineHeight) || 20;
  const horizontalPadding = (parseFloat(cs.paddingLeft) || 0) + (parseFloat(cs.paddingRight) || 0);
  const contentWidth = Math.max(80, ta.clientWidth - horizontalPadding);
  const mirror = document.createElement("div");
  mirror.setAttribute("aria-hidden", "true");
  Object.assign(mirror.style, {
    position: "fixed", left: "-100000px", top: "0", visibility: "hidden", pointerEvents: "none",
    boxSizing: "content-box", width: contentWidth + "px",
    fontFamily: cs.fontFamily, fontSize: cs.fontSize, fontWeight: cs.fontWeight, fontStyle: cs.fontStyle,
    lineHeight: cs.lineHeight, letterSpacing: cs.letterSpacing, tabSize: cs.tabSize,
    whiteSpace: "pre-wrap", overflowWrap: "anywhere", wordBreak: "break-word",
  });
  const frag = document.createDocumentFragment();
  for (const line of lines) {
    const row = document.createElement("div");
    row.style.minHeight = lineHeight + "px";
    row.style.whiteSpace = "pre-wrap";
    row.style.overflowWrap = "anywhere";
    row.style.wordBreak = "break-word";
    row.textContent = line === "" ? " " : line;
    frag.appendChild(row);
  }
  mirror.appendChild(frag);
  document.body.appendChild(mirror);
  const heights = Array.from(mirror.children, (row) => Math.max(lineHeight, row.getBoundingClientRect().height));
  mirror.remove();
  return heights;
}

function refreshSourceLineNumbers(ta, box) {
  if (!ta || !box) return;
  const signature = ta.clientWidth + "|" + ta.value;
  if (signature === sourceLineNumberSignature) {
    box.scrollTop = ta.scrollTop;
    return;
  }
  const lines = ta.value.split("\n");
  const heights = measureSourceLineHeights(ta, lines);
  const inner = document.getElementById("sourceLineNumbersInner");
  if (!inner) return;
  const frag = document.createDocumentFragment();
  heights.forEach((height, index) => {
    const num = el("span", "source-line-number", String(index + 1));
    num.style.height = height + "px";
    frag.appendChild(num);
  });
  inner.replaceChildren(frag);
  sourceLineNumberSignature = signature;
  sourceLineHeightsCache = heights;
  box.dataset.lines = String(lines.length);
  box.scrollTop = ta.scrollTop;
}

function scheduleSourceLineNumbers(ta, box) {
  if (sourceLineNumberRaf) return;
  sourceLineNumberRaf = requestAnimationFrame(() => {
    sourceLineNumberRaf = 0;
    const textarea = document.getElementById("sourceTextarea");
    const lineNumbers = document.getElementById("sourceLineNumbers");
    refreshSourceLineNumbers(textarea, lineNumbers);
  });
}

function sourceLineScrollTop(lineNumber, contextLines = 5) {
  const ta = document.getElementById("sourceTextarea");
  const box = document.getElementById("sourceLineNumbers");
  if (!ta || !box) return 0;
  refreshSourceLineNumbers(ta, box);
  const cs = window.getComputedStyle(ta);
  const lineHeight = parseFloat(cs.lineHeight) || 20;
  const paddingTop = parseFloat(cs.paddingTop) || 0;
  const count = Math.max(1, Math.min(lineNumber, sourceLineHeightsCache.length || 1));
  let top = paddingTop;
  for (let i = 0; i < count - 1; i += 1) top += sourceLineHeightsCache[i] || lineHeight;
  return Math.max(0, top - lineHeight * contextLines);
}

function sourceKey() {
  return state.project && state.round ? `${state.project.id}:${state.round.id}` : "";
}

async function ensureSourceLoaded(force = false) {
  if (!state.project || !state.round) return;
  const pid = state.project.id;
  const rid = state.round.id;
  const key = sourceKey();
  if (!force && state.sourceLoadedKey === key) {
    state.sourceLoading = false;
    return;
  }
  const seq = ++sourceLoadSeq;
  if (sourceSaveTimer) {
    clearTimeout(sourceSaveTimer);
    sourceSaveTimer = null;
  }
  state.sourceLoading = true;
  state.sourceError = null;
  state.sourceLoadedKey = null;
  state.sourceEditable = false;
  state.sourceDirty = false;
  state.sourceSaving = false;
  state.sourceSavedAt = null;
  state.sourceFlushPromise = null;
  const ta = document.getElementById("sourceTextarea");
  ta.value = "";
  ta.readOnly = true;
  ta.disabled = true;
  ta.placeholder = "正在读取 main.tex…";
  if (state.mode === "source") updateSourceUI();
  try {
    const res = await api(`/api/projects/${encodeURIComponent(pid)}/rounds/${encodeURIComponent(rid)}/source`);
    if (seq !== sourceLoadSeq || !state.project || state.project.id !== pid || !state.round || state.round.id !== rid) return;
    replaceProjectInState(res.project);
    state.sourceText = res.text;
    state.sourceSavedText = res.text;
    state.sourceLoadedKey = key;
    state.sourceEditable = Boolean(res.editable);
    state.sourceLoading = false;
    state.sourceError = null;
    state.sourceDirty = false;
    state.sourceSaving = false;
    state.sourceSavedAt = (res.round && res.round.edited_at) || null;
    ta.value = res.text;
    ta.disabled = false;
    ta.readOnly = !state.sourceEditable;
    ta.placeholder = "";
    if (state.mode === "source") updateSourceUI();
  } catch (err) {
    if (seq !== sourceLoadSeq) return;
    state.sourceLoading = false;
    state.sourceLoadedKey = null;
    state.sourceEditable = false;
    state.sourceError = err.message || "无法读取主文件。";
    ta.disabled = false;
    ta.readOnly = true;
    ta.placeholder = "无法读取 main.tex：" + state.sourceError;
    if (state.mode === "source") updateSourceUI();
  }
}

function updateSourceUI() {
  const ta = document.getElementById("sourceTextarea");
  if (!ta) return;
  const loading = state.sourceLoading;
  const loaded = Boolean(state.sourceLoadedKey);
  const editable = state.sourceEditable && loaded;
  const sourcePill = document.getElementById("sourceAccessPill");
  const notice = document.getElementById("sourceReadonlyNotice");
  const saveBtn = document.getElementById("saveSourceBtn");
  const copyBtn = document.getElementById("sourceCopyBtn");
  const status = document.getElementById("sourceSaveStatus");
  const statusText = document.getElementById("sourceSaveStatusText");
  const fileLabel = document.getElementById("sourceFileLabel");
  const mainFile = (state.project && state.project.main_file) || "main.tex";

  ta.disabled = loading;
  ta.readOnly = loading || !editable;
  if (fileLabel) fileLabel.textContent = mainFile;
  if (sourcePill) {
    const editableLabel = state.round && state.round.origin === "upload" ? "可编辑上传版" : "可编辑工作副本";
    sourcePill.textContent = loading ? "正在读取" : editable ? editableLabel : (state.sourceError && !loaded ? "读取失败" : "只读版本");
    sourcePill.classList.toggle("is-readonly", loading || !editable);
  }
  const sub = document.getElementById("sourceEditorSub");
  if (sub) {
    sub.textContent = editable
      ? "修改只写入这一轮的最新版本；旧版本和其他轮次不会被改动。"
      : "这一版仅用于查看源码。需要继续修改时，请复制最新版为新的工作副本。";
  }
  if (notice) {
    notice.hidden = loading || !loaded || editable || Boolean(state.sourceError && !loaded);
    if (!notice.hidden) {
      const rounds = state.project ? state.project.rounds : [];
      const latest = rounds[rounds.length - 1];
      const isLatest = Boolean(latest && state.round && latest.id === state.round.id);
      document.getElementById("sourceReadonlyTitle").textContent = state.round && state.round.seq === 0
        ? "原稿基准只读"
        : (isLatest ? "最新版本为只读" : "历史版本为只读");
      document.getElementById("sourceReadonlyText").textContent = state.round && state.round.seq === 0
        ? "原稿是审阅基准，不能在网页里直接改写；请用「复制最新版继续修订」创建可编辑工作副本。"
        : "只有最新一轮可以写入 main.tex；历史版本始终保持只读快照。";
    }
  }
  if (copyBtn) copyBtn.disabled = state.cloningRound || state.uploading;
  if (saveBtn) {
    saveBtn.hidden = !editable;
    saveBtn.disabled = !editable || loading || state.sourceSaving || (!state.sourceDirty && !state.sourceError);
  }
  if (status) {
    let cls = "source-save-status";
    let msg;
    if (loading) {
      cls += " is-saving";
      msg = "正在读取 main.tex…";
    } else if (!loaded && state.sourceError) {
      cls += " is-error";
      msg = "读取失败：" + truncateText(state.sourceError, 96);
    } else if (!loaded) {
      msg = "尚未载入";
    } else if (state.sourceSaving) {
      cls += " is-saving";
      msg = "正在保存到 main.tex…";
    } else if (state.sourceError) {
      cls += " is-error";
      msg = "保存失败：" + truncateText(state.sourceError, 96);
    } else if (state.sourceDirty) {
      cls += " is-dirty";
      msg = "有未保存的修改，停止输入后自动保存…";
    } else if (!editable) {
      msg = "只读版本，不会写入任何文件";
    } else if (state.sourceSavedAt) {
      cls += " is-saved";
      msg = `已自动保存到 ${mainFile} · ${fmtClock(state.sourceSavedAt)}`;
    } else {
      cls += " is-saved";
      msg = `已载入 ${mainFile}，修改会自动保存`;
    }
    status.className = cls;
    if (statusText) statusText.textContent = msg;
  }
  const hint = document.getElementById("sourceEditorHint");
  if (hint) {
    hint.textContent = editable
      ? "修改会在停止输入后自动保存到这一轮的 main.tex；Ctrl+S 可立即保存。"
      : "只读模式：不会写入任何文件。";
  }
  const lineNumbers = document.getElementById("sourceLineNumbers");
  if (lineNumbers) {
    lineNumbers.scrollTop = ta.scrollTop;
    scheduleSourceLineNumbers(ta, lineNumbers);
  }
  const meta = document.getElementById("sourceEditorMeta");
  if (meta) meta.textContent = loaded ? `${ta.value.split("\n").length} 行 · ${ta.value.length.toLocaleString("zh-CN")} 字符` : "—";
}

function renderSourceEditor() {
  document.getElementById("sourceEditor").hidden = false;
  document.getElementById("paper").hidden = true;
  updateSourceUI();
}

function scheduleSourceSave() {
  if (sourceSaveTimer) clearTimeout(sourceSaveTimer);
  sourceSaveTimer = window.setTimeout(() => {
    sourceSaveTimer = null;
    flushSourceSave();
  }, 900);
}

function onSourceInput() {
  if (!state.sourceEditable || state.sourceLoading) return;
  const ta = document.getElementById("sourceTextarea");
  state.sourceText = ta.value;
  state.sourceDirty = state.sourceText !== state.sourceSavedText;
  if (!state.sourceDirty) state.sourceError = null;
  scheduleSourceSave();
  updateSourceUI();
}

async function refreshReviewAfterEdit(pid, rid, scope, digest) {
  if (state.loadingReview) return;
  if (!state.project || state.project.id !== pid || !state.round || state.round.id !== rid || state.scope !== scope) return;
  try {
    const review = await api(`/api/projects/${encodeURIComponent(pid)}/rounds/${encodeURIComponent(rid)}/review?scope=${encodeURIComponent(scope)}`);
    if (!state.project || state.project.id !== pid || !state.round || state.round.id !== rid || state.scope !== scope || state.round.digest !== digest) return;
    state.review = review;
    configureRenderer(review);
    const changes = review.changes || [];
    if (state.activeChange && !changes.some((c) => c.seq === state.activeChange)) {
      state.activeChange = changes.length ? changes[0].seq : null;
    } else if (!state.activeChange && changes.length) {
      state.activeChange = changes[0].seq;
    }
    renderSummary();
    renderChangeList();
    renderOutline();
    renderAssetNotice();
    renderTimeline();
    updatePrintHeader();
    renderToolbarState();
    if (state.mode !== "source") renderPaper();
    updateSourceUI();
  } catch (err) {
    // A successful save must not be reported as failed just because the
    // follow-up summary refresh encountered a transient network error.
    console.warn("refresh review after edit failed", err);
  }
}

function flushSourceSave() {
  if (sourceSaveTimer) {
    clearTimeout(sourceSaveTimer);
    sourceSaveTimer = null;
  }
  if (state.sourceFlushPromise) return state.sourceFlushPromise;
  if (state.sourceLoading) return Promise.resolve(false);
  if (!state.sourceEditable || !state.sourceDirty) return Promise.resolve(true);
  const run = (async () => {
    let ok = true;
    while (state.sourceEditable && state.sourceDirty && !state.sourceLoading) {
      if (!state.project || !state.round) { ok = false; break; }
      const pid = state.project.id;
      const rid = state.round.id;
      const snapshot = state.sourceText;
      state.sourceSaving = true;
      state.sourceError = null;
      updateSourceUI();
      try {
        const res = await api(`/api/projects/${encodeURIComponent(pid)}/rounds/${encodeURIComponent(rid)}/source`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text: snapshot }),
        });
        if (!state.project || state.project.id !== pid || !state.round || state.round.id !== rid) break;
        replaceProjectInState(res.project);
        // The compiled proof is keyed by content; an edit must invalidate the
        // in-browser copy as well as the server-side content-addressed cache.
        state.proof = null;
        state.proofByVariant = {};
        state.proofVariant = null;
        state.proofError = null;
        state.proofLoading = false;
        state.proofPendingKind = null;
        proofRequestId += 1;
        state.sourceSavedAt = res.saved_at;
        state.sourceSavedText = snapshot;
        state.sourceDirty = state.sourceText !== snapshot;
        state.sourceSaving = false;
        updateSourceUI();
        await refreshReviewAfterEdit(pid, rid, state.scope, res.round.digest);
      } catch (err) {
        state.sourceSaving = false;
        state.sourceError = err.message || "保存失败";
        updateSourceUI();
        toast("自动保存失败：" + (err.message || "未知错误"), "error");
        ok = false;
        break;
      }
      // If the user typed while the request was in flight, loop and save the
      // newest snapshot after a tiny pause.
      if (state.sourceDirty) await new Promise((resolve) => window.setTimeout(resolve, 220));
    }
    state.sourceSaving = false;
    if (state.sourceFlushPromise === run) state.sourceFlushPromise = null;
    updateSourceUI();
    return ok && !state.sourceDirty;
  })();
  state.sourceFlushPromise = run;
  return run;
}

async function saveSourceByButton() {
  const ok = await flushSourceSave();
  if (ok) toast("已保存到这一轮的 main.tex。", "success", 2600);
  else if (state.sourceError) toast("保存失败：" + state.sourceError, "error", 5000);
}

async function duplicateLatestRound() {
  if (!state.project || state.cloningRound) return;
  if (state.sourceDirty || state.sourceFlushPromise) {
    const saved = await flushSourceSave();
    if (!saved) {
      toast("当前修改还没有保存成功，请先处理保存问题再复制。", "error");
      return;
    }
  }
  const pid = state.project.id;
  state.cloningRound = true;
  const railBtn = $("#duplicateRoundBtn");
  railBtn.disabled = true;
  railBtn.classList.add("is-busy");
  const sourceCopy = $("#sourceCopyBtn");
  if (sourceCopy) sourceCopy.disabled = true;
  try {
    const response = await api(`/api/projects/${encodeURIComponent(pid)}/revisions/copy`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    await refreshState();
    const updated = findProject(pid) || response.project;
    const newRound = updated.rounds[updated.rounds.length - 1];
    state.scope = "cumulative";
    state.focusOnly = false;
    state.mode = "markup";
    state.tab = "review";
    resetSourceState();
    savePrefs();
    toggleRail(false);
    await enterSelection(updated, newRound);
    await setMode("source");
    toast(`已复制最新版为「${newRound.label}」。现在可以直接修改 main.tex，停止输入后会自动保存。`, "success", 6000);
    announceCardUpdate(response.card_update);
  } catch (err) {
    toast("复制最新版失败：" + (err.message || "未知错误"), "error", 6000);
  } finally {
    state.cloningRound = false;
    railBtn.disabled = false;
    railBtn.classList.remove("is-busy");
    if (sourceCopy) sourceCopy.disabled = false;
    updateSourceUI();
    syncDeleteLatestCopyButton();
  }
}

function syncDeleteLatestCopyButton() {
  const btn = document.getElementById("deleteLatestCopyBtn");
  if (!btn) return;
  const rounds = state.project ? state.project.rounds || [] : [];
  const latest = rounds[rounds.length - 1];
  const canDelete = Boolean(
    latest && ["upload", "manual_copy"].includes(latest.origin) && rounds.length > 1
  );
  btn.hidden = !canDelete;
  btn.disabled = !canDelete || state.cloningRound || state.deletingCopy || state.uploading;
  if (canDelete) {
    const isUpload = latest.origin === "upload";
    const titleNode = btn.querySelector("strong");
    const subNode = btn.querySelector("small");
    if (titleNode) titleNode.textContent = isUpload ? "删除最新上传版本" : "删除刚复制的工作副本";
    if (subNode) subNode.textContent = isUpload ? "丢弃这一版，回到上一版" : "误触复制时撤销，回到上一版";
    btn.title = `删除${isUpload ? "最新上传版本" : "最新工作副本"}「${latest.label}」并回到上一版（会要求确认）`;
  }
}

async function deleteLatestWorkingCopy() {
  if (!state.project || state.deletingCopy) return;
  const rounds = state.project.rounds || [];
  const latest = rounds[rounds.length - 1];
  if (!latest || !["upload", "manual_copy"].includes(latest.origin) || rounds.length <= 1) return;
  if (state.sourceDirty || state.sourceFlushPromise) {
    const saved = await flushSourceSave();
    if (!saved) {
      toast("当前修改还没有保存成功，请先处理保存问题再删除。", "error");
      return;
    }
  }
  const kind = latest.origin === "upload" ? "最新上传版本" : "最新工作副本";
  const editedNote = latest.edited_at ? "（包含网页里保存过的修改）" : "";
  const message = [
    `删除${kind}「${latest.label}」${editedNote}？`,
    "这一轮快照会从本机项目中移除，包括网页里对它的所有修改，无法恢复。",
    "前面的版本会成为最新版本；如果它是上传的修订或网页工作副本，会恢复为可编辑。",
  ].join("\n\n");
  if (!window.confirm(message)) return;
  const pid = state.project.id;
  const currentRoundId = state.round ? state.round.id : null;
  state.deletingCopy = true;
  syncDeleteLatestCopyButton();
  try {
    const res = await api(`/api/projects/${encodeURIComponent(pid)}/rounds/${encodeURIComponent(latest.id)}`, {
      method: "DELETE",
    });
    closeAiUI();
    await refreshState();
    const updated = findProject(pid) || res.project;
    let target = updated.rounds.find((r) => r.id === currentRoundId && r.id !== res.deleted_round_id);
    if (!target) target = updated.rounds[updated.rounds.length - 1];
    if (target && target.seq === 0 && state.scope === "cumulative") {
      state.scope = "previous";
      savePrefs();
    }
    state.deletingCopy = false;
    await enterSelection(updated, target);
    toast(`已删除${kind}「${latest.label}」，已回到上一版。`, "success", 4200);
  } catch (err) {
    toast("删除版本失败：" + (err.message || "未知错误"), "error", 6000);
  } finally {
    state.deletingCopy = false;
    syncDeleteLatestCopyButton();
  }
}

/* --------------------------------------------------------------------------
   AI settings, paper card, context menu and preview drawer
   -------------------------------------------------------------------------- */

function aiConfigured() {
  return !!(state.aiSettings && state.aiSettings.configured);
}

function aiRoundIsLatest() {
  if (!state.project || !state.round) return false;
  const rounds = state.project.rounds || [];
  return rounds.length > 0 && rounds[rounds.length - 1].id === state.round.id;
}

function updateAIBodyClass() {
  document.body.classList.toggle("ai-ready", aiConfigured());
}

async function loadAISettings() {
  try {
    state.aiSettings = await api("/api/ai/settings");
  } catch (err) {
    if (!state.aiSettings) {
      state.aiSettings = {
        configured: false, base_url: "", model: "", reasoning_effort: "",
        has_api_key: false, api_key_hint: "",
      };
    }
  }
  updateAIBodyClass();
  return state.aiSettings;
}

async function loadPreferences() {
  try {
    const data = await api("/api/preferences");
    state.preferences = {
      auto_card_on_create: Boolean(data.auto_card_on_create),
      card_update_interval: Number.isInteger(data.card_update_interval) ? data.card_update_interval : 1,
    };
  } catch (err) {
    // Keep the local defaults when preferences cannot be read.
  }
  return state.preferences;
}

function aiSetSettingsStatus(message, tone = "") {
  const box = $("#aiSettingsStatus");
  if (!box) return;
  box.hidden = !message;
  box.className = "ai-settings-status" + (tone ? " " + tone : "");
  box.textContent = message || "";
}

function syncAIEffortUI() {
  const protocol = $("#aiProtocolSelect").value;
  const select = $("#aiEffortSelect");
  for (const option of select.options) {
    option.disabled = protocol === "anthropic" && ["medium", "xhigh", "minimal"].includes(option.value);
  }
  if (select.selectedOptions[0]?.disabled) select.value = "high";
}

function fillAISettingsForm() {
  const s = state.aiSettings || {};
  const hasSaved = Boolean(s.updated_at);
  $("#aiProtocolSelect").value = hasSaved ? (s.protocol || "openai") : "anthropic";
  $("#aiBaseUrlInput").value = s.base_url || (hasSaved ? "" : "https://api.deepseek.com/anthropic");
  $("#aiModelInput").value = s.model || (hasSaved ? "" : "deepseek-flash");
  $("#aiEffortSelect").value = s.reasoning_effort !== undefined && hasSaved ? (s.reasoning_effort || "") : "high";
  syncAIEffortUI();
  const pref = state.preferences || {};
  $("#autoCardCreateToggle").checked = Boolean(pref.auto_card_on_create);
  const intervalSelect = $("#cardUpdateIntervalSelect");
  const intervalValue = String(pref.card_update_interval ?? 1);
  if (!Array.from(intervalSelect.options).some((option) => option.value === intervalValue)) {
    const extra = el("option", "", "每 " + intervalValue + " 个新版本");
    extra.value = intervalValue;
    intervalSelect.appendChild(extra);
  }
  intervalSelect.value = intervalValue;
  $("#aiApiKeyInput").value = "";
  $("#aiApiKeyInput").placeholder = s.has_api_key
    ? "已保存（" + (s.api_key_hint || "已设置") + "）；留空则保留现有 Key"
    : "sk-…（必填）";
  $("#aiApiKeyHint").textContent = s.has_api_key ? "已保存 " + (s.api_key_hint || "") : "尚未保存";
  $("#aiClearKeyBtn").disabled = !s.has_api_key;
  aiSetSettingsStatus("");
}

function formatAICardText(card) {
  if (!card) return "尚未生成。第一次使用润色时会自动生成。";
  const lines = [];
  if (card.field) lines.push("研究领域：" + card.field);
  if (card.research_problem) lines.push("研究问题：" + card.research_problem);
  if (card.approach) lines.push("核心方法：" + card.approach);
  if (card.contributions && card.contributions.length) lines.push("主要贡献：\n- " + card.contributions.join("\n- "));
  if (card.style) lines.push("写作风格：" + card.style);
  if (card.key_terms && card.key_terms.length) lines.push("关键术语：" + card.key_terms.join("；"));
  if (card.protect && card.protect.length) lines.push("请勿改动：" + card.protect.join("；"));
  return lines.join("\n");
}

async function renderAICardPanel() {
  const panel = $("#aiCardPanel");
  if (!panel) return;
  if (!state.project) { panel.hidden = true; return; }
  panel.hidden = false;
  const text = $("#aiCardText");
  const refresh = $("#aiCardRefreshBtn");
  refresh.disabled = !aiConfigured();
  try {
    const data = await api(`/api/projects/${encodeURIComponent(state.project.id)}/ai/card`);
    let out = formatAICardText(data.card);
    if (data.card && data.current === false) out += "\n\n（论文结构或摘要已经变化，下一次润色前会自动重新生成背景卡。）";
    text.textContent = out;
  } catch (err) {
    text.textContent = "读取论文背景卡失败：" + (err.message || "未知错误");
  }
}

async function openAISettings() {
  closeAiMenu();
  closeAiDrawer();
  await Promise.all([loadAISettings(), loadPreferences()]);
  fillAISettingsForm();
  openModal("aiSettingsModal");
  renderAICardPanel();
}

function collectAISettingsForm() {
  return {
    protocol: $("#aiProtocolSelect").value,
    base_url: $("#aiBaseUrlInput").value,
    model: $("#aiModelInput").value,
    api_key: $("#aiApiKeyInput").value,
    reasoning_effort: $("#aiEffortSelect").value,
  };
}

async function saveAISettingsForm(event) {
  event.preventDefault();
  const btn = $("#aiSaveBtn");
  if (btn.disabled) return;
  btn.disabled = true;
  aiSetSettingsStatus("正在保存设置…", "is-busy");
  try {
    const [aiSettings, preferences] = await Promise.all([
      api("/api/ai/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(collectAISettingsForm()),
      }),
      api("/api/preferences", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          auto_card_on_create: $("#autoCardCreateToggle").checked,
          card_update_interval: Number($("#cardUpdateIntervalSelect").value),
        }),
      }),
    ]);
    state.aiSettings = aiSettings;
    state.preferences = preferences;
    updateAIBodyClass();
    fillAISettingsForm();
    $("#aiCardRefreshBtn").disabled = !aiConfigured();
    aiSetSettingsStatus(
      state.aiSettings.configured
        ? "设置已保存。正文上的 AI 润色已经可用。"
        : "设置已保存，但还没有填写 API Key，AI 润色暂时不可用。",
      state.aiSettings.configured ? "" : "is-busy",
    );
    if (state.aiSettings.configured) {
      toast("AI 设置已保存。现在可以回到正文，单击当前文字使用润色。", "success", 4200);
    }
  } catch (err) {
    aiSetSettingsStatus(err.message || "保存设置失败。", "is-error");
  } finally {
    btn.disabled = false;
  }
}

async function testAISettings() {
  const btn = $("#aiTestBtn");
  if (btn.disabled) return;
  btn.disabled = true;
  aiSetSettingsStatus("正在发送一条很小的测试请求…", "is-busy");
  try {
    const data = await api("/api/ai/settings/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(collectAISettingsForm()),
    });
    aiSetSettingsStatus(
      "连接成功：模型 " + (data.model || "已响应") + " · " + data.latency_ms + " ms" +
      (data.reply ? "\n回复：" + data.reply : ""),
      "",
    );
  } catch (err) {
    aiSetSettingsStatus("连接失败：" + (err.message || "未知错误"), "is-error");
  } finally {
    btn.disabled = false;
  }
}

async function clearAIKey() {
  const s = state.aiSettings;
  if (!s || !s.has_api_key) return;
  if (!window.confirm("确定清除已保存的 API Key 吗？清除后 AI 润色会变为不可用，正文内容不会受影响。")) return;
  try {
    state.aiSettings = await api("/api/ai/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        protocol: s.protocol || "openai",
        base_url: s.base_url || "",
        model: s.model || "",
        reasoning_effort: s.reasoning_effort || "",
        api_key: "",
        clear_api_key: true,
      }),
    });
    updateAIBodyClass();
    fillAISettingsForm();
    $("#aiCardRefreshBtn").disabled = !aiConfigured();
    aiSetSettingsStatus("已清除 API Key。AI 润色现在不可用。", "is-busy");
  } catch (err) {
    aiSetSettingsStatus(err.message || "清除密钥失败。", "is-error");
  }
}

async function refreshAICard() {
  if (!state.project) return;
  const btn = $("#aiCardRefreshBtn");
  if (btn.disabled) return;
  btn.disabled = true;
  const old = btn.textContent;
  btn.textContent = "生成中…";
  try {
    await api(`/api/projects/${encodeURIComponent(state.project.id)}/ai/card/refresh`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    await renderAICardPanel();
    aiSetSettingsStatus("论文背景卡已重新生成。", "");
  } catch (err) {
    aiSetSettingsStatus("生成论文背景卡失败：" + (err.message || "未知错误"), "is-error");
  } finally {
    btn.textContent = old;
    btn.disabled = !aiConfigured();
  }
}

function closeAiMenu() {
  const menu = document.getElementById("aiContextMenu");
  if (menu) menu.hidden = true;
  aiMenuState = null;
}

function closeAiDrawer() {
  const layer = document.getElementById("aiDrawerLayer");
  if (layer) layer.hidden = true;
  aiSession = null;
  aiSuggestSeq += 1;
}

function closeAiUI() {
  closeAiMenu();
  closeAiDrawer();
}

function aiActionTitle(action) {
  return { word: "换词候选", sentence: "润色该句", paragraph: "润色该段", custom: "自定义所选" }[action] || "AI 润色";
}

function offsetForSourceLine(text, lineNumber) {
  if (!Number.isFinite(lineNumber) || lineNumber <= 1) return 0;
  let pos = 0;
  for (let line = 1; line < lineNumber; line += 1) {
    const next = text.indexOf("\n", pos);
    if (next < 0) return text.length;
    pos = next + 1;
  }
  return pos;
}

async function locateSourceRange(start, end) {
  if (!state.review) return false;
  closeAiMenu();
  if (state.tab !== "review") await setTab("review");
  if (state.tab !== "review") return false;
  if (state.mode !== "source") await setMode("source");
  if (state.mode !== "source") return false;
  const ta = $("#sourceTextarea");
  if (!ta) return false;
  const len = ta.value.length;
  const s = Math.max(0, Math.min(Number.isFinite(start) ? start : 0, len));
  let e = Math.max(s, Math.min(Number.isFinite(end) ? end : s, len));
  if (e === s && s < len) e = s + 1;
  ta.focus({ preventScroll: true });
  ta.setSelectionRange(s, e);
  const lineNumber = ta.value.slice(0, s).split("\n").length;
  ta.scrollTop = sourceLineScrollTop(lineNumber);
  ta.dispatchEvent(new Event("scroll"));
  const editor = $("#sourceEditor");
  if (editor) {
    const tray = document.querySelector(".review-tray");
    if (tray) editor.style.scrollMarginTop = (tray.getBoundingClientRect().height + 10) + "px";
    editor.scrollIntoView({ behavior: "instant", block: "start" });
  }
  return true;
}

async function locateSourceBlock(view) {
  if (!view) return false;
  let start = Number.isInteger(view.raw_start) ? view.raw_start : null;
  let end = start !== null && typeof view.raw === "string" ? start + view.raw.length : null;
  if (start === null) {
    if (!state.sourceText) {
      const saved = await flushSourceSave();
      if (!saved) return false;
      await setMode("source");
    }
    const text = state.sourceText || "";
    start = offsetForSourceLine(text, view.line);
    end = view.end_line ? offsetForSourceLine(text, view.end_line + 1) : start + 1;
    if (end <= start) end = start + 1;
    if (view.end_line && end > start && text[end - 1] === "\n") end -= 1;
  }
  return locateSourceRange(start, end);
}

async function onPaperPointerDown(event) {
  if (event.button !== 0) return;
  // Nothing else is needed here today; pointerup resolves the selection after
  // the browser has finished adjusting it.
}

function aiSelectionFromRange(range) {
  const paper = $("#paper");
  if (!paper || !range || range.collapsed) return null;
  if (!paper.contains(range.startContainer) || !paper.contains(range.endContainer)) return null;
  for (const old of paper.querySelectorAll(".diff-del, .move-origin-block, .source-details")) {
    if (range.intersectsNode(old)) return { invalidOld: true };
  }
  const hits = Array.from(paper.querySelectorAll(".ai-tok")).filter((node) => range.intersectsNode(node));
  if (!hits.length) return null;
  const starts = hits.map((node) => Number(node.dataset.aiStart)).filter(Number.isFinite);
  const ends = hits.map((node) => Number(node.dataset.aiEnd)).filter(Number.isFinite);
  if (!starts.length || !ends.length) return null;
  const start = Math.min(...starts);
  const end = Math.max(...ends);
  const selText = (window.getSelection()?.toString() || "").replace(/\s+/g, " ").trim();
  const hitBlocks = hits.map((node) => node.closest(".block")).filter(Boolean);
  const sameChangedBlock = hitBlocks.length
    && hitBlocks.every((block) => block === hitBlocks[0])
    && hitBlocks[0].classList.contains("has-change");
  return {
    anchor: { start, end },
    hasSelection: true,
    singleToken: hits.length === 1,
    tokenKind: hits.length === 1 ? (hits[0].dataset.aiKind || "") : "",
    textPreview: selText.slice(0, 260),
    changedBlockUid: sameChangedBlock ? (hitBlocks[0].dataset.uid || "changed") : null,
  };
}

function onPaperPointerUp(event) {
  if (event.button !== 0) return;
  if (!state.review || state.tab !== "review" || !["markup", "revised"].includes(state.mode)) return;
  if (event.target.closest("a,button,summary,.source-details")) return;
  const token = event.target.closest(".ai-tok");
  const x = event.clientX;
  const y = event.clientY;
  window.setTimeout(() => {
    if (!state.review || state.tab !== "review" || !["markup", "revised"].includes(state.mode)) return;
    const selection = window.getSelection();
    if (selection && !selection.isCollapsed && selection.rangeCount) {
      const info = aiSelectionFromRange(selection.getRangeAt(0));
      if (info && info.invalidOld) {
        toast("选区包含删除线里的旧文字或旧版内容，请只选择当前正文。", "info", 3800);
        return;
      }
      if (info) {
        openAiContextMenu({ x, y, ...info });
        return;
      }
    }
    if (!token) return;
    const start = Number(token.dataset.aiStart);
    const end = Number(token.dataset.aiEnd);
    if (!Number.isFinite(start) || !Number.isFinite(end)) return;
    const changedBlock = token.closest(".block.has-change");
    openAiContextMenu({
      x,
      y,
      anchor: { start, end },
      hasSelection: false,
      singleToken: true,
      tokenKind: token.dataset.aiKind || "",
      textPreview: (token.textContent || "").replace(/\s+/g, " ").trim().slice(0, 120),
      changedBlockUid: changedBlock ? (changedBlock.dataset.uid || "changed") : null,
    });
  }, 0);
}

function openAiContextMenu(info) {
  const menu = $("#aiContextMenu");
  if (!menu) return;
  closeAiMenu();
  aiMenuState = info;
  menu.replaceChildren();
  const configured = aiConfigured();
  const latest = aiRoundIsLatest();
  const canUse = configured && latest;

  const head = el("div", "ai-menu-head");
  head.append(svgIcon("ai"), el("span", "", "AI 润色"), el("small", "", configured ? (state.aiSettings.model || "已配置") : "未配置"));
  menu.appendChild(head);

  const addItem = (action, glyph, title, desc, enabled, extraClass = "") => {
    const btn = el("button", "ai-menu-item" + (extraClass ? " " + extraClass : ""));
    btn.type = "button";
    btn.dataset.aiAction = action;
    btn.setAttribute("role", "menuitem");
    btn.disabled = !enabled;
    btn.append(el("span", "ai-menu-glyph", glyph), el("span", ""));
    const copy = btn.lastChild;
    copy.append(el("strong", "", title), el("small", "", desc));
    btn.addEventListener("click", (event) => {
      event.stopPropagation();
      handleAiMenuAction(action, info);
    });
    menu.appendChild(btn);
    return btn;
  };

  const wordAvailable = info.tokenKind === "w" && info.singleToken;
  const singleAnchor = !info.hasSelection || info.singleToken;
  const sentenceDesc = singleAnchor ? "润色点击位置的完整句子" : "多词选区请用「自定义所选」";
  addItem("word", "Aa", "换词", wordAvailable ? "5–6 个候选词，选中后再应用" : "请单击正文里的普通单词", canUse && wordAvailable);
  addItem("delete-word", "⌫", "删除该词", wordAvailable ? "直接从最新版删掉这个单词，不需要进入 TeX 编辑" : "请单击当前版本里的普通单词", latest && wordAvailable);
  addItem("sentence", "S", "润色该句", sentenceDesc, canUse && singleAnchor);
  addItem("paragraph", "¶", "润色该段", singleAnchor ? "润色点击位置所在的整段正文" : "多词选区请用「自定义所选」", canUse && singleAnchor);
  menu.appendChild(el("div", "ai-menu-sep"));
  addItem("custom", "✎", "自定义所选", info.hasSelection ? "按你的提示词修改所选的精确范围" : "先拖选要修改的文字", canUse && info.hasSelection);
  if (info.changedBlockUid) {
    addItem("revert", "↶", "回退这处修改…", latest ? "把这一段内容回退到所选历史版本的对应段落" : "只能回退最新版本的修改", latest);
  }
  addItem("jump", "→", "转到 TeX 编辑", "在「修订后tex」中定位并选中对应源码", true, "ai-menu-jump");

  if (!configured) {
    menu.appendChild(el("div", "ai-menu-note", "AI 还没有配置。润色功能已置灰；删除该词和回退仍可使用，完成设置后即可使用 AI。"));
  } else if (!latest) {
    menu.appendChild(el("div", "ai-menu-note", "AI 只能修改项目的最新一轮；当前是历史版本。可以查看或转到 TeX 编辑。"));
  } else if (!info.hasSelection) {
    menu.appendChild(el("div", "ai-menu-note", "拖选正文可打开「自定义所选」；自定义只替换你选中的范围。"));
  }

  const footer = el("div", "ai-menu-settings");
  const settingsBtn = el("button");
  settingsBtn.type = "button";
  settingsBtn.append(svgIcon("settings"), el("span", "", "AI 设置"));
  settingsBtn.addEventListener("click", (event) => {
    event.stopPropagation();
    openAISettings();
  });
  footer.appendChild(settingsBtn);
  menu.appendChild(footer);

  menu.hidden = false;
  menu.style.left = "0px";
  menu.style.top = "0px";
  const rect = menu.getBoundingClientRect();
  let left = info.x + 8;
  let top = info.y + 12;
  if (left + rect.width > window.innerWidth - 8) left = window.innerWidth - rect.width - 8;
  if (top + rect.height > window.innerHeight - 8) top = Math.max(8, info.y - rect.height - 10);
  menu.style.left = Math.max(8, left) + "px";
  menu.style.top = Math.max(8, top) + "px";
}

function handleAiMenuAction(action, info) {
  if (action === "jump") {
    closeAiMenu();
    locateSourceRange(info.anchor.start, info.anchor.end);
    return;
  }
  if (action === "delete-word") {
    closeAiMenu();
    deleteSelectedWord(info);
    return;
  }
  if (action === "revert") {
    closeAiMenu();
    openRevertModal(info);
    return;
  }
  if (!aiConfigured()) { openAISettings(); return; }
  if (!aiRoundIsLatest()) {
    toast("AI 只能修改项目的最新一轮；请先切回最新版。", "error");
    return;
  }
  closeAiMenu();
  if (action === "custom") {
    requestAiSuggestion({ action: "custom", anchor: info.anchor, reuse: true, composeInfo: info });
    return;
  }
  if (action === "word" && (info.tokenKind !== "w" || !info.singleToken)) return;
  requestAiSuggestion({ action, anchor: info.anchor, reuse: true });
}

function openAiCustomCompose(info) {
  aiSuggestSeq += 1;
  aiSession = {
    action: "custom",
    stage: "compose",
    anchor: info.anchor,
    scope: null,
    current: "",
    candidates: [],
    selectedIndex: 0,
    loading: false,
    error: null,
    initialPrompt: "",
    selectionPreview: info.textPreview || "",
    roundId: state.round?.id || null,
    baseDigest: state.review?.to_round?.digest || null,
  };
  const layer = $("#aiDrawerLayer");
  if (layer) layer.hidden = false;
  renderAiDrawer();
  window.setTimeout(() => { const input = $("#aiCustomPrompt"); if (input) input.focus(); }, 30);
}

function formatUsageCount(value) {
  return Number(value || 0).toLocaleString("zh-CN");
}

function formatUsageCost(cost) {
  if (cost === null || cost === undefined) return "";
  const n = Number(cost);
  if (!Number.isFinite(n)) return "";
  if (n === 0) return "¥0.0000";
  if (n < 1) return "¥" + n.toFixed(6);
  if (n < 10) return "¥" + n.toFixed(4);
  return "¥" + n.toFixed(2);
}

function appendAiUsage(parent, session) {
  if (!session) return;
  const usage = session.usage;
  if (!usage || session.loading) return;
  const panel = el("section", "ai-usage-panel");
  panel.setAttribute("aria-label", "Token 用量与官网价估算");
  const head = el("div", "ai-usage-head");
  const hasPrice = Boolean(
    (usage.request && usage.request.cost_cny !== null && usage.request.cost_cny !== undefined)
    || (usage.round && usage.round.cost_cny !== null && usage.round.cost_cny !== undefined)
    || (usage.project && usage.project.cost_cny !== null && usage.project.cost_cny !== undefined)
  );
  head.append(el("span", "", "TOKEN 与费用"), el("small", "", hasPrice ? "官网价估算 · 北京时间谷峰" : "仅 token 用量"));
  panel.appendChild(head);

  const addRow = (label, agg, extra = "") => {
    if (!agg) return;
    const row = el("div", "ai-usage-row");
    const top = el("div", "ai-usage-row-top");
    top.appendChild(el("strong", "", label));
    top.appendChild(el("span", "ai-usage-total", formatUsageCount(agg.total_tokens) + " tokens"));
    if (agg.cost_cny !== null && agg.cost_cny !== undefined) {
      top.appendChild(el("span", "ai-usage-cost", "约 " + formatUsageCost(agg.cost_cny)));
    }
    row.appendChild(top);
    const detail = el("div", "ai-usage-detail");
    let cacheText = "缓存命中：未上报";
    if (agg.cache_reported_calls > 0) {
      cacheText = "缓存命中：" + formatUsageCount(agg.cache_hit_tokens || 0);
      if (agg.cache_reported_calls < agg.calls) cacheText += "（部分调用未上报）";
    }
    if (agg.cache_assumed_miss_calls > 0) cacheText += " · 未上报部分按未命中估算费用";
    detail.textContent = "输入 " + formatUsageCount(agg.prompt_tokens) + " · 输出 " + formatUsageCount(agg.completion_tokens) + " · " + cacheText;
    row.appendChild(detail);
    if (extra) row.appendChild(el("div", "ai-usage-extra", extra));
    panel.appendChild(row);
  };

  const requestAgg = usage.request || {};
  if (requestAgg.calls > 0) {
    addRow(
      "本次生成",
      requestAgg,
      requestAgg.card_calls ? "含 " + requestAgg.card_calls + " 次论文背景卡更新" : "",
    );
  } else if (session.restored) {
    panel.appendChild(el("p", "ai-usage-note", "已恢复上次结果，本次未重新调用模型。"));
  }
  addRow("本次修改 · " + (session.roundLabel || "当前版本"), usage.round || {}, "当前轮累计");
  addRow("本论文全部", usage.project || {}, "所有版本与背景卡累计");
  panel.appendChild(el(
    "p",
    "ai-usage-note",
    (usage.pricing_note || "官网价估算") + "。仅填写了 DeepSeek 官方接口和已知 DeepSeek 模型时估算金额，其他模型/接口只显示 token。费用仅供参考，以 API 账单为准。",
  ));
  parent.appendChild(panel);
}

function renderAiDrawer() {
  const body = $("#aiDrawerBody");
  const title = $("#aiDrawerTitle");
  if (!body || !title || !aiSession) return;
  const s = aiSession;
  title.textContent = aiActionTitle(s.action);
  body.replaceChildren();

  if (s.scope) {
    const meta = el("div", "ai-scope-meta");
    meta.append(
      el("span", "ai-scope-chip", aiActionTitle(s.action)),
      el("span", "ai-scope-chip is-muted", s.action === "word" ? "只替换这个单词" : "仅替换下面的源码范围"),
    );
    if (s.roundLabel) meta.appendChild(el("span", "", s.roundLabel));
    if (s.sessionTurns > 1) {
      meta.appendChild(el("span", "ai-scope-chip is-muted", "同一会话 · 第 " + s.sessionTurns + " 轮"));
    }
    if (s.restored) {
      meta.appendChild(el("span", "ai-scope-chip", "已恢复上次结果"));
    }
    body.appendChild(meta);
    const label = el("div", "ai-section-label");
    label.append(el("span", "", "原文范围 · LaTeX"), el("small", "", "范围外的内容不会被改动"));
    body.appendChild(label);
    const pre = el("pre", "ai-source-preview ai-original-preview", s.scope.text);
    body.appendChild(pre);
  }
  if (s.error) body.appendChild(el("div", "ai-error-box", s.error));

  if (s.loading) {
    const box = el("div", "ai-loading-box");
    const spin = el("span", "spinner");
    let loadingText = s.action === "word" ? "正在请求换词候选…" : "正在请求模型；在你点应用之前，正文保持不变。";
    if (s.restoring) loadingText = s.action === "custom" ? "正在查找上次的自定义修改结果…" : "正在恢复上次结果…";
    box.append(spin, el("span", "", loadingText));
    body.appendChild(box);
  }

  if (s.stage === "compose" && !s.loading) {
    body.appendChild(el("p", "ai-drawer-sub", "自定义修改只会替换你用鼠标选中的连续正文范围。请只描述想在这个范围内做的改动，不要让它越过边界。"));
    if (s.selectionPreview) {
      const label = el("div", "ai-section-label");
      label.append(el("span", "", "你选中的文字"), el("small", "", "预览"));
      body.appendChild(label);
      body.appendChild(el("pre", "ai-source-preview", s.selectionPreview));
    }
    const label = el("div", "ai-section-label");
    label.append(el("span", "", "修改要求"), el("small", "", "只作用于所选范围"));
    body.appendChild(label);
    const ta = el("textarea");
    ta.id = "aiCustomPrompt";
    ta.placeholder = "例如：把这三段合并成一个更紧凑的段落，保留所有引用和数字；或者：把这句缩短一半…";
    ta.value = s.prompt || "";
    body.appendChild(ta);
    const actions = el("div", "ai-drawer-actions");
    const start = el("button", "btn btn-accent", "开始修改");
    start.type = "button";
    start.id = "aiCustomStartBtn";
    start.addEventListener("click", () => {
      const value = $("#aiCustomPrompt")?.value.trim() || "";
      if (!value) { toast("请先输入自定义修改的要求。", "error"); return; }
      s.prompt = value;
      requestAiSuggestion({ action: "custom", anchor: s.anchor, prompt: value });
    });
    const cancel = el("button", "btn btn-quiet", "取消");
    cancel.type = "button";
    cancel.addEventListener("click", closeAiUI);
    actions.append(start, cancel);
    body.appendChild(actions);
    return;
  }

  if (!s.loading && s.stage === "word" && s.candidates.length) {
    const selected = s.candidates[s.selectedIndex] || s.candidates[0];
    if (selected) {
      const diff = el("div", "ai-word-diff");
      diff.append(el("span", "old", s.scope ? s.scope.text : ""), el("span", "arrow", "→"), el("span", "new", selected.word));
      body.appendChild(diff);
    }
    const label = el("div", "ai-section-label");
    label.append(el("span", "", "候选词"), el("small", "", "选一个再应用"));
    body.appendChild(label);
    const list = el("div", "ai-candidates");
    s.candidates.forEach((cand, index) => {
      const btn = el("button", "ai-candidate" + (index === s.selectedIndex ? " is-selected" : ""));
      btn.type = "button";
      btn.dataset.aiCandidate = String(index);
      btn.append(el("span", "ai-candidate-word", cand.word), el("span", "ai-candidate-note", cand.note || "候选词"), el("span", "ai-candidate-key", "✓"));
      btn.addEventListener("click", () => {
        s.selectedIndex = index;
        renderAiDrawer();
      });
      list.appendChild(btn);
    });
    body.appendChild(list);
    if (Number.isFinite(s.newCandidateCount) && !s.restored) {
      const note = s.regenerated
        ? (s.newCandidateCount > 0
          ? `本次新增 ${s.newCandidateCount} 个候选；之前给出的候选也保留在上面的列表里。`
          : "本次没有新的候选；之前给出的候选仍保留在上面的列表里。")
        : `已生成 ${s.newCandidateCount} 个候选。`;
      body.appendChild(el("p", "ai-drawer-sub", note));
    }
  } else if (!s.loading && s.stage === "rewrite" && s.current) {
    const label = el("div", "ai-section-label");
    label.append(el("span", "", "AI 建议 · LaTeX"), el("small", "", "尚未写回正文"));
    body.appendChild(label);
    const wrap = el("div", "ai-pair");
    const col = el("div", "ai-pair-col");
    col.append(el("div", "ai-pair-label is-new", "建议替换为"), el("pre", "", s.current));
    wrap.appendChild(col);
    body.appendChild(wrap);
    if (s.summary) body.appendChild(el("p", "ai-drawer-sub", s.summary));
    if (s.warnings && s.warnings.length) {
      const warn = el("div", "ai-warnings");
      warn.appendChild(el("strong", "", "应用前请核对"));
      const ul = document.createElement("ul");
      s.warnings.forEach((w) => ul.appendChild(el("li", "", w)));
      warn.appendChild(ul);
      body.appendChild(warn);
    }
    const refine = el("div", "ai-refine");
    const rlabel = el("div", "ai-section-label");
    rlabel.append(el("span", "", "继续修改"), el("small", "", "上下文不会丢"));
    refine.appendChild(rlabel);
    const ta = el("textarea");
    ta.id = "aiRefineInput";
    ta.placeholder = "例如：再简洁一点，但保留所有引用；或者：语气更学术一些…";
    refine.appendChild(ta);
    const row = el("div", "ai-refine-row");
    row.appendChild(el("span", "ai-refine-hint", "发送后会返回完整的新建议，仍需你点「应用修改」。"));
    const send = el("button", "btn btn-outline btn-small", "发送继续修改");
    send.type = "button";
    send.id = "aiRefineSendBtn";
    send.addEventListener("click", () => {
      const value = $("#aiRefineInput")?.value.trim() || "";
      if (!value) { toast("请先输入要继续修改的要求。", "error"); return; }
      requestAiSuggestion({
        action: s.action,
        scope: { start: s.scope.start, end: s.scope.end },
        prompt: value,
        current: s.current,
      });
    });
    row.appendChild(send);
    refine.appendChild(row);
    body.appendChild(refine);
  }

  if (!s.loading) {
    const actions = el("div", "ai-drawer-actions");
    if (s.scope) {
      const locate = el("button", "btn btn-quiet", "在 TeX 中定位");
      locate.type = "button";
      locate.id = "aiLocateBtn";
      locate.addEventListener("click", async () => {
        const start = s.scope.start;
        const end = s.scope.end;
        closeAiUI();
        await locateSourceRange(start, end);
      });
      actions.appendChild(locate);
    }
    const canRetry = Boolean(s.anchor) || Boolean(s.scope);
    if (canRetry) {
      const regen = el("button", "btn btn-quiet", "重新生成");
      regen.type = "button";
      regen.id = "aiRegenerateBtn";
      regen.addEventListener("click", () => {
        if (!s.anchor) return;
        requestAiSuggestion({ action: s.action, anchor: s.anchor, prompt: s.initialPrompt || "", regenerate: true });
      });
      actions.appendChild(regen);
    }
    const cancel = el("button", "btn btn-quiet", "取消");
    cancel.type = "button";
    cancel.id = "aiCancelBtn";
    cancel.addEventListener("click", closeAiUI);
    actions.appendChild(cancel);
    actions.appendChild(el("span", "ai-actions-spacer"));
    if (s.action === "word" && s.stage === "word" && s.candidates.length) {
      const apply = el("button", "btn btn-accent", "应用所选");
      apply.type = "button";
      apply.id = "aiApplyBtn";
      apply.addEventListener("click", applyAiSuggestion);
      actions.appendChild(apply);
    } else if (s.action !== "word" && s.current) {
      const apply = el("button", "btn btn-accent", "应用修改");
      apply.type = "button";
      apply.id = "aiApplyBtn";
      apply.addEventListener("click", applyAiSuggestion);
      actions.appendChild(apply);
    }
    body.appendChild(actions);
  }

  if (!s.loading) appendAiUsage(body, s);
  if (!s.scope && s.stage === "compose") return;
  const note = el("p", "ai-model-note");
  note.textContent = "模型：" + (state.aiSettings?.model || "未配置") + " · 同一轮、同一位置、同一功能的「重新生成」和「继续修改」会沿用本会话；换位置、换粒度或换版本后自动分开。只有点「应用」才会改 main.tex。";
  body.appendChild(note);
}

async function requestAiSuggestion({
  action,
  anchor = null,
  prompt = "",
  scope = null,
  current = "",
  reuse = false,
  regenerate = false,
  composeInfo = null,
}) {
  if (!aiConfigured()) { openAISettings(); return; }
  if (!state.project || !state.round || !state.review) return;
  if (!aiRoundIsLatest()) {
    toast("AI 只能修改项目的最新一轮；请先切回最新版。", "error");
    return;
  }
  const pid = state.project.id;
  const rid = state.round.id;
  const baseDigest = state.review.to_round?.digest || state.round.digest;
  const isRefine = Boolean(current && scope);
  const restoring = Boolean(reuse && !isRefine && !regenerate);
  const previous = aiSession;
  const requestId = ++aiSuggestSeq;
  if (isRefine) {
    aiSession = {
      ...previous,
      loading: true,
      error: null,
      scope: scope || previous?.scope,
      current,
      baseDigest,
      roundId: rid,
      usage: null,
      restoring: false,
      restored: false,
    };
  } else {
    aiSession = {
      action,
      stage: "loading",
      anchor: anchor || previous?.anchor || null,
      initialPrompt: action === "custom" ? prompt : "",
      scope: null,
      current: "",
      candidates: [],
      selectedIndex: 0,
      loading: true,
      error: null,
      baseDigest,
      roundId: rid,
      roundLabel: state.round.label,
      usage: null,
      sessionTurns: 1,
      regenerated: false,
      restoring,
      restored: false,
      newCandidateCount: null,
    };
  }
  const layer = $("#aiDrawerLayer");
  if (layer) layer.hidden = false;
  renderAiDrawer();

  const payload = {
    round_id: rid,
    base_digest: baseDigest,
    action,
    prompt,
    reuse: restoring,
  };
  if (isRefine) {
    payload.scope = { start: scope.start, end: scope.end };
    payload.current = current;
  } else {
    payload.anchor = { start: anchor.start, end: anchor.end };
  }
  try {
    const res = await api(`/api/projects/${encodeURIComponent(pid)}/ai/suggest`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (requestId !== aiSuggestSeq || !aiSession) return;
    if (res && res.restore_miss) {
      if (action === "custom" && composeInfo) {
        openAiCustomCompose(composeInfo);
        return;
      }
      throw new Error("没有可恢复的上次结果，请重新生成。");
    }
    if (state.round?.id !== rid || (state.review?.to_round?.digest || state.round.digest) !== baseDigest) {
      const err = new Error("这一版的内容已经变化，请重新选择要修改的位置。");
      err.code = "source_changed";
      throw err;
    }
    aiSession = {
      ...aiSession,
      loading: false,
      error: null,
      stage: action === "word" ? "word" : "rewrite",
      scope: res.scope,
      candidates: res.result?.candidates || [],
      selectedIndex: 0,
      current: action === "word" ? "" : (res.result?.replacement || ""),
      summary: res.result?.summary || "",
      warnings: res.warnings || [],
      baseDigest: res.base_digest || baseDigest,
      roundId: rid,
      roundLabel: state.round.label,
      usage: res.usage || null,
      sessionTurns: res.session_turns || 1,
      sessionKey: res.session_key || null,
      regenerated: Boolean(res.regenerated),
      restoring: false,
      restored: Boolean(res.restored),
      initialPrompt: res.initial_prompt || aiSession.initialPrompt || "",
      newCandidateCount: Number.isFinite(res.new_candidate_count) ? res.new_candidate_count : null,
    };
    renderAiDrawer();
  } catch (err) {
    if (requestId !== aiSuggestSeq || !aiSession) return;
    aiSession = {
      ...aiSession,
      loading: false,
      error: err.message || "AI 请求失败。",
      stage: action === "word" ? "word" : "rewrite",
      restoring: false,
    };
    renderAiDrawer();
  }
}

async function applyAiSuggestion() {
  const s = aiSession;
  if (!s || s.loading || !s.scope) return;
  const replacement = s.action === "word"
    ? (s.candidates[s.selectedIndex]?.word || "")
    : s.current;
  if (!replacement) { toast("还没有可应用的候选或建议。", "error"); return; }
  if (!aiRoundIsLatest()) { toast("AI 只能修改项目的最新一轮；请先切回最新版。", "error"); return; }
  if (s.action === "word" && s.selectedIndex >= s.candidates.length) return;
  const viewAnchor = captureAiApplyAnchor();
  s.loading = true;
  s.error = null;
  renderAiDrawer();
  const pid = state.project.id;
  const rid = s.roundId || state.round.id;
  const baseDigest = s.baseDigest || state.review.to_round?.digest || state.round.digest;
  try {
    const res = await api(`/api/projects/${encodeURIComponent(pid)}/ai/apply`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        round_id: rid,
        base_digest: baseDigest,
        start: s.scope.start,
        end: s.scope.end,
        expected_text: s.scope.text,
        replacement,
      }),
    });
    if (aiSession !== s) return;
    const created = Boolean(res.created_copy);
    closeAiUI();
    await refreshState();
    const updated = findProject(res.project.id) || res.project;
    // Keep the comparison scope and focus-only preference the reader was
    // already using.  Switching to cumulative here changes the whole block
    // layout and is one of the reasons an apply used to jump away.
    const targetRound = updated.rounds.find((r) => r.id === res.round.id) || updated.rounds[updated.rounds.length - 1];
    await enterSelection(updated, targetRound);
    restoreAiApplyView(viewAnchor, res.applied);
    if (created) {
      toast(`AI 修改已应用，并已自动创建可编辑的「${res.round.label}」。`, "success", 5200);
    } else {
      toast("AI 修改已应用到这一轮的 main.tex。", "success", 3600);
    }
    announceCardUpdate(res.card_update);
  } catch (err) {
    if (!aiSession) return;
    aiSession.loading = false;
    aiSession.error = err.message || "应用 AI 修改失败。";
    renderAiDrawer();
  }
}

async function finishLocalEdit(res, viewAnchor) {
  await refreshState();
  const updated = findProject(res.project.id) || res.project;
  const targetRound = updated.rounds.find((r) => r.id === res.round.id) || updated.rounds[updated.rounds.length - 1];
  await enterSelection(updated, targetRound);
  restoreAiApplyView(viewAnchor, res.applied);
  announceCardUpdate(res.card_update);
}

async function deleteSelectedWord(info) {
  if (!state.project || !state.round || !state.review) return;
  if (!aiRoundIsLatest()) {
    toast("只能删除最新一轮里的当前文字；历史版本是只读的。", "error");
    return;
  }
  if (info.tokenKind !== "w" || !info.singleToken) {
    toast("「删除该词」只适用于点击当前正文里的一个普通单词。", "error");
    return;
  }
  const word = (info.textPreview || "").trim();
  if (!word) return;
  if (!window.confirm(`删除单词「${word}」？\n\n这会直接修改当前最新版本的 main.tex；只会删除这个词以及紧邻的一个空格。`)) return;
  const viewAnchor = captureAiApplyAnchor();
  const pid = state.project.id;
  const rid = state.round.id;
  const baseDigest = state.review.to_round?.digest || state.round.digest;
  try {
    const res = await api(`/api/projects/${encodeURIComponent(pid)}/edits/delete-word`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        round_id: rid,
        base_digest: baseDigest,
        start: info.anchor.start,
        end: info.anchor.end,
        expected_text: word,
      }),
    });
    closeAiMenu();
    closeAiUI();
    await finishLocalEdit(res, viewAnchor);
    toast(res.created_copy ? `已删除「${word}」，并自动创建了新的可编辑工作副本。` : `已从当前版本删除「${word}」。`, "success", 4200);
  } catch (err) {
    toast("删除该词失败：" + (err.message || "未知错误"), "error", 5000);
  }
}

function setRevertError(message) {
  const box = $("#revertError");
  if (!box) return;
  box.hidden = !message;
  box.textContent = message || "";
}

function renderRevertOptions() {
  const list = $("#revertOptions");
  const apply = $("#revertApplyBtn");
  if (!list || !apply || !revertState) return;
  list.replaceChildren();
  let available = revertState.options.filter((o) => o.available && o.changed);
  if (!available.some((o) => o.round_id === revertState.selected)) {
    revertState.selected = available.length ? available[0].round_id : null;
  }
  if (!revertState.options.length) {
    list.appendChild(el("p", "revert-empty", "没有可回退的历史版本。"));
  }
  revertState.options.forEach((opt) => {
    const usable = Boolean(opt.available && opt.changed);
    const btn = el("button", "revert-option" + (opt.round_id === revertState.selected ? " is-selected" : "") + (usable ? "" : " is-unavailable"));
    btn.type = "button";
    btn.dataset.revertRound = opt.round_id;
    btn.disabled = !usable;
    const head = el("div", "revert-option-head");
    head.append(el("strong", "", opt.label || "未命名版本"), el("span", "", opt.seq === 0 ? "原稿" : "第 " + opt.seq + " 轮"));
    btn.appendChild(head);
    if (opt.note) btn.appendChild(el("div", "revert-option-note", opt.note));
    if (opt.available) {
      btn.appendChild(el("pre", "revert-option-preview", opt.preview || ""));
    } else {
      btn.appendChild(el("div", "revert-option-unavailable", opt.reason || "该版本中找不到对应段落"));
    }
    if (usable) {
      btn.addEventListener("click", () => {
        revertState.selected = opt.round_id;
        setRevertError("");
        renderRevertOptions();
      });
    }
    list.appendChild(btn);
  });
  const canApply = Boolean(revertState.selected);
  apply.disabled = !canApply;
  apply.title = canApply ? "" : "请选择一个有不同内容的历史版本";
}

async function openRevertModal(info) {
  if (!state.project || !state.round || !state.review) return;
  if (!aiRoundIsLatest()) {
    toast("只能在最新一轮上回退修改；历史版本是只读的。", "error");
    return;
  }
  if (!info.changedBlockUid) {
    toast("只有修改过的段落才提供回退。", "info", 3200);
    return;
  }
  revertState = {
    pid: state.project.id,
    rid: state.round.id,
    baseDigest: state.review.to_round?.digest || state.round.digest,
    start: info.anchor.start,
    viewAnchor: captureAiApplyAnchor(),
    options: [],
    selected: null,
  };
  $("#revertCurrentPreview").textContent = "";
  $("#revertOptions").replaceChildren(el("p", "revert-empty", "正在查找各历史版本中的对应段落…"));
  const apply = $("#revertApplyBtn");
  apply.disabled = true;
  setRevertError("");
  openModal("revertModal");
  try {
    const res = await api(`/api/projects/${encodeURIComponent(revertState.pid)}/edits/revert/options`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ round_id: revertState.rid, start: revertState.start }),
    });
    if (!revertState || $("#revertModal").hidden) return;
    revertState.options = res.options || [];
    $("#revertCurrentPreview").textContent = res.current_preview || "";
    renderRevertOptions();
  } catch (err) {
    if (!revertState || $("#revertModal").hidden) return;
    $("#revertOptions").replaceChildren();
    setRevertError(err.message || "无法读取可回退的历史版本。");
  }
}

async function applyRevertSelection() {
  if (!revertState || !revertState.selected) return;
  const st = revertState;
  const opt = st.options.find((o) => o.round_id === st.selected);
  if (!opt || !opt.available || !opt.changed) return;
  const apply = $("#revertApplyBtn");
  const labelNode = apply.querySelector(".btn-label");
  const spinner = apply.querySelector(".btn-spinner");
  apply.disabled = true;
  if (labelNode) labelNode.textContent = "正在回退…";
  if (spinner) spinner.hidden = false;
  setRevertError("");
  try {
    const res = await api(`/api/projects/${encodeURIComponent(st.pid)}/edits/revert`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        round_id: st.rid,
        base_digest: st.baseDigest,
        start: st.start,
        source_round_id: st.selected,
      }),
    });
    closeModal("revertModal");
    revertState = null;
    closeAiUI();
    await finishLocalEdit(res, st.viewAnchor);
    toast(`已把当前段落回退到「${opt.label}」中的对应段落。`, "success", 4200);
  } catch (err) {
    setRevertError(err.message || "回退失败。");
    apply.disabled = false;
  } finally {
    if (labelNode) labelNode.textContent = "回退到所选版本";
    if (spinner) spinner.hidden = true;
  }
}

function openRoundMetaModal() {
  if (!state.project || !state.round) return;
  roundMetaViewAnchor = captureReviewViewAnchor();
  $("#roundMetaLabel").value = state.round.label || "";
  $("#roundMetaNote").value = state.round.note || "";
  const err = $("#roundMetaError");
  err.hidden = true;
  err.textContent = "";
  openModal("roundMetaModal");
  window.setTimeout(() => $("#roundMetaLabel")?.focus({ preventScroll: true }), 40);
}

async function submitRoundMetaForm(event) {
  event.preventDefault();
  if (!state.project || !state.round) return;
  const label = $("#roundMetaLabel").value.trim();
  const note = $("#roundMetaNote").value.trim();
  const err = $("#roundMetaError");
  if (!label) {
    err.textContent = "本轮标题不能为空。";
    err.hidden = false;
    $("#roundMetaLabel").focus();
    return;
  }
  err.hidden = true;
  err.textContent = "";
  const button = $("#roundMetaSubmit");
  const labelNode = button.querySelector(".btn-label");
  const spinner = button.querySelector(".btn-spinner");
  button.disabled = true;
  if (labelNode) labelNode.textContent = "正在保存…";
  if (spinner) spinner.hidden = false;
  const pid = state.project.id;
  const rid = state.round.id;
  try {
    await api(`/api/projects/${encodeURIComponent(pid)}/rounds/${encodeURIComponent(rid)}/meta`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ label, note }),
    });
    await refreshState();
    const updated = findProject(pid);
    if (!updated) throw new Error("更新后找不到当前项目，请刷新页面。");
    const updatedRound = updated.rounds.find((r) => r.id === rid);
    if (!updatedRound) throw new Error("更新后找不到当前版本，请刷新页面。");
    state.project = updated;
    state.round = updatedRound;
    if (state.review) {
      if (state.review.to_round && state.review.to_round.id === rid) {
        state.review.to_round = { ...state.review.to_round, label: updatedRound.label, note: updatedRound.note };
      }
      if (state.review.from_round && state.review.from_round.id === rid) {
        state.review.from_round = { ...state.review.from_round, label: updatedRound.label, note: updatedRound.note };
      }
    }
    closeModal("roundMetaModal");
    saveLast();
    renderShell();
    renderReviewAll();
    restoreReviewViewAnchor(roundMetaViewAnchor);
    toast("本轮标题与备注已更新。", "success", 3000);
  } catch (failure) {
    err.textContent = failure.message || "保存本轮信息失败。";
    err.hidden = false;
  } finally {
    button.disabled = false;
    if (labelNode) labelNode.textContent = "保存本轮信息";
    if (spinner) spinner.hidden = true;
  }
}

/* --------------------------------------------------------------------------
   Paper rendering
   -------------------------------------------------------------------------- */

function findChange(seq) {
  if (!state.review) return null;
  return state.review.changes.find((c) => c.seq === Number(seq)) || null;
}

function blockByUid(uid) {
  if (!state.review) return null;
  return state.review.blocks.find((b) => b.uid === uid) || null;
}

function contentSide(block) {
  if (block.status === "removed" || block.status === "move_origin") return "old";
  if (state.mode === "original" && block.status === "modified") return "old";
  return "new";
}

function primaryView(block) {
  const side = contentSide(block);
  return (side === "old" ? block.old : block.new) || block.new || block.old || {};
}

function fillBody(target, block, { caption = false } = {}) {
  const segKey = caption ? "caption_segments" : "segments";
  if (
    state.mode === "markup" &&
    (block.status === "modified" || block.status === "moved_modified") &&
    block[segKey] &&
    block[segKey].length
  ) {
    renderSegments(target, block[segKey], "new");
    return;
  }
  const side = contentSide(block);
  const view = side === "old" ? block.old : block.new;
  if (!view) return;
  renderTokens(target, caption ? view.caption_tokens : view.tokens, side);
}

function makeBadgeRow(block) {
  const seq = block.change_seq;
  const row = el("div", "change-badge-row");
  row.dataset.noSelect = "1";
  const chip = el("span", "change-chip");
  chip.append(el("span", "change-chip-num", pad2(seq)), el("span", "change-chip-type", block.is_origin ? "移动" : TYPE_LABEL[block.status] || "修订"));
  row.appendChild(chip);
  const view = primaryView(block);
  if (view && view.section) row.appendChild(el("span", "change-context", view.section));
  if ((block.status === "moved" || block.status === "moved_modified") && block.old) {
    const route = block.old.section === view.section
      ? `由原稿第 ${block.old.line} 行移入`
      : `由 ${block.old.section} · 第 ${block.old.line} 行移入`;
    row.appendChild(el("span", "move-note", "↪ " + route));
  } else if (block.is_origin) {
    row.appendChild(el("span", "move-note", "本块在新版本中换了位置"));
  }
  return row;
}

function makeSourceDetails(block, label = "查看源码改动") {
  if (!block.source_diff) return null;
  const details = el("details", "source-details");
  details.appendChild(el("summary", "", label));
  details.appendChild(buildSourceBlock(block.source_diff));
  return details;
}

function makeFigurePlaceholder(block, view) {
  const ph = el("div", "figure-placeholder");
  ph.appendChild(svgIcon("image"));
  const name = view.image ? " " + view.image : "";
  ph.appendChild(el("span", "", "图片未随稿载入" + name + "，请把它一起放入论文文件夹。"));
  return ph;
}

function figurePlainCaption(block) {
  const side = contentSide(block);
  const view = side === "old" ? block.old : block.new;
  if (!view) return "";
  const prefix = view.env_number ? `Fig. ${view.env_number}. ` : "";
  return prefix + plainTokens(view.caption_tokens || [], side, 420);
}

function buildFigure(block, view, side) {
  const fig = el("figure", "figure-shell");
  if (view.image_url) {
    const open = el("button", "figure-image-link");
    open.type = "button";
    open.dataset.lightboxSrc = view.image_url;
    open.dataset.lightboxCaption = figurePlainCaption(block);
    open.title = "点击查看大图";
    const img = document.createElement("img");
    img.className = "figure-image";
    img.loading = "lazy";
    img.alt = (view.env_number ? "Figure " + view.env_number : "论文插图");
    if (view.image_width && view.image_height) {
      img.width = view.image_width;
      img.height = view.image_height;
    }
    img.src = view.image_url;
    img.addEventListener("error", () => { open.replaceWith(makeFigurePlaceholder(block, view)); }, { once: true });
    open.appendChild(img);
    fig.appendChild(open);
  } else {
    fig.appendChild(makeFigurePlaceholder(block, view));
  }
  if (view.caption_tokens && view.caption_tokens.length) {
    const cap = el("figcaption", "figure-caption");
    cap.appendChild(el("span", "caption-number", "Fig. " + (view.env_number || "?") + "."));
    const text = el("span", "caption-text block-body");
    fillBody(text, block, { caption: true });
    cap.appendChild(text);
    fig.appendChild(cap);
  }
  return fig;
}

function buildTable(block, view) {
  const card = el("div", "table-card");
  if (view.caption_tokens && view.caption_tokens.length) {
    const cap = el("div", "table-caption");
    cap.appendChild(el("span", "caption-number", "Table " + (view.env_number || "?") + "."));
    const text = el("span", "table-caption-text block-body");
    fillBody(text, block, { caption: true });
    cap.appendChild(text);
    card.appendChild(cap);
  }
  const stub = el("div", "table-stub");
  const grid = el("span", "table-stub-icon");
  for (let i = 0; i < 9; i += 1) grid.appendChild(el("i"));
  const copy = el("span", "table-stub-copy");
  copy.appendChild(el("strong", "", "表格正文已完整保留在 LaTeX 源码中"));
  const lines = Math.max(1, (view.end_line || view.line) - view.line + 1);
  copy.appendChild(el("small", "", `含合并单元格与数学公式的复杂表格，建议在「PDF 校样」中核对真实排版。`));
  const tag = el("span", "table-stub-tag", lines + " 行源码");
  stub.append(grid, copy, tag);
  card.appendChild(stub);
  return card;
}

function formulaText(formula) {
  return String(formula == null ? "" : formula).trim();
}

function buildEquation(block, view, side) {
  const wrap = el("div", "equation-block");
  const compare = state.mode === "markup" &&
    (block.status === "modified" || block.status === "moved_modified") &&
    block.old && block.new &&
    formulaText(block.old.formula) !== formulaText(block.new.formula);
  if (compare) {
    const grid = el("div", "equation-compare");
    for (const which of ["old", "new"]) {
      const v = block[which];
      const pane = el("div", "equation-pane " + (which === "old" ? "is-old" : "is-new"));
      pane.appendChild(el("span", "equation-pane-label", which === "old" ? "原式" : "新式"));
      const eq = el("div", "equation-display");
      renderDisplayMath(eq, v.formula || "", which, v.env);
      pane.appendChild(eq);
      grid.appendChild(pane);
    }
    wrap.appendChild(grid);
  } else {
    const line = el("div", "equation-line");
    const eq = el("div", "equation-display");
    if (view.formula !== null && view.formula !== undefined) {
      renderDisplayMath(eq, view.formula, side, view.env);
    } else {
      eq.appendChild(el("span", "tex-raw", view.raw || ""));
    }
    line.appendChild(eq);
    if (view.env_number) line.appendChild(el("span", "equation-number", "(" + view.env_number + ")"));
    wrap.appendChild(line);
    if (
      state.mode === "markup" &&
      (block.status === "modified" || block.status === "moved_modified") &&
      block.old && block.new &&
      formulaText(block.old.formula) === formulaText(block.new.formula)
    ) {
      wrap.appendChild(el("p", "equation-unchanged-note", "公式主体未变，仅更新了标签或周边源码。"));
    }
  }
  return wrap;
}

function buildList(block, view, side) {
  const ul = el("ul", "paper-list block-body");
  for (const item of view.items || []) {
    const li = document.createElement("li");
    renderTokens(li, item.tokens || [], side);
    ul.appendChild(li);
  }
  return ul;
}

function buildSpecial(block, view, side) {
  const wrap = el("div", "special-block");
  const iconBox = el("span", "special-block-icon");
  const iconName = block.kind === "algorithm" ? "layers" : block.kind === "preamble" ? "file" : "file";
  iconBox.appendChild(svgIcon(iconName));
  const copy = el("div", "special-block-copy");
  let kicker;
  let titleText;
  let note;
  if (block.kind === "preamble") {
    kicker = "PREAMBLE · 导言区";
    titleText = "宏包、命令与全局设置";
    note = "导言区的更新以源码差异呈现；它可能影响整篇论文的排版或数学记号。";
  } else if (block.kind === "algorithm") {
    kicker = "ALGORITHM · 算法块";
    titleText = "算法正文以原始 LaTeX 排版块保留";
    note = `环境：${view.env || "algorithm"}。在「PDF 校样」中可查看真实算法排版。`;
  } else if (block.kind === "list") {
    kicker = "LIST · 列表";
    titleText = "列表结构或条目发生了源码级变化";
    note = "请展开下方源码差异查看条目调整；未改动的列表条目已在正文中正常呈现。";
  } else {
    kicker = "ENVIRONMENT · 排版环境";
    titleText = "此内容作为 LaTeX 环境保留";
    note = `环境：${view.env || "environment"}。切换至「PDF 校样」可核对真实版式。`;
  }
  copy.appendChild(el("span", "special-block-kicker", kicker));
  if ((block.kind === "algorithm") && view.caption_tokens && view.caption_tokens.length) {
    const title = el("p", "special-block-title");
    renderTokens(title, view.caption_tokens, side);
    copy.appendChild(title);
  } else {
    copy.appendChild(el("p", "special-block-title", titleText));
  }
  copy.appendChild(el("p", "special-block-note", note));
  wrap.append(iconBox, copy);
  return wrap;
}

function buildBibliography() {
  const box = el("div", "reference-divider");
  const head = el("div", "reference-heading");
  head.append(el("strong", "", "REFERENCES"), el("small", "", "参考文献"));
  box.append(head, el("p", "reference-note", "参考文献条目由 .bib 文件提供。这里保留正文与引用命令的差异，完整条目排版请查看「PDF 校样」。"));
  return box;
}

function createPaperBlock(block) {
  const wrapper = el("div", "block kind-" + block.kind + " status-" + block.status);
  const changed = block.status !== "unchanged";
  if (changed) wrapper.classList.add("has-change");
  if (block.is_origin) wrapper.classList.add("move-origin-block");
  if (state.activeChange && block.change_seq === state.activeChange) wrapper.classList.add("is-active");
  wrapper.dataset.uid = block.uid;
  if (block.change_seq) wrapper.dataset.changeSeq = String(block.change_seq);
  const metadata = primaryView(block);
  wrapper.dataset.level = String(metadata.level || block.new?.level || block.old?.level || "");

  if (block.kind === "date" || block.kind === "layout") return null;

  if (block.is_origin && state.mode === "markup") {
    const ch = findChange(block.change_seq) || {};
    const old = block.old || {};
    const target = ch.to_section || "新位置";
    const targetLine = ch.to_line ? ` · 修订稿第 ${ch.to_line} 行` : "";
    const card = el("button", "move-origin-card");
    card.type = "button";
    card.title = "跳到这块内容的新位置";
    const arrow = el("span", "move-origin-arrow");
    arrow.appendChild(svgIcon("move"));
    const copy = el("span", "move-origin-text");
    copy.append(
      el("strong", "", `修订 ${pad2(block.change_seq)} · 这一块已移至新位置`),
      el("small", "", `原位置：${old.section || "前文"} · 原稿第 ${old.line || "?"} 行`),
    );
    const go = el("span", "move-origin-go", "前往查看 →");
    card.append(arrow, copy, go);
    wrapper.appendChild(card);
    return wrapper;
  }

  if (changed) wrapper.appendChild(makeBadgeRow(block));

  const side = contentSide(block);
  const view = (side === "old" ? block.old : block.new) || block.old || block.new || {};

  switch (block.kind) {
    case "title": {
      const h1 = el("h1", "paper-title block-body");
      fillBody(h1, block);
      wrapper.appendChild(h1);
      break;
    }
    case "author": {
      const p = el("p", "paper-author block-body");
      fillBody(p, block);
      wrapper.appendChild(p);
      break;
    }
    case "abstract": {
      const box = el("div", "abstract-box");
      box.appendChild(el("span", "abstract-label", "Abstract"));
      const text = el("div", "abstract-text block-body");
      fillBody(text, block);
      box.appendChild(text);
      wrapper.appendChild(box);
      break;
    }
    case "keywords": {
      const box = el("div", "keywords-box");
      box.appendChild(el("span", "keywords-label", "Index Terms"));
      const text = el("div", "block-body");
      text.appendChild(document.createTextNode("— "));
      fillBody(text, block);
      box.appendChild(text);
      wrapper.appendChild(box);
      break;
    }
    case "heading": {
      const level = view.level || 1;
      const tag = level === 1 ? "h2" : level === 2 ? "h3" : level === 3 ? "h4" : "h5";
      const h = el(tag, "paper-heading block-body");
      if (view.number) h.appendChild(el("span", "heading-number", view.number));
      const title = el("span", "heading-title");
      fillBody(title, block);
      h.appendChild(title);
      wrapper.appendChild(h);
      break;
    }
    case "paragraph": {
      const p = el("p", "block-body");
      fillBody(p, block);
      wrapper.appendChild(p);
      break;
    }
    case "figure":
      wrapper.appendChild(buildFigure(block, view, side));
      break;
    case "table":
      wrapper.appendChild(buildTable(block, view));
      break;
    case "equation":
      wrapper.appendChild(buildEquation(block, view, side));
      break;
    case "list":
      if ((block.status === "modified" || block.status === "moved_modified") || block.diff_kind === "source") {
        wrapper.appendChild(buildSpecial(block, view, side));
      } else {
        wrapper.appendChild(buildList(block, view, side));
      }
      break;
    case "preamble":
      wrapper.appendChild(buildSpecial(block, view, side));
      break;
    case "bibliography":
      wrapper.appendChild(buildBibliography());
      break;
    case "algorithm":
    case "environment":
    default:
      wrapper.appendChild(buildSpecial(block, view, side));
      break;
  }

  if (block.source_diff) {
    const label = block.kind === "preamble" ? "展开导言区源码差异" : "查看源码改动";
    const details = makeSourceDetails(block, label);
    if (details) wrapper.appendChild(details);
  }
  return wrapper;
}

function isVisibleWithoutFocus(block) {
  if (block.kind === "layout" || block.kind === "date") return false;
  switch (block.status) {
    case "unchanged": return block.kind !== "preamble";
    case "added": return state.mode !== "original";
    case "removed": return state.mode !== "revised";
    case "move_origin": return state.mode === "markup" || state.mode === "original";
    case "moved":
    case "moved_modified": return state.mode !== "original";
    default: return true;
  }
}

function renderPaper() {
  const review = state.review;
  const paper = $("#paper");
  if (state.mode === "source") {
    if (!review) return;
    renderSourceEditor();
    renderPaperNotice();
    return;
  }
  paper.hidden = false;
  document.getElementById("sourceEditor").hidden = true;
  paper.dataset.mode = state.mode;
  paper.replaceChildren();
  if (!review) return;
  const blocks = review.blocks || [];
  const focusActive = state.focusOnly && review.changes && review.changes.length > 0;
  let visible = new Set();
  blocks.forEach((b, i) => { if (isVisibleWithoutFocus(b)) visible.add(i); });

  if (focusActive) {
    const focused = new Set();
    visible.forEach((i) => { if (blocks[i].status !== "unchanged") focused.add(i); });
    for (const i of Array.from(focused)) {
      let added = false;
      for (let j = i - 1; j >= 0; j -= 1) {
        if (blocks[j].kind === "heading" && blocks[j].status === "unchanged" && isVisibleWithoutFocus(blocks[j])) {
          focused.add(j);
          added = true;
          break;
        }
      }
      if (!added) {
        const titleIndex = blocks.findIndex((b) => b.kind === "title" && b.status === "unchanged");
        if (titleIndex >= 0 && isVisibleWithoutFocus(blocks[titleIndex])) focused.add(titleIndex);
      }
    }
    visible = focused;
  }

  if (!visible.size) {
    const memo = review.is_same
      ? "这是原稿的审阅基准。添加一份修改稿即可开始逐处对照。"
      : "当前视图下没有可显示的段落。";
    paper.appendChild(el("div", "paper-empty", memo));
    renderPaperNotice();
    return;
  }

  const frag = document.createDocumentFragment();
  const folio = el("div", "paper-folio");
  folio.append(
    el("span", "", "TexProof 审阅稿 · " + state.round.label),
    el("span", "folio-mark", review.changes.length ? `${pad2(review.changes.length)} 处修订 · ${reviewRangeText()}` : "原稿基准"),
  );
  frag.appendChild(folio);

  Array.from(visible).sort((a, b) => a - b).forEach((i) => {
    const node = createPaperBlock(blocks[i]);
    if (node) frag.appendChild(node);
  });
  paper.appendChild(frag);
  renderPaperNotice();
  if (state.activeChange) markActiveBlocks(state.activeChange);
}

/* --------------------------------------------------------------------------
   Plain-text helpers for cards / captions (never used for HTML injection)
   -------------------------------------------------------------------------- */

function expandMacros(text, side) {
  const macros = (state.review && state.review.macros && state.review.macros[side]) || {};
  let out = String(text);
  for (let round = 0; round < 2; round += 1) {
    const next = out.replace(/\\([A-Za-z@]+)\s*\{\}/g, (m, name) => (Object.prototype.hasOwnProperty.call(macros, name) ? " " + macros[name] + " " : m));
    if (next === out) break;
    out = next;
  }
  return out;
}

function mathToPlain(tex, side) {
  let s = expandMacros(tex, side);
  s = s
    .replace(/\\left\b|\\right\b|\\bigg?\b|\\Bigg?\b|\\displaystyle|\\textstyle/g, " ")
    .replace(/\\[,;:!]/g, " ")
    .replace(/\\q?quad\b/g, " ")
    .replace(/\\(?:mathrm|mathbf|mathit|mathsf|mathtt|mathcal|mathbb|boldsymbol|operatorname|text|mbox)\s*\{([^{}]*)\}/g, "$1")
    .replace(/\\frac\s*\{([^{}]*)\}\s*\{([^{}]*)\}/g, "$1/$2")
    .replace(/\\(?:begin|end)\s*\{[^{}]*\}/g, " ")
    .replace(/\\[A-Za-z@]+\*?/g, " ")
    .replace(/\\([%&_#{}])/g, "$1")
    .replace(/[{}$]/g, "")
    .replace(/[_^]/g, "")
    .replace(/\s+/g, " ")
    .trim();
  return s;
}

function commandToPlain(raw, side) {
  const macros = (state.review && state.review.macros && state.review.macros[side]) || {};
  let s = String(raw);
  s = s.replace(/\\([A-Za-z@]+)\*?\s*\{\}/g, (m, name) => (Object.prototype.hasOwnProperty.call(macros, name) ? " " + macros[name] + " " : " "));
  s = s.replace(/\\([A-Za-z@]+)\*?/g, " ");
  s = s.replace(/\\([%&_#{}])/g, "$1");
  s = s.replace(/[{}]/g, "");
  return s.replace(/\s+/g, " ").trim();
}

function citeToPlain(keys, side) {
  const map = (state.review && state.review.citations && state.review.citations[side]) || {};
  const nums = String(keys).split(",").map((k) => k.trim()).filter(Boolean).map((k) => map[k] ?? k);
  return "[" + nums.join(", ") + "]";
}

function refToPlain(tok, side) {
  const map = (state.review && state.review.labels && state.review.labels[side]) || {};
  const info = map[tok.v];
  if (!info) return "[引用]";
  if (tok.c === "eqref") return "(" + info.number + ")";
  if (tok.c === "autoref" || tok.c === "cref" || tok.c === "Cref") {
    const pref = { fig: "Figure ", tab: "Table ", sec: "Section ", subsec: "Section ", subsubsec: "Section ", eq: "Equation " };
    return (pref[info.kind] || "") + (info.number || "");
  }
  return info.number || "[引用]";
}

function tokenToPlain(tok, side) {
  switch (tok.k) {
    case "s": return " ";
    case "w":
    case "p": return tok.v;
    case "m": return " " + mathToPlain(tok.v, side) + " ";
    case "cite": return " " + citeToPlain(tok.v, side) + " ";
    case "ref": return " " + refToPlain(tok, side) + " ";
    case "cmd": return " " + commandToPlain(tok.v, side) + " ";
    default: return tok.v || "";
  }
}

function plainTokens(tokens, side = "new", maxLen = 110) {
  const s = (tokens || []).map((t) => tokenToPlain(t, side)).join("").replace(/\s+/g, " ").trim();
  return truncateText(s, maxLen);
}

function truncateText(text, maxLen) {
  if (text.length <= maxLen) return text;
  return text.slice(0, Math.max(1, maxLen - 1)).replace(/\s+\S*$/, "") + "…";
}

function changedTokensFromSegments(segments, sideOfSegment) {
  const out = [];
  for (const seg of segments || []) {
    if (seg.op === "delete" || seg.op === "insert") out.push(...(seg.tokens || []));
  }
  return out;
}

function excerptFromSegments(segments, wanted, side, maxLen) {
  const bucket = [];
  for (const seg of segments || []) {
    if ((wanted === "delete" && seg.op === "delete") || (wanted === "insert" && seg.op === "insert")) bucket.push(...seg.tokens);
    if ((wanted === "insert" && seg.op === "equal") || (wanted === "delete" && seg.op === "equal")) {
      // Keep equal runs only as separators so multi-part changes remain readable.
      if (bucket.length) bucket.push({ k: "s", v: " " });
    }
  }
  return plainTokens(bucket, side, maxLen);
}

/* --------------------------------------------------------------------------
   Change list and outline
   -------------------------------------------------------------------------- */

function panelEmpty(iconName, title, text, action) {
  const box = el("div", "panel-empty");
  const art = el("div", "panel-empty-art");
  art.appendChild(svgIcon(iconName));
  box.append(art, el("strong", "", title), el("p", "", text));
  if (action) {
    const b = el("button", "btn btn-outline", action.label);
    b.type = "button";
    b.addEventListener("click", action.fn);
    box.appendChild(b);
  }
  return box;
}

function tokensPlainText(tokens, side) {
  return (tokens || []).map((t) => tokenToPlain(t, side)).join("");
}

function appendSegmentPreview(parent, segments, { maxChars = 160 } = {}) {
  const first = segments.findIndex((s) => s.op !== "equal");
  if (first < 0) return false;
  const preview = el("div", "change-preview");
  let used = 0;
  if (first > 0) {
    const tail = tokensPlainText(segments[first - 1].tokens.slice(-7), "new").replace(/\s+/g, " ").trim();
    const context = truncateText(tail, 46);
    if (context) {
      preview.appendChild(el("span", "prev-eq", "… " + context + " "));
      used += context.length + 2;
    }
  }
  let clipped = false;
  for (let i = first; i < segments.length; i += 1) {
    const seg = segments[i];
    const side = seg.op === "delete" ? "old" : "new";
    const cls = seg.op === "delete" ? "prev-before" : seg.op === "insert" ? "prev-after" : "prev-eq";
    let text = tokensPlainText(seg.tokens, side).replace(/\s+/g, " ");
    if (!text.trim()) continue;
    const remaining = maxChars - used;
    if (remaining <= 0) { clipped = true; break; }
    if (text.length > remaining) {
      const slice = text.slice(0, remaining);
      text = slice.replace(/\s+\S*$/, "") || slice;
      clipped = true;
    }
    const span = el("span", cls, text);
    preview.appendChild(span);
    used += text.length;
    if (clipped) break;
  }
  if (clipped) preview.appendChild(el("span", "prev-eq", " …"));
  parent.appendChild(preview);
  return true;
}

function appendPreviewTo(parent, ch, block) {
  if (ch.type === "moved") {
    const from = ch.from_section || "原位置";
    const to = ch.to_section || "新位置";
    const text = from === to ? `在第 ${ch.from_line || "?"} 行附近整体移动，内容未改。` : `由「${from}」移至「${to}」，内容未改。`;
    parent.appendChild(el("div", "change-lead", text));
    return;
  }
  if (ch.type === "moved_modified") {
    const from = ch.from_section || "原位置";
    const to = ch.to_section || "新位置";
    parent.appendChild(el("div", "change-move-route", `原在「${from}」，移入「${to}」后改写`));
  }
  if (!block) {
    parent.appendChild(el("div", "change-lead", (ch.preview && ch.preview.lead) || "源码或排版细节更新"));
    return;
  }
  const isCaption = ch.kind === "figure" || ch.kind === "table";
  if (ch.type === "added" || ch.type === "removed") {
    let text;
    if (ch.kind === "equation") {
      text = truncateText(mathToPlain(block[ch.type === "added" ? "new" : "old"]?.formula || "", ch.type === "added" ? "new" : "old"), 130);
    } else {
      const v = block[ch.type === "added" ? "new" : "old"];
      text = plainTokens((isCaption ? v?.caption_tokens : v?.tokens) || [], ch.type === "added" ? "new" : "old", 140);
    }
    if (text) {
      const preview = el("div", "change-preview");
      preview.appendChild(el("span", ch.type === "added" ? "prev-after" : "prev-before", text));
      parent.appendChild(preview);
    } else {
      parent.appendChild(el("div", "change-lead", (ch.preview && ch.preview.lead) || "内容有更新"));
    }
    return;
  }
  if (ch.kind === "equation") {
    const oldF = mathToPlain(block.old?.formula || "", "old");
    const newF = mathToPlain(block.new?.formula || "", "new");
    if (oldF !== newF) {
      const preview = el("div", "change-preview");
      preview.append(el("span", "prev-before", truncateText(oldF, 64)), el("span", "prev-arrow", " → "), el("span", "prev-after", truncateText(newF, 64)));
      parent.appendChild(preview);
      return;
    }
  }
  const segs = block.segments || block.caption_segments;
  if (segs && segs.some((s) => s.op !== "equal")) {
    if (appendSegmentPreview(parent, segs)) return;
  }
  parent.appendChild(el("div", "change-lead", (ch.preview && ch.preview.lead) || "源码或排版细节更新"));
}

function buildChangeCard(ch) {
  const block = blockByUid(ch.target_uid);
  const card = el("button", "change-card");
  card.type = "button";
  card.dataset.seq = String(ch.seq);
  card.dataset.type = ch.type;
  card.setAttribute("aria-label", `修订 ${ch.seq}：${TYPE_LABEL[ch.type] || "改写"}，${ch.section || ""}`);
  if (state.activeChange === ch.seq) card.classList.add("is-active");
  const num = el("span", "change-num", pad2(ch.seq));
  const main = el("span", "change-main");
  const top = el("span", "change-topline");
  top.appendChild(el("span", "type-pill", TYPE_LABEL[ch.type] || "修订"));
  top.appendChild(el("span", "change-kind", KIND_LABEL[ch.kind] || "内容"));
  main.appendChild(top);
  main.appendChild(el("span", "change-section", ch.section || "正文"));
  appendPreviewTo(main, ch, block);
  const foot = el("span", "change-foot");
  const delta = el("span", "change-delta");
  const ins = ch.counts?.inserted || 0;
  const del = ch.counts?.deleted || 0;
  if (ins || del) {
    delta.title = `新增 ${ins} 个、删去 ${del} 个可比较词元`;
    if (ins) delta.appendChild(el("span", "delta-ins", "+" + ins));
    if (del) delta.appendChild(el("span", "delta-del", "−" + del));
  } else if (ch.type === "moved") {
    delta.textContent = "位置变化";
  } else {
    delta.textContent = ch.kind === "equation" ? "公式更新" : "排版 / 结构";
  }
  let lines = "";
  if (ch.type === "added") lines = `修订稿 L${ch.to_line ?? "?"}`;
  else if (ch.type === "removed") lines = `原稿 L${ch.from_line ?? "?"}`;
  else if (ch.type === "moved" || ch.type === "moved_modified") lines = `L${ch.from_line ?? "?"} → L${ch.to_line ?? "?"}`;
  else lines = `L${ch.to_line ?? ch.from_line ?? "?"}`;
  foot.append(delta, el("span", "change-lines", lines));
  main.appendChild(foot);
  card.append(num, main);
  card.addEventListener("click", () => goToChange(ch.seq));
  return card;
}

function renderChangeList() {
  const box = $("#changeList");
  box.replaceChildren();
  const r = state.review;
  if (!r) return;
  const changes = r.changes || [];
  if (!changes.length) {
    if (r.is_same) {
      box.appendChild(panelEmpty("spark", "等待第一份修改稿", "当前是审阅基准。每次润色完成后添加修改稿，TexProof 会列出全部修订并逐处定位。", {
        label: "添加修改稿",
        fn: () => openFolderRevisionModal(),
      }));
    } else if (r.to_round && r.to_round.editable) {
      box.appendChild(panelEmpty("file", "工作副本等待修改", "切到顶部「修订后tex」，直接修改这一版的 LaTeX 源码。停止输入后会自动保存，保存的改动会立即出现在这里。", {
        label: "打开 TeX 编辑器",
        fn: () => setMode("source"),
      }));
    } else if (r.assets && r.assets.length) {
      box.appendChild(panelEmpty("image", "正文没有差异", `有 ${r.assets.length} 个附属文件发生了变化，可打开附件清单查看。`, {
        label: "查看附件变化",
        fn: openAssets,
      }));
    } else {
      box.appendChild(panelEmpty("check", "这一轮没有改动", "两份稿件的正文、公式、图注与结构一致。"));
    }
    return;
  }
  const frag = document.createDocumentFragment();
  changes.forEach((ch) => frag.appendChild(buildChangeCard(ch)));
  box.appendChild(frag);
}

function renderOutline() {
  const box = $("#outlineList");
  box.replaceChildren();
  const r = state.review;
  if (!r) return;
  const items = r.outline || [];
  if (!items.length) {
    box.appendChild(el("p", "outline-intro", "本稿没有可列出的章节标题。"));
    return;
  }
  const frag = document.createDocumentFragment();
  items.forEach((item) => {
    const btn = el("button", "outline-item level-" + item.level);
    btn.type = "button";
    btn.dataset.uid = item.block_uid || "";
    btn.style.paddingLeft = (7 + (item.level - 1) * 15) + "px";
    btn.title = item.section || item.title;
    if (item.number) btn.appendChild(el("span", "outline-number", item.number));
    btn.appendChild(el("span", "outline-text", plainTokensFromTitle(item.title)));
    if (item.status && item.status !== "unchanged") btn.appendChild(el("span", "outline-changed-dot"));
    btn.addEventListener("click", () => jumpToOutline(item.block_uid));
    frag.appendChild(btn);
  });
  box.appendChild(frag);
}

function plainTokensFromTitle(title) {
  return String(title || "").replace(/\s+/g, " ").trim();
}

async function jumpToOutline(uid) {
  if (!uid) return;
  if (state.tab !== "review") await setTab("review");
  if (state.tab !== "review") return;
  if (state.mode === "source") {
    await setMode("markup");
    if (state.mode === "source") return;
  }
  if (state.focusOnly) setFocusOnly(false);
  let target = $(`#paper .block[data-uid="${uid}"]`);
  if (!target && state.mode === "original") {
    await setMode("markup");
    if (state.mode === "source") return;
    target = $(`#paper .block[data-uid="${uid}"]`);
  }
  if (!target) return;
  scrollReviewTarget(target);
  target.classList.add("is-float-target");
  window.setTimeout(() => target.classList.remove("is-float-target"), 1300);
  toggleRight(false);
}

function scrollReviewTarget(target) {
  const scroller = $("#stageScroll");
  const srect = scroller.getBoundingClientRect();
  const trect = target.getBoundingClientRect();
  const distance = Math.abs((trect.top + trect.height / 2) - (srect.top + srect.height / 2));
  const far = distance > Math.max(2200, scroller.clientHeight * 2.5);
  target.scrollIntoView({ behavior: (isReducedMotion() || far) ? "instant" : "smooth", block: "center" });
}

function renderAssetNotice() {
  const box = $("#assetNotice");
  const r = state.review;
  box.replaceChildren();
  if (!r || !r.assets || !r.assets.length) { box.hidden = true; return; }
  const btn = el("button", "asset-notice-button");
  btn.type = "button";
  btn.addEventListener("click", openAssets);
  const first = r.assets[0];
  btn.appendChild(svgIcon(first.is_image ? "image" : "file"));
  const copy = el("span");
  copy.append(
    el("strong", "", `附属文件有 ${r.assets.length} 项变化`),
    el("small", "", first.path + (r.assets.length > 1 ? ` 等 ${r.assets.length} 个文件` : "")),
  );
  btn.appendChild(copy);
  box.appendChild(btn);
  box.hidden = false;
}

function renderAssetList() {
  const box = $("#assetList");
  box.replaceChildren();
  const r = state.review;
  if (!r) return;
  const statusLabel = { modified: "已更新", added: "新增", removed: "移除" };
  for (const a of r.assets || []) {
    const row = el("div", "asset-row");
    const iconBox = el("span", "asset-row-icon");
    iconBox.appendChild(svgIcon(a.is_image ? "image" : "file"));
    const copy = el("div", "asset-row-copy");
    copy.append(el("strong", "", a.path), el("small", "", `大小 ${formatBytes(a.size_before)} → ${formatBytes(a.size_after)}` + (a.is_tex ? " · 这是额外的 .tex 文件" : "")));
    row.append(iconBox, copy, el("span", "asset-row-tag", statusLabel[a.status] || a.status));
    box.appendChild(row);
  }
  const note = el("p", "modal-lead");
  note.style.marginTop = "14px";
  note.style.marginBottom = "0";
  note.style.fontSize = "11px";
  note.textContent = "除了主文件之外的 .tex 分文件若有改动，也会先列在这里；当前逐块对照只解析主文件。";
  box.appendChild(note);
}

/* --------------------------------------------------------------------------
   Active revision, jump navigation and keyboard shortcuts
   -------------------------------------------------------------------------- */

function markActiveBlocks(seq) {
  $$("#paper .block").forEach((b) => {
    b.classList.toggle("is-active", Boolean(seq) && b.dataset.changeSeq === String(seq));
  });
}

function updateChangeCardStates() {
  $$("#changeList .change-card").forEach((card) => {
    card.classList.toggle("is-active", Number(card.dataset.seq) === state.activeChange);
  });
}

function updateChangePosition() {
  const total = state.review ? state.review.changes.length : 0;
  const active = state.activeChange && state.review && state.review.changes.some((c) => c.seq === state.activeChange) ? state.activeChange : 0;
  $("#changePosition").textContent = `${pad2(active)} / ${pad2(total)}`;
}

function changeTargetUid(ch) {
  if (state.mode === "original" && ["moved", "moved_modified"].includes(ch.type) && ch.origin_uid) return ch.origin_uid;
  return ch.target_uid;
}

function setActiveChange(seq, { scroll = false, cards = true } = {}) {
  if (!state.review) return;
  const ch = state.review.changes.find((c) => c.seq === Number(seq));
  if (!ch) return;
  state.activeChange = ch.seq;
  markActiveBlocks(ch.seq);
  updateChangeCardStates();
  updateChangePosition();
  if (cards) {
    const card = $(`#changeList .change-card[data-seq="${ch.seq}"]`);
    if (card) card.scrollIntoView({ block: "nearest" });
  }
  if (scroll) {
    let targetUid = changeTargetUid(ch);
    let target = targetUid ? $(`#paper .block[data-uid="${targetUid}"]`) : null;
    if (!target && state.focusOnly) {
      setFocusOnly(false);
      target = targetUid ? $(`#paper .block[data-uid="${targetUid}"]`) : null;
    }
    if (!target) {
      const fallback = ch.target_uid ? $(`#paper .block[data-uid="${ch.target_uid}"]`) : null;
      target = fallback;
    }
    if (target) {
      scrollReviewTarget(target);
    }
  }
}

async function goToChange(seq) {
  let ch = findChange(seq);
  if (!ch) return;
  if (state.tab !== "review") await setTab("review");
  if (state.tab !== "review") return;
  if (state.mode === "source") {
    const block = blockByUid(ch.target_uid);
    if (block && block.new) {
      setActiveChange(ch.seq, { cards: true });
      await locateSourceBlock(block.new);
      toggleRight(false);
      return;
    }
    setActiveChange(ch.seq, { cards: true });
    toast("这一处内容在当前版本中已不存在，源码中没有对应的文字位置。", "info", 4000);
    return;
  }
  ch = findChange(seq);
  if (!ch) return;
  if (state.mode === "original" && ch.type === "added") {
    await setMode("markup");
  } else if (state.mode === "original" && ["moved", "moved_modified"].includes(ch.type) && !ch.origin_uid) {
    await setMode("markup");
  }
  if (state.rightTab !== "changes") setRightTab("changes");
  setActiveChange(ch.seq, { scroll: true, cards: true });
  toggleRight(false);
}

function goRelativeChange(direction) {
  if (!state.review) return;
  const changes = state.review.changes || [];
  if (!changes.length) return;
  let idx = changes.findIndex((c) => c.seq === state.activeChange);
  if (idx < 0) idx = direction > 0 ? -1 : 0;
  idx = (idx + direction + changes.length) % changes.length;
  goToChange(changes[idx].seq);
}

function handlePaperClick(event) {
  const lightboxBtn = event.target.closest("[data-lightbox-src]");
  if (lightboxBtn) {
    openLightbox(lightboxBtn.dataset.lightboxSrc, lightboxBtn.dataset.lightboxCaption || "");
    return;
  }
  if (event.target.closest("a")) return;
  const origin = event.target.closest(".move-origin-card");
  if (origin) {
    const block = origin.closest(".block");
    if (block && block.dataset.changeSeq) goToChange(Number(block.dataset.changeSeq));
    return;
  }
  const selection = window.getSelection ? window.getSelection() : null;
  if (selection && selection.toString().trim()) return;
  const block = event.target.closest(".block.has-change");
  if (block && block.dataset.changeSeq) setActiveChange(Number(block.dataset.changeSeq));
}

function isReducedMotion() {
  return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
}

/* --------------------------------------------------------------------------
   Proofs (TeX compile + latexdiff + page images)
   -------------------------------------------------------------------------- */

function proofKindAvailable(kind) {
  const r = state.review;
  if (!r) return false;
  if (!state.capabilities.tex) return false;
  if (r.is_baseline || r.is_same) return kind === "current";
  if (kind === "diff") return Boolean(state.capabilities.latexdiff);
  return true;
}

function defaultProofKind() {
  const r = state.review;
  if (!r) return "current";
  if (r.is_baseline || r.is_same) return "current";
  return state.capabilities.latexdiff ? "diff" : "current";
}

function syncProofButtons() {
  $$(".proof-variant-switch button").forEach((b) => {
    const kind = b.dataset.proofKind;
    const available = proofKindAvailable(kind);
    b.disabled = !available;
    b.classList.toggle("is-active", state.proofVariant === kind);
    if (!available) {
      b.title = kind === "diff"
        ? (state.capabilities.latexdiff ? "当前版本没有可比较的较早版本" : "本机未找到 latexdiff")
        : "当前版本没有可比较的较早版本";
    } else b.removeAttribute("title");
  });
}

function ensureProof(force = false) {
  if (state.tab !== "proof") return;
  const r = state.review;
  if (!r) return;
  if (!state.proofVariant) state.proofVariant = defaultProofKind();
  const kind = state.proofVariant;
  syncProofButtons();
  if (!state.capabilities.tex) {
    state.proofLoading = false;
    state.proof = null;
    state.proofError = {
      code: "tex_missing",
      message: "未检测到本机 TeX 环境（latexmk / pdflatex）。请安装 TeX Live 或 MiKTeX，并重新打开启动脚本。\n行内审阅不依赖 TeX，仍可正常使用。",
    };
    renderProofState();
    return;
  }
  if (!force && state.proofByVariant[kind]) {
    state.proofLoading = false;
    state.proofPendingKind = null;
    state.proofError = null;
    state.proof = state.proofByVariant[kind];
    renderProofState();
    return;
  }
  if (!force && state.proofLoading && state.proofPendingKind === kind) {
    renderProofState();
    return;
  }
  const requestId = ++proofRequestId;
  state.proofLoading = true;
  state.proofPendingKind = kind;
  state.proofError = null;
  state.proof = null;
  renderProofState();
  const pid = state.project.id;
  const rid = state.round.id;
  api(`/api/projects/${encodeURIComponent(pid)}/rounds/${encodeURIComponent(rid)}/proof`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ kind, scope: state.scope }),
  }).then((meta) => {
    if (requestId !== proofRequestId || !state.review) return;
    state.proofLoading = false;
    state.proofPendingKind = null;
    state.proofByVariant[kind] = meta;
    if (state.proofVariant === kind) state.proof = meta;
    if (state.tab === "proof") renderProofState();
  }).catch((err) => {
    if (requestId !== proofRequestId) return;
    state.proofLoading = false;
    state.proofPendingKind = null;
    state.proofError = { code: err.code, message: err.message };
    if (state.tab === "proof") renderProofState();
  });
}

function selectProofKind(kind) {
  if (!proofKindAvailable(kind) || state.proofVariant === kind) return;
  state.proofVariant = kind;
  state.proofError = null;
  syncProofButtons();
  ensureProof();
}

function proofNote(kind) {
  if (kind === "diff") return "标记版由 latexdiff 自动生成：绿色下划线为新增，红色删除线为删去。整表以块为单位处理，以免复杂表格宏报错；移动与细微字符变化以行内审阅为准。";
  if (kind === "base") return "这是参与本轮比较的较早版本的原始排版，用于核对真实页面。";
  return "这是当前修订稿经 TeX 引擎真实编译后的样张，包含参考文献、图表与分页。";
}

function renderProofState() {
  syncProofButtons();
  const root = $("#proofState");
  root.replaceChildren();
  if (!state.review) return;
  const kind = state.proofVariant || defaultProofKind();
  const kindLabel = PROOF_LABEL[kind] || "校样";

  if (state.proofLoading) {
    const card = el("div", "proof-loading-card");
    const art = el("div", "proof-loading-art");
    art.appendChild(el("span", "spinner"));
    card.appendChild(art);
    card.appendChild(el("h3", "", `正在排版「${kindLabel}」…`));
    card.appendChild(el("p", "", "使用本机 TeX Live 生成真实 PDF，再把页面渲染成预览图。首次编译通常需要 10–20 秒；同一版本的结果会被缓存。"));
    const steps = el("div", "proof-loading-steps");
    const names = kind === "diff" ? ["latexdiff 生成对照稿", "LaTeX 排版", "页面渲染"] : ["LaTeX 排版", "参考文献处理", "页面渲染"];
    names.forEach((n) => steps.appendChild(el("span", "", n)));
    card.appendChild(steps);
    root.appendChild(card);
    return;
  }

  if (state.proofError) {
    const card = el("div", "proof-error-card");
    card.appendChild(svgIcon("info", "icon icon-lg"));
    card.appendChild(el("h3", "", `「${kindLabel}」未能生成`));
    card.appendChild(el("p", "", "PDF 校样没有影响正文的修订数据。你可以修正 TeX 问题后重试，或切换到其他校样类型。"));
    card.appendChild(el("pre", "error-detail", state.proofError.message || "未知错误"));
    const actions = el("div", "proof-actions");
    const retry = el("button", "btn btn-accent", "重试");
    retry.type = "button";
    retry.addEventListener("click", () => ensureProof(true));
    actions.appendChild(retry);
    if (kind !== "current" && proofKindAvailable("current")) {
      const alt = el("button", "btn btn-outline", "改看修订稿");
      alt.type = "button";
      alt.addEventListener("click", () => selectProofKind("current"));
      actions.appendChild(alt);
    }
    card.appendChild(actions);
    root.appendChild(card);
    return;
  }

  if (!state.proof) {
    const card = el("div", "proof-empty-card");
    card.appendChild(svgIcon("printer", "icon icon-lg"));
    card.appendChild(el("h3", "", `生成「${kindLabel}」`));
    const text = state.capabilities.tex
      ? "将会在本地调用 TeX 引擎编译这一版稿件，并缓存生成的 PDF 与页面预览。"
      : "没有检测到本机 TeX 环境；安装 TeX Live 或 MiKTeX 后可使用 PDF 校样。";
    card.appendChild(el("p", "", text));
    const actions = el("div", "proof-actions");
    const start = el("button", "btn btn-accent", "开始生成");
    start.type = "button";
    start.disabled = !state.capabilities.tex;
    start.addEventListener("click", () => ensureProof());
    actions.appendChild(start);
    card.appendChild(actions);
    root.appendChild(card);
    return;
  }

  const meta = state.proof;
  const wrap = el("div", "proof-results");
  const bar = el("div", "proof-results-bar");
  const info = el("div", "proof-results-meta");
  info.appendChild(el("strong", "", kindLabel));
  const sep1 = el("span", "meta-sep"); info.appendChild(sep1);
  info.appendChild(el("span", "", meta.page_count + " 页"));
  info.appendChild(el("span", "meta-sep"));
  info.appendChild(el("span", "", meta.cached ? "来自本地缓存" : `编译耗时 ${meta.compile_seconds} 秒`));
  info.appendChild(el("span", "meta-sep"));
  if (meta.warning_count) {
    const warn = el("span", "meta-warning", `${meta.warning_count} 条编译提醒`);
    warn.title = (meta.warnings || []).join("\n");
    info.appendChild(warn);
  } else info.appendChild(el("span", "", "没有编译提醒"));
  const actions = el("div", "proof-results-actions");
  const download = el("a", "btn btn-quiet", "");
  download.href = meta.pdf_url;
  download.download = `texproof_${state.round.seq}_${kind}.pdf`;
  download.appendChild(svgIcon("download"));
  download.appendChild(document.createTextNode("下载 PDF"));
  const open = el("a", "btn btn-quiet");
  open.href = meta.pdf_url;
  open.target = "_blank";
  open.rel = "noopener";
  open.title = "在新标签页打开 PDF";
  open.appendChild(svgIcon("external"));
  open.appendChild(document.createTextNode("新窗口"));
  actions.append(download, open);
  bar.append(info, actions);

  wrap.appendChild(bar);
  const note = el("p", "proof-note");
  note.innerHTML = "";
  note.appendChild(el("strong", "", "怎么看："));
  note.appendChild(document.createTextNode(" " + proofNote(kind)));
  wrap.appendChild(note);
  const pages = el("div", "proof-pages");
  (meta.pages || []).forEach((page) => {
    const fig = el("figure", "proof-page");
    const img = document.createElement("img");
    img.loading = page.page <= 2 ? "eager" : "lazy";
    img.src = page.url;
    img.alt = `第 ${page.page} 页 PDF 校样`;
    img.width = page.width;
    img.height = page.height;
    fig.appendChild(img);
    fig.appendChild(el("figcaption", "", `第 ${page.page} / ${meta.page_count} 页`));
    pages.appendChild(fig);
  });
  wrap.appendChild(pages);
  root.appendChild(wrap);
}

/* --------------------------------------------------------------------------
   Importing a project / adding a revision
   -------------------------------------------------------------------------- */

const SKIP_PARTS = new Set([".git", ".svn", ".hg", ".texproof", "node_modules", "__MACOSX", ".venv", "venv"]);
const SKIP_SUFFIXES = [".aux", ".log", ".out", ".fls", ".fdb_latexmk", ".synctex.gz", ".synctex", ".toc", ".lof", ".lot", ".blg", ".xdv"];

function cleanPickedPath(file, fromFolder) {
  let raw = String((fromFolder && file.webkitRelativePath) || file.name || "").replace(/\\/g, "/");
  if (fromFolder) {
    const parts = raw.split("/").filter(Boolean);
    if (parts.length > 1) parts.shift();
    raw = parts.join("/");
  }
  return raw.replace(/^\/+/, "");
}

function isSkippedUploadPath(path) {
  const parts = path.split("/");
  if (parts.some((p) => SKIP_PARTS.has(p))) return true;
  const base = parts[parts.length - 1] || "";
  if (base === ".DS_Store" || base === "Thumbs.db" || base === "desktop.ini") return true;
  const low = path.toLowerCase();
  return SKIP_SUFFIXES.some((suffix) => low.endsWith(suffix));
}

function filesFromPicker(fileList, fromFolder) {
  const map = new Map();
  for (const file of Array.from(fileList || [])) {
    const path = cleanPickedPath(file, fromFolder);
    if (!path || isSkippedUploadPath(path)) continue;
    map.set(path, { path, file, size: file.size || 0 });
  }
  return Array.from(map.values()).sort((a, b) => a.path.localeCompare(b.path));
}

function setUploadError(message) {
  const box = $("#uploadError");
  if (!message) { box.hidden = true; box.textContent = ""; return; }
  box.textContent = message;
  box.hidden = false;
  box.scrollIntoView({ block: "nearest" });
}

function defaultUploadSubmitLabel() {
  return state.uploadMode === "new" ? "开始对照" : "添加并对照";
}

const MAX_UPLOAD_BYTES = 200 * 1024 * 1024;

function hasTexFile(files) {
  return files.some((f) => f.path.toLowerCase().endsWith(".tex"));
}

function filesSize(files) {
  return files.reduce((sum, f) => sum + f.size, 0);
}

function describeFiles(files) {
  const tex = files.filter((f) => f.path.toLowerCase().endsWith(".tex")).length;
  let meta = `${files.length} 个文件 · ${tex} 个 .tex · ${formatBytes(filesSize(files))}`;
  if (files.some((f) => f.path === "main.tex")) meta += " · 含 main.tex";
  return meta;
}

function syncUploadSubmitState() {
  const submit = $("#uploadSubmit");
  if (!state.uploading) {
    $(".btn-label", submit).textContent = defaultUploadSubmitLabel();
    $(".btn-spinner", submit).hidden = true;
  }
  let ready;
  if (state.uploadMode === "new") {
    const o = state.selectedOriginalFiles;
    const r = state.selectedRevisedFiles;
    ready = o.length > 0 && r.length > 0 && hasTexFile(o) && hasTexFile(r) && filesSize(o) + filesSize(r) <= MAX_UPLOAD_BYTES;
  } else {
    ready = state.selectedRevisedFiles.length > 0;
  }
  submit.disabled = state.uploading || !ready;
}

function updatePairUI() {
  const specs = [
    { prefix: "original", files: state.selectedOriginalFiles, role: "原稿", emptyHeadline: "选择原稿所在文件夹" },
    { prefix: "revised", files: state.selectedRevisedFiles, role: "修改稿", emptyHeadline: "选择修改稿所在文件夹" },
  ];
  for (const spec of specs) {
    const files = spec.files;
    const chosen = files.length > 0;
    const card = document.getElementById(spec.prefix + "Card");
    card.classList.toggle("has-files", chosen);
    document.getElementById(spec.prefix + "Status").textContent = chosen ? "已选择" : "待选择";
    document.getElementById(spec.prefix + "Headline").textContent = chosen ? `已选择${spec.role}文件` : spec.emptyHeadline;
    document.getElementById(spec.prefix + "Meta").textContent = chosen ? describeFiles(files) : "尚未选择";
    const clearBtn = document.getElementById(spec.prefix + "ClearBtn");
    clearBtn.hidden = !chosen;
    clearBtn.disabled = state.uploading;
    const folderBtn = document.getElementById(spec.prefix + "FolderBtn");
    folderBtn.textContent = chosen ? "重新选择" : "选择文件夹";
    folderBtn.disabled = state.uploading;
    document.getElementById(spec.prefix + "FilesBtn").disabled = state.uploading;
  }
  const originalOk = hasTexFile(state.selectedOriginalFiles);
  $("#baselineOnlyBtn").disabled = state.uploading || !originalOk;
  syncUploadSubmitState();
}

function updatePickUI() {
  const files = state.selectedRevisedFiles;
  const n = files.length;
  const zone = $("#pickZone");
  const summary = $("#pickSummary");
  zone.classList.toggle("has-files", n > 0);
  $("#pickHeadline").textContent = n > 0
    ? "已选择修改稿文件"
    : "点击选择修改稿文件夹";
  $("#pickFolderBtn").disabled = state.uploading;
  $("#pickFilesBtn").disabled = state.uploading;
  $("#clearPickBtn").disabled = state.uploading;
  if (!n) {
    summary.hidden = true;
    syncUploadSubmitState();
    return;
  }
  summary.hidden = false;
  $("#pickSummaryTitle").textContent = `已选择 ${n} 个文件`;
  $("#pickSummaryMeta").textContent = describeFiles(files);
  const list = $("#pickFileList");
  list.replaceChildren();
  files.slice(0, 8).forEach((f) => list.appendChild(el("li", "", f.path)));
  if (n > 8) list.appendChild(el("li", "more", `+${n - 8} 个文件`));
  syncUploadSubmitState();
}

function resetPickSelection() {
  state.selectedRevisedFiles = [];
  $("#folderInput").value = "";
  $("#filesInput").value = "";
  setUploadError("");
  updatePickUI();
}

function resetPairSelection(which) {
  if (which === "original") {
    state.selectedOriginalFiles = [];
    $("#originalFolderInput").value = "";
    $("#originalFilesInput").value = "";
  } else {
    state.selectedRevisedFiles = [];
    $("#revisedFolderInput").value = "";
    $("#revisedFilesInput").value = "";
  }
  setUploadError("");
  updatePairUI();
}

function setFolderError(id, message) {
  const box = document.getElementById(id);
  if (!box) return;
  box.hidden = !message;
  box.textContent = message || "";
}

function announceCardUpdate(info) {
  if (!info) return;
  if (info.status === "generated") {
    toast("论文背景卡已自动生成 / 更新。", "success", 4200);
  } else if (info.status === "error") {
    toast("论文背景卡自动生成 / 更新失败：" + (info.message || "未知错误"), "error", 6000);
  }
}

function openFolderProjectModal() {
  const form = $("#folderProjectForm");
  if (form) form.reset();
  $("#folderOriginalSame").checked = false;
  syncFolderOriginalFields();
  setFolderError("folderProjectError", "");
  openModal("folderProjectModal");
  window.setTimeout(() => $("#folderProjectPath")?.focus({ preventScroll: true }), 40);
}

function syncFolderOriginalFields() {
  const same = Boolean($("#folderOriginalSame")?.checked);
  const input = $("#folderOriginalPath");
  const browse = $("#browseOriginalFolderBtn");
  if (!input) return;
  if (same) {
    if (input.value) input.dataset.separatePath = input.value;
    input.value = "";
    input.placeholder = "与项目文件夹相同";
    input.disabled = true;
    if (browse) browse.disabled = true;
  } else {
    input.disabled = false;
    if (browse) browse.disabled = false;
    input.placeholder = "例如：D:\\Papers\\MyPaper-v1";
    if (input.dataset.separatePath !== undefined) {
      input.value = input.dataset.separatePath;
      delete input.dataset.separatePath;
    }
  }
}

function openFolderRevisionModal() {
  if (!state.project) return;
  setFolderError("folderRevisionError", "");
  $("#folderRevisionPath").value = state.project.root || "";
  $("#folderRevisionLabel").value = "";
  $("#folderRevisionNote").value = "";
  openModal("folderRevisionModal");
  window.setTimeout(() => $("#folderRevisionPath")?.focus({ preventScroll: true }), 40);
}

async function browseFolderField(inputId, buttonId, errorId, title, initial = "") {
  const button = document.getElementById(buttonId);
  if (!button || button.disabled) return;
  const old = button.textContent;
  button.disabled = true;
  button.textContent = "选择中…";
  setFolderError(errorId, "");
  try {
    const input = document.getElementById(inputId);
    const result = await api("/api/fs/pick-folder", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title, initial: (input && input.value.trim()) || initial }),
    });
    if (result && typeof result.path === "string" && result.path) input.value = result.path;
  } catch (err) {
    setFolderError(errorId, err.message || "无法打开文件夹选择器，请直接在输入框填写路径。");
  } finally {
    button.disabled = false;
    button.textContent = old;
  }
}

function setFolderSubmitBusy(buttonId, busy, label) {
  const button = document.getElementById(buttonId);
  if (!button) return;
  button.disabled = busy;
  const labelNode = button.querySelector(".btn-label");
  const spinner = button.querySelector(".btn-spinner");
  if (labelNode) labelNode.textContent = busy ? "正在处理…" : label;
  if (spinner) spinner.hidden = !busy;
}

async function submitFolderProject(event) {
  event.preventDefault();
  const folder = $("#folderProjectPath").value.trim();
  if (!folder) {
    setFolderError("folderProjectError", "请填写或浏览选择一个项目文件夹。");
    $("#folderProjectPath").focus();
    return;
  }
  const sameAsProject = Boolean($("#folderOriginalSame").checked);
  const originalFolder = sameAsProject ? "" : $("#folderOriginalPath").value.trim();
  if (!sameAsProject && !originalFolder) {
    setFolderError("folderProjectError", "请填写原稿文件夹；如果原稿就在项目文件夹中，请勾选「项目文件夹就是原稿文件夹」。");
    $("#folderOriginalPath").focus();
    return;
  }
  setFolderError("folderProjectError", "");
  if (state.sourceDirty || state.sourceFlushPromise) {
    const saved = await flushSourceSave();
    if (!saved) {
      setFolderError("folderProjectError", "当前修改还没有保存成功，请先处理保存问题再切换项目。");
      return;
    }
  }
  setFolderSubmitBusy("folderProjectSubmit", true, "打开 / 创建项目");
  try {
    const title = $("#folderProjectTitleInput").value.trim();
    const res = await api("/api/projects/from-folder", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        folder,
        title,
        original_folder: originalFolder,
        original_is_project: sameAsProject,
      }),
    });
    await refreshState();
    const updated = findProject(res.project.id) || res.project;
    const latest = updated.rounds[updated.rounds.length - 1];
    state.scope = "previous";
    state.focusOnly = false;
    state.mode = "markup";
    state.tab = "review";
    resetSourceState();
    savePrefs();
    toggleRail(false);
    await enterSelection(updated, latest);
    toast(res.created ? `已创建项目「${updated.title}」，原稿快照已保存在项目文件夹的 .texproof 中。` : `已打开项目「${updated.title}」。`, "success", 5200);
    announceCardUpdate(res.card_update);
  } catch (err) {
    setFolderError("folderProjectError", err.message || "打开项目文件夹失败。");
  } finally {
    setFolderSubmitBusy("folderProjectSubmit", false, "打开 / 创建项目");
  }
}

async function submitFolderRevision(event) {
  event.preventDefault();
  if (!state.project) return;
  const folder = $("#folderRevisionPath").value.trim();
  if (!folder) {
    setFolderError("folderRevisionError", "请填写或浏览选择修改稿文件夹。");
    $("#folderRevisionPath").focus();
    return;
  }
  setFolderError("folderRevisionError", "");
  if (state.sourceDirty || state.sourceFlushPromise) {
    const saved = await flushSourceSave();
    if (!saved) {
      setFolderError("folderRevisionError", "当前修改还没有保存成功，请先处理保存问题。");
      return;
    }
  }
  setFolderSubmitBusy("folderRevisionSubmit", true, "添加为新版本");
  const pid = state.project.id;
  try {
    const res = await api(`/api/projects/${encodeURIComponent(pid)}/revisions/from-folder`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        folder,
        label: $("#folderRevisionLabel").value.trim(),
        note: $("#folderRevisionNote").value.trim(),
      }),
    });
    await refreshState();
    const updated = findProject(pid) || res.project;
    const latest = updated.rounds[updated.rounds.length - 1];
    state.scope = "previous";
    state.focusOnly = false;
    state.mode = "markup";
    state.tab = "review";
    resetSourceState();
    savePrefs();
    toggleRail(false);
    await enterSelection(updated, latest);
    toast(`已添加「${latest.label}」：这一版是最新版本，可直接切到「修订后tex」继续修改，修改会与上一版对照。`, "success", 5600);
    announceCardUpdate(res.card_update);
  } catch (err) {
    setFolderError("folderRevisionError", err.message || "添加新版本失败。");
  } finally {
    setFolderSubmitBusy("folderRevisionSubmit", false, "添加为新版本");
  }
}

function openUpload(mode = "new") {
  if (mode === "revision" && !state.project) mode = "new";
  state.uploadMode = mode;
  state.selectedOriginalFiles = [];
  state.selectedRevisedFiles = [];
  state.uploading = false;
  setUploadError("");
  [
    "originalFolderInput", "originalFilesInput", "revisedFolderInput", "revisedFilesInput",
    "folderInput", "filesInput",
  ].forEach((id) => { document.getElementById(id).value = ""; });
  $("#projectTitleInput").value = "";
  $("#roundLabelInput").value = "";
  $("#roundNoteInput").value = "";
  const isNew = mode === "new";
  $("#uploadModal .upload-modal").classList.toggle("is-new", isNew);
  $("#newProjectPickers").hidden = !isNew;
  $("#pairTip").hidden = !isNew;
  $("#singlePickerWrap").hidden = isNew;
  $("#baselineOnlyRow").hidden = !isNew;
  $("#projectTitleField").hidden = !isNew;
  $("#revisionFields").hidden = false;
  $("#uploadKicker").textContent = isNew ? "NEW COMPARISON · 新建对照" : "NEW REVISION · 添加修改稿";
  $("#uploadTitle").textContent = isNew ? "选择原稿与修改稿" : "添加一份修改稿";
  if (isNew) {
    $("#uploadDesc").innerHTML = "分别选择原稿与修改稿所在的文件夹。TexProof 会立即创建两个独立版本并开始第一轮对照；两版只保存在本机。";
    $("#roundLabelInput").value = "第 1 轮润色";
    $("#roundLabelInput").placeholder = "例如：第 1 轮润色";
    $("#roundNoteInput").placeholder = "例如：首次润色，调整引言与图注";
    updatePairUI();
  } else {
    $("#uploadDesc").textContent = `把修改后的稿件叠加到「${state.project.title}」的最新版之上，不覆盖旧版本。你可以选择整个论文文件夹，也可以只选改动过的 main.tex 等源码文件。`;
    $("#roundLabelInput").placeholder = `例如：第 ${state.project.rounds.length} 轮润色`;
    $("#roundLabelInput").value = `第 ${state.project.rounds.length} 轮润色`;
    $("#roundNoteInput").placeholder = "例如：压缩引言、补强图注、调整附录";
    updatePickUI();
  }
  openModal("uploadModal");
}

function setUploadBusy(busy) {
  state.uploading = busy;
  const submit = $("#uploadSubmit");
  $(".btn-label", submit).textContent = busy ? "正在导入并对照…" : defaultUploadSubmitLabel();
  $(".btn-spinner", submit).hidden = !busy;
  $("#uploadForm").querySelectorAll('input[type="text"]').forEach((inp) => { inp.disabled = busy; });
  $("#baselineOnlyBtn").disabled = busy || !hasTexFile(state.selectedOriginalFiles);
  if (state.uploadMode === "new") updatePairUI();
  else updatePickUI();
}

function bufferToBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  const chunk = 0x8000;
  const pieces = [];
  for (let i = 0; i < bytes.length; i += chunk) {
    pieces.push(String.fromCharCode.apply(null, bytes.subarray(i, i + chunk)));
  }
  return btoa(pieces.join(""));
}

async function encodeSelectedFiles(entries) {
  const out = [];
  for (let i = 0; i < entries.length; i += 1) {
    const entry = entries[i];
    const buffer = await entry.file.arrayBuffer();
    out.push({ path: entry.path, data: bufferToBase64(buffer) });
    if (i % 4 === 3) await new Promise((resolve) => window.setTimeout(resolve, 0));
  }
  return out;
}

async function submitUpload(event, { baselineOnly = false } = {}) {
  if (event && typeof event.preventDefault === "function") event.preventDefault();
  if (state.uploading) return;
  if (state.sourceDirty || state.sourceFlushPromise) {
    const saved = await flushSourceSave();
    if (!saved) {
      setUploadError("当前源码还没有保存成功，请先回到「修订后tex」处理保存问题，再导入新版本。");
      return;
    }
  }
  const isNew = state.uploadMode === "new";
  let original = [];
  let revised = [];
  if (isNew) {
    original = state.selectedOriginalFiles;
    if (!original.length) {
      setUploadError("请先选择原稿所在的文件夹（里面应包含 main.tex）。");
      return;
    }
    if (!hasTexFile(original)) {
      setUploadError("所选的「原稿」里没有 .tex 文件。请选择包含 main.tex 的版本文件夹。");
      return;
    }
    if (!baselineOnly) {
      revised = state.selectedRevisedFiles;
      if (!revised.length) {
        setUploadError("请再选择修改稿所在的文件夹；如果只想先保存原稿，可以点下方「只导入原稿」。");
        return;
      }
      if (!hasTexFile(revised)) {
        setUploadError("所选的「修改稿」里没有 .tex 文件。请选择润色后的版本文件夹，或只选择改过的 main.tex。");
        return;
      }
      if (filesSize(original) + filesSize(revised) > MAX_UPLOAD_BYTES) {
        setUploadError("原稿与修改稿合计超过 200 MB。请只选择论文项目本身，不要带入依赖或数据集目录。");
        return;
      }
    }
  } else {
    revised = state.selectedRevisedFiles;
    if (!revised.length) {
      setUploadError("请先选择本轮修改稿所在的文件夹，或只选择改过的 .tex 文件。");
      return;
    }
    if (filesSize(revised) > MAX_UPLOAD_BYTES) {
      setUploadError("所选文件总大小超过 200 MB。请只选择论文项目本身。");
      return;
    }
  }
  setUploadError("");
  setUploadBusy(true);
  try {
    let payload;
    let endpoint;
    if (isNew) {
      const originalUpload = await encodeSelectedFiles(original);
      if (baselineOnly) {
        payload = { title: $("#projectTitleInput").value.trim(), files: originalUpload };
      } else {
        const revisedUpload = await encodeSelectedFiles(revised);
        payload = {
          title: $("#projectTitleInput").value.trim(),
          files: originalUpload,
          revised_files: revisedUpload,
          revision_label: $("#roundLabelInput").value.trim() || "第 1 轮润色",
          revision_note: $("#roundNoteInput").value.trim(),
        };
      }
      endpoint = "/api/projects";
    } else {
      const revisedUpload = await encodeSelectedFiles(revised);
      payload = {
        label: $("#roundLabelInput").value.trim(),
        note: $("#roundNoteInput").value.trim(),
        files: revisedUpload,
      };
      endpoint = `/api/projects/${encodeURIComponent(state.project.id)}/revisions`;
    }
    const response = await api(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    await refreshState();
    const updated = findProject(response.project.id) || response.project;
    const targetRound = isNew && baselineOnly ? updated.rounds[0] : updated.rounds[updated.rounds.length - 1];
    closeModal("uploadModal");
    state.scope = "previous";
    state.mode = "markup";
    state.focusOnly = false;
    savePrefs();
    await enterSelection(updated, targetRound);
    const count = state.review ? (state.review.changes || []).length : null;
    if (isNew && baselineOnly) {
      toast("原稿已保存。之后点击左侧「添加修改稿」继续。", "success");
    } else if (isNew) {
      toast(count === null ? "已建立原稿与修改稿的对照。" : `已建立对照：识别到 ${count} 处修订。`, "success");
    } else {
      toast(count === null ? "修改稿已添加。" : `已添加「${targetRound.label}」：识别到 ${count} 处修订。`, "success");
    }
  } catch (err) {
    setUploadError(err.message || "导入失败。");
  } finally {
    setUploadBusy(false);
  }
}

/* --------------------------------------------------------------------------
   Export and print
   -------------------------------------------------------------------------- */

async function exportReviewJson() {
  if (!state.review) return;
  if (state.sourceDirty || state.sourceFlushPromise) {
    const saved = await flushSourceSave();
    if (!saved) {
      toast("源码还没有保存成功，暂时不能导出审阅数据。", "error");
      return;
    }
  }
  const payload = {
    app: "TexProof",
    exported_at: new Date().toISOString(),
    ...state.review,
  };
  const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  const safe = (state.project.title || "paper").replace(/[^\w\u4e00-\u9fff-]+/g, "_").slice(0, 50);
  a.href = url;
  a.download = `texproof_${safe}_round${state.round.seq}.json`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 2000);
  closeMenus();
  toast("审阅数据已导出为 JSON。", "success", 3000);
}

async function printReview() {
  closeMenus();
  if (!state.review) return;
  if (state.mode === "source") {
    const saved = await flushSourceSave();
    if (!saved) {
      toast("源码还没有保存成功，暂时不能打印审阅稿。", "error");
      return;
    }
    await setMode("markup");
    if (state.mode === "source") return;
  }
  if (state.tab !== "review") await setTab("review");
  if (state.tab !== "review") return;
  updatePrintHeader();
  await new Promise((resolve) => window.setTimeout(resolve, 180));
  window.print();
}

/* --------------------------------------------------------------------------
   Event wiring
   -------------------------------------------------------------------------- */

function bindEvents() {
  // Modals and drawers.
  document.addEventListener("click", (event) => {
    const closer = event.target.closest("[data-close-modal]");
    if (closer) closeModal(closer.dataset.closeModal);
  });
  $("#projectSwitch").addEventListener("click", openProjectLibrary);
  $$(".project-modal [data-close-modal]").forEach((b) => b.addEventListener("click", () => closeModal("projectModal")));
  $("#newProjectBtn").addEventListener("click", openFolderProjectModal);
  $("#editRoundMetaBtn").addEventListener("click", openRoundMetaModal);
  $("#roundMetaForm").addEventListener("submit", submitRoundMetaForm);
  $("#revertApplyBtn").addEventListener("click", applyRevertSelection);
  $("#projectList").addEventListener("click", (event) => {
    const archiveBtn = event.target.closest("[data-archive-project-id]");
    if (archiveBtn) {
      toggleProjectArchived(
        archiveBtn.dataset.archiveProjectId,
        archiveBtn.dataset.archived === "false",
      );
      return;
    }
    const btn = event.target.closest("[data-project-id]");
    if (!btn) return;
    closeModal("projectModal");
    chooseProject(btn.dataset.projectId);
  });
  $("#importProjectBtn").addEventListener("click", openFolderProjectModal);
  $$("[data-open-new-project]").forEach((b) => b.addEventListener("click", openFolderProjectModal));
  $("#folderProjectForm").addEventListener("submit", submitFolderProject);
  $("#folderRevisionForm").addEventListener("submit", submitFolderRevision);
  $("#folderOriginalSame").addEventListener("change", syncFolderOriginalFields);
  $("#browseProjectFolderBtn").addEventListener("click", () => browseFolderField(
    "folderProjectPath", "browseProjectFolderBtn", "folderProjectError", "选择论文项目文件夹", "",
  ));
  $("#browseOriginalFolderBtn").addEventListener("click", () => browseFolderField(
    "folderOriginalPath", "browseOriginalFolderBtn", "folderProjectError", "选择原稿文件夹",
    $("#folderProjectPath")?.value.trim() || "",
  ));
  $("#browseRevisionFolderBtn").addEventListener("click", () => browseFolderField(
    "folderRevisionPath", "browseRevisionFolderBtn", "folderRevisionError", "选择修改稿文件夹",
    state.project ? state.project.root || "" : "",
  ));
  $("#addRevisionBtn").addEventListener("click", async () => {
    if (state.sourceDirty || state.sourceFlushPromise) {
      const saved = await flushSourceSave();
      if (!saved) {
        toast("当前修改还没有保存成功，请先处理保存问题。", "error");
        return;
      }
    }
    openFolderRevisionModal();
  });
  $("#duplicateRoundBtn").addEventListener("click", duplicateLatestRound);
  $("#deleteLatestCopyBtn").addEventListener("click", deleteLatestWorkingCopy);
  $("#sourceCopyBtn").addEventListener("click", duplicateLatestRound);
  ["#helpBtn", "#helpBtnSide", "#welcomeHelpBtn"].forEach((sel) => $(sel)?.addEventListener("click", openHelp));
  $("#aiSettingsBtn").addEventListener("click", openAISettings);
  $("#aiSettingsForm").addEventListener("submit", saveAISettingsForm);
  $("#aiTestBtn").addEventListener("click", testAISettings);
  $("#aiClearKeyBtn").addEventListener("click", clearAIKey);
  $("#aiCardRefreshBtn").addEventListener("click", refreshAICard);
  $("#aiOfficialPresetBtn").addEventListener("click", () => {
    $("#aiProtocolSelect").value = "anthropic";
    $("#aiBaseUrlInput").value = "https://api.deepseek.com/anthropic";
    $("#aiModelInput").value = "deepseek-flash";
    $("#aiEffortSelect").value = "high";
    syncAIEffortUI();
    aiSetSettingsStatus("已填入 DeepSeek 官方预设。请填写 API Key，再点「测试连接」或「保存设置」。", "is-busy");
    $("#aiApiKeyInput").focus();
  });
  $("#aiLocalPresetBtn").addEventListener("click", () => {
    $("#aiProtocolSelect").value = "openai";
    $("#aiBaseUrlInput").value = "http://127.0.0.1:11434/v1";
    $("#aiEffortSelect").value = "";
    syncAIEffortUI();
    aiSetSettingsStatus("已填入本机兼容接口地址。请按你的服务修改模型名，并填写它要求的 API Key（没有限制时填任意占位文本也可）。", "is-busy");
    $("#aiModelInput").focus();
  });
  $("#aiProtocolSelect").addEventListener("change", syncAIEffortUI);
  $$("#aiDrawerLayer [data-ai-close]").forEach((b) => b.addEventListener("click", closeAiUI));
  $$("[data-close-modal='helpModal']").forEach((b) => b.addEventListener("click", () => closeModal("helpModal")));
  $$("[data-close-modal='assetModal']").forEach((b) => b.addEventListener("click", () => closeModal("assetModal")));
  $$("[data-close-modal='uploadModal']").forEach((b) => b.addEventListener("click", () => closeModal("uploadModal")));
  $("#openRailBtn").addEventListener("click", () => toggleRail(true));
  $$("[data-close-rail]").forEach((b) => b.addEventListener("click", () => toggleRail(false)));
  $("#openRightBtn").addEventListener("click", () => toggleRight(true));
  $$("[data-close-right]").forEach((b) => b.addEventListener("click", () => toggleRight(false)));
  $("#railBackdrop").addEventListener("click", () => toggleRail(false));
  $("#rightBackdrop").addEventListener("click", () => toggleRight(false));

  // Topbar and mode controls.
  $$(".view-tab").forEach((b) => b.addEventListener("click", () => setTab(b.dataset.tab)));
  $$(".scope-switch button").forEach((b) => b.addEventListener("click", () => setScope(b.dataset.scope)));
  $("#scopeVersionSelect").addEventListener("change", async (event) => {
    const scope = event.target.value;
    if (!scope) { renderScopeVersionSelect(); return; }
    await setScope(scope);
  });
  $$(".display-switch button").forEach((b) => b.addEventListener("click", () => setMode(b.dataset.mode)));
  $("#focusToggle").addEventListener("change", (event) => setFocusOnly(event.target.checked));
  $("#prevChangeBtn").addEventListener("click", () => goRelativeChange(-1));
  $("#nextChangeBtn").addEventListener("click", () => goRelativeChange(1));
  $(".right-tabs").addEventListener("click", (event) => {
    const b = event.target.closest("[data-right-tab]");
    if (b) setRightTab(b.dataset.rightTab);
  });
  $$(".proof-variant-switch button").forEach((b) => b.addEventListener("click", () => selectProofKind(b.dataset.proofKind)));
  $("#paper").addEventListener("click", handlePaperClick);
  $("#paper").addEventListener("pointerdown", onPaperPointerDown);
  $("#paper").addEventListener("pointerup", onPaperPointerUp);
  document.addEventListener("pointerdown", (event) => {
    if (aiMenuState && !event.target.closest("#aiContextMenu")) closeAiMenu();
  }, true);
  $("#sourceTextarea").addEventListener("input", onSourceInput);
  $("#sourceTextarea").addEventListener("scroll", (event) => {
    const lines = document.getElementById("sourceLineNumbers");
    if (lines) lines.scrollTop = event.target.scrollTop;
  }, { passive: true });
  $("#saveSourceBtn").addEventListener("click", saveSourceByButton);
  $("#stageScroll").addEventListener("scroll", () => {
    if (state.tab === "review") toggleRight(false);
    closeAiMenu();
  }, { passive: true });

  // Export + print.
  $("#exportBtn").addEventListener("click", (event) => {
    event.stopPropagation();
    const menu = $("#exportMenu");
    const willOpen = menu.hidden;
    menu.hidden = !willOpen;
    $("#exportBtn").setAttribute("aria-expanded", willOpen ? "true" : "false");
  });
  $("#exportMenu").addEventListener("click", (event) => {
    if (event.target.closest("a,button")) closeMenus();
  });
  document.addEventListener("click", (event) => {
    if (!event.target.closest(".menu-wrap")) closeMenus();
  });
  $("#exportJsonBtn").addEventListener("click", exportReviewJson);
  $("#exportPrintBtn").addEventListener("click", printReview);
  $("#printBtn").addEventListener("click", printReview);
  for (const link of [$("#exportTexLink"), $("#exportZipLink")]) {
    link.addEventListener("click", async (event) => {
      if (!state.sourceDirty && !state.sourceFlushPromise) return;
      event.preventDefault();
      const saved = await flushSourceSave();
      if (!saved) {
        toast("源码还没有保存成功，暂时不能导出这一版。", "error");
        return;
      }
      window.location.href = link.href;
    });
  }

  // Upload form.
  const pickerBindings = [
    ["originalFolderBtn", "originalFolderInput", true, "original"],
    ["originalFilesBtn", "originalFilesInput", false, "original"],
    ["revisedFolderBtn", "revisedFolderInput", true, "revised"],
    ["revisedFilesBtn", "revisedFilesInput", false, "revised"],
  ];
  for (const [buttonId, inputId, fromFolder, kind] of pickerBindings) {
    document.getElementById(buttonId).addEventListener("click", () => {
      const input = document.getElementById(inputId);
      input.value = "";
      input.click();
    });
    document.getElementById(inputId).addEventListener("change", (event) => {
      acceptPickedFiles(kind, filesFromPicker(event.target.files, fromFolder));
    });
  }
  $("#originalClearBtn").addEventListener("click", () => resetPairSelection("original"));
  $("#revisedClearBtn").addEventListener("click", () => resetPairSelection("revised"));
  $("#pickFolderBtn").addEventListener("click", () => { $("#folderInput").value = ""; $("#folderInput").click(); });
  $("#pickFilesBtn").addEventListener("click", () => { $("#filesInput").value = ""; $("#filesInput").click(); });
  $("#folderInput").addEventListener("change", (event) => {
    acceptPickedFiles("revised", filesFromPicker(event.target.files, true));
  });
  $("#filesInput").addEventListener("change", (event) => {
    acceptPickedFiles("revised", filesFromPicker(event.target.files, false));
  });
  $("#clearPickBtn").addEventListener("click", resetPickSelection);
  $("#baselineOnlyBtn").addEventListener("click", () => submitUpload(null, { baselineOnly: true }));
  $("#uploadForm").addEventListener("submit", (event) => submitUpload(event));

  // Lightbox.
  $(".lightbox-close").addEventListener("click", closeLightbox);
  $("#lightbox").addEventListener("click", (event) => { if (event.target === $("#lightbox")) closeLightbox(); });

  // Keyboard.
  document.addEventListener("keydown", onGlobalKeydown);
  window.addEventListener("beforeprint", updatePrintHeader);
  window.addEventListener("beforeunload", (event) => {
    if (state.sourceDirty || state.sourceSaving) {
      event.preventDefault();
      event.returnValue = "";
    }
  });
  window.addEventListener("resize", () => {
    if (window.innerWidth > 880) toggleRail(false);
    if (window.innerWidth > 1120) toggleRight(false);
    closeAiMenu();
    if (state.mode === "source") scheduleSourceLineNumbers($("#sourceTextarea"), $("#sourceLineNumbers"));
  });
}

function validateFileSet(files, label) {
  if (!files.length) return `所选「${label}」文件夹里没有可用的论文文件（已忽略隐藏目录与编译缓存）。`;
  if (files.length > 5000) {
    return "选择的文件超过 5000 个。请只选择这篇论文本身的文件夹，避免把整个磁盘或依赖目录带进来。";
  }
  if (filesSize(files) > MAX_UPLOAD_BYTES) {
    return "所选文件总大小超过 200 MB。请只选择论文项目目录。";
  }
  return "";
}

function acceptPickedFiles(kind, files) {
  const label = kind === "original" ? "原稿" : "修改稿";
  let failure = validateFileSet(files, label);
  if (!failure && state.uploadMode === "new") {
    const other = kind === "original" ? state.selectedRevisedFiles : state.selectedOriginalFiles;
    if (filesSize(files) + filesSize(other) > MAX_UPLOAD_BYTES) {
      failure = "原稿与修改稿合计超过 200 MB。请只选择论文项目本身，不要带入依赖或数据集目录。";
    }
  }
  if (failure) {
    files = [];
    setUploadError(failure);
  } else {
    setUploadError("");
  }
  if (kind === "original") state.selectedOriginalFiles = files;
  else state.selectedRevisedFiles = files;
  if (state.uploadMode === "new") {
    updatePairUI();
    if (!failure && files.length && !hasTexFile(files)) {
      setUploadError(`所选「${label}」里没有 .tex 文件。请选择包含 main.tex 的稿件文件夹。`);
    }
  } else {
    updatePickUI();
  }
}

function buildProjectCard(p, { archived = false } = {}) {
  const active = state.project && state.project.id === p.id;
  const card = el("article", "project-item" + (active ? " is-active" : "") + (archived ? " is-archived" : ""));
  const open = el("button", "project-open");
  open.type = "button";
  open.dataset.projectId = p.id;
  const badges = el("div", "project-badges");
  if (active) badges.appendChild(el("span", "project-badge", "当前"));
  if (archived) badges.appendChild(el("span", "project-badge archived", "已归档"));
  if (p.is_demo) badges.appendChild(el("span", "project-badge demo", "内置样例"));
  badges.appendChild(el("span", "project-badge", p.rounds.length + " 个版本"));
  open.appendChild(badges);
  open.appendChild(el("h3", "", p.title));
  const pathLine = el("p", "project-path", p.root ? `项目文件夹 ${p.root}` : `主文件 ${p.main_file}`);
  pathLine.title = p.root || p.main_file;
  open.appendChild(pathLine);
  if (p.root && p.original_folder && !p.original_is_project && p.original_folder !== p.root) {
    const originalLine = el("p", "project-path", `原稿文件夹 ${p.original_folder}`);
    originalLine.title = p.original_folder;
    open.appendChild(originalLine);
  }
  open.appendChild(el("p", "", `最近更新 ${fmtDate(p.updated_at, true)} · 主文件 ${p.main_file}`));
  const foot = el("div", "project-item-foot");
  foot.append(el("span", "", p.rounds[p.rounds.length - 1]?.label || "原稿"), el("span", "", "打开 →"));
  open.appendChild(foot);
  card.appendChild(open);
  const actions = el("div", "project-item-actions");
  const archiveBtn = el("button", "project-archive-btn", archived ? "取消归档" : "归档");
  archiveBtn.type = "button";
  archiveBtn.dataset.archiveProjectId = p.id;
  archiveBtn.dataset.archived = archived ? "true" : "false";
  archiveBtn.title = archived ? "恢复为进行中的论文" : "从进行中列表隐藏（保留所有版本和快照）";
  actions.appendChild(archiveBtn);
  card.appendChild(actions);
  return card;
}

async function toggleProjectArchived(pid, archived) {
  const project = findProject(pid);
  if (!project) return;
  const wasCurrent = Boolean(state.project && state.project.id === pid);
  if (archived && wasCurrent) {
    if (state.sourceDirty || state.sourceFlushPromise) {
      const saved = await flushSourceSave();
      if (!saved) {
        toast("当前修改还没有保存成功，请先处理保存问题再归档。", "error");
        return;
      }
    }
    const ok = window.confirm(`归档当前论文「${project.title}」？\n\n归档后它会从进行中的项目列表隐藏，但版本、快照和会话都会保留，可在项目库下方展开「已归档的论文」恢复。`);
    if (!ok) return;
  }
  try {
    await api(`/api/projects/${encodeURIComponent(pid)}/archive`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ archived }),
    });
    await refreshState();
    toast(archived ? `已归档「${project.title}」。` : `已取消归档「${project.title}」。`, "success", 3400);
    if (archived && wasCurrent) {
      const next = state.projects.find((p) => !p.archived);
      if (next) await chooseProject(next.id);
      else { showNoProject(); renderProjectList(); }
    } else if (document.querySelector("#projectModal:not([hidden])")) {
      renderProjectList();
    }
  } catch (err) {
    toast("更新归档状态失败：" + (err.message || "未知错误"), "error", 5000);
  }
}

function renderProjectList() {
  const box = $("#projectList");
  box.replaceChildren();
  if (!state.projects.length) {
    box.appendChild(el("div", "project-empty", "论文库还是空的。选择一个论文文件夹，开始第一段修订时间线。"));
    return;
  }
  const activeProjects = state.projects.filter((p) => !p.archived);
  const archivedProjects = state.projects.filter((p) => p.archived);
  if (activeProjects.length) {
    activeProjects.forEach((p) => box.appendChild(buildProjectCard(p)));
  } else {
    box.appendChild(el("div", "project-empty", "没有进行中的论文。可以到下方「已归档的论文」里恢复，或新建项目文件夹。"));
  }
  if (archivedProjects.length) {
    const details = el("details", "project-archive-details");
    details.appendChild(el("summary", "", `已归档的论文（${archivedProjects.length}）`));
    const grid = el("div", "project-list project-archive-list");
    archivedProjects.forEach((p) => grid.appendChild(buildProjectCard(p, { archived: true })));
    details.appendChild(grid);
    box.appendChild(details);
  }
}

function onGlobalKeydown(event) {
  if (event.key === "Escape") {
    if (!$("#lightbox").hidden) { closeLightbox(); return; }
    const modal = visibleModal();
    if (modal) { closeModal(modal.id); return; }
    if (!$("#aiContextMenu").hidden) { closeAiMenu(); return; }
    if (!$("#aiDrawerLayer").hidden) { closeAiDrawer(); return; }
    if (!$("#exportMenu").hidden) { closeMenus(); return; }
    if (document.body.classList.contains("right-open")) { toggleRight(false); return; }
    if (document.body.classList.contains("rail-open")) { toggleRail(false); return; }
    return;
  }
  if (!$("#aiDrawerLayer").hidden) return;
  if (event.key === "?" && !isTypingTarget(event.target)) {
    if (!visibleModal()) { event.preventDefault(); openHelp(); }
    return;
  }
  if (
    !visibleModal()
    && (event.ctrlKey || event.metaKey)
    && event.key.toLowerCase() === "s"
    && state.mode === "source"
    && state.sourceEditable
  ) {
    event.preventDefault();
    flushSourceSave().then((ok) => {
      if (ok) toast("已保存到这一轮的 main.tex。", "success", 2600);
    });
    return;
  }
  if (visibleModal() || isTypingTarget(event.target) || event.ctrlKey || event.metaKey || event.altKey) return;
  const key = event.key.toLowerCase();
  if (key === "j") { event.preventDefault(); goRelativeChange(1); return; }
  if (key === "k") { event.preventDefault(); goRelativeChange(-1); return; }
  if (key === "f" && state.mode !== "source" && state.review && state.review.changes.length) {
    event.preventDefault();
    setFocusOnly(!state.focusOnly);
  }
}

// Start the app.
init();
