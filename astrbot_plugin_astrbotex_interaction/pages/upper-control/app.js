/**
 * B08 — AEB upper-control plugin page.
 *
 * Runs inside the Host's restricted plugin iframe.  Everything goes through
 * `window.AstrBotPluginPage`: the page never reads parent cookies or tokens and
 * never talks to ZeroMQ itself.
 *
 * Response contract (C03): the bridge resolves with the business object and
 * rejects with `Error(message)` only.  HTTP status and `data` are dropped, so
 * every rejection carries a stable `[UPPER:<code>]` prefix that is parsed here.
 */

import { duplexPanel } from "./duplex.js";

const bridge = window.AstrBotPluginPage;

const ENDPOINT = {
  settings: "upper/settings",
  settingsSave: "upper/settings/save",
  routingTest: "upper/routing/test",
  actions: "upper/actions",
  actionsSave: "upper/actions/save",
  actionsSync: "upper/actions/sync",
  prompts: "upper/prompts",
  promptsSave: "upper/prompts/save",
  plans: "upper/plans",
  planGet: "upper/plans/get",
};

const PROMPT_KINDS = ["routing", "planning"];

const PANEL_META = {
  overview: ["工作概览", "连接状态、编排配置与最近的本地计划。", "概览"],
  actions: ["动作目录", "维护动作说明、参数与技能，为模型编排提供清晰的能力目录。", "动作目录"],
  prompts: ["提示词规范", "直接查看与编辑生效全文，路由和编排规范分别保存。", "提示词规范"],
  settings: ["连接设置", "配置副脑接口、管理上位编排和 EX 控制通道。", "连接设置"],
  duplex: ["双工语音", "管理实时模型、会话权限与 EX 音频连接。", "双工语音"],
  records: ["计划记录", "查看本地计划、已发前缀、未发后缀与真实投递状态。", "计划记录"],
};

const LEVELS = ["primitive", "basic", "skill"];

const PHASE_LABEL = {
  unsent: "未发送",
  sending: "投递中",
  received: "已接收",
  injected: "已注入",
  rejected: "拒绝",
  unknown: "未知",
};

const PHASE_STATE = {
  unsent: "",
  sending: "warn",
  received: "warn",
  injected: "ok",
  rejected: "bad",
  unknown: "warn",
};

const ROUTE_LABEL = {
  speech_only: "只说话",
  action_only: "只执行",
  speech_and_action: "说话并执行",
};

/** Every rejection is shown with the same wording, keyed by the stable code. */
const ERROR_TEXT = {
  revision_conflict: "内容已被其他页面更新。请重新载入后再改，或先复制你的草稿。",
  invalid_request: "提交内容不符合要求，请检查标红的字段。",
  field_not_allowed: "提交里包含不允许的字段，请移除后重试。",
  path_not_allowed: "不接受文件路径。这里只填写动作 ID 或文本内容。",
  cursor_invalid: "分页游标无效，已停在第一页。",
  not_found: "找不到该条目，可能已被删除。",
  dependency_unavailable: "后端依赖暂未就绪。稍后重试，输入不会丢失。",
  internal_error: "服务端处理失败。输入已保留，可稍后重试。",
  unknown: "请求失败。输入已保留，可稍后重试。",
};

const state = {
  context: null,
  tab: "overview",
  settings: null,
  actions: { records: [], revision: 0, catalogVersion: "", ex: null },
  prompts: null,
  plans: { items: [], nextCursor: null },
  filter: { text: "" },
  draft: null,
  draftBase: null,
  selectedPlanId: null,
  busy: { saveAction: false, saveSettings: false, savePrompt: {} },
  loaded: { actions: false, prompts: false, plans: false },
};

/* ─────────────────────────────── helpers ─────────────────────────────── */

const $ = (id) => document.getElementById(id);
const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

function setText(node, value) {
  if (!node) return;
  node.textContent = value === null || value === undefined ? "" : String(value);
}

function clone(value) {
  return value === null || value === undefined ? value : JSON.parse(JSON.stringify(value));
}

function sameJson(a, b) {
  return JSON.stringify(a) === JSON.stringify(b);
}

function t(key, fallback) {
  if (bridge && typeof bridge.t === "function") {
    try {
      return bridge.t(key, fallback);
    } catch {
      return fallback;
    }
  }
  return fallback;
}

function applyI18n() {
  $$("[data-i18n]").forEach((node) => {
    const key = node.dataset.i18n;
    const fallback = node.textContent.trim();
    setText(node, t(key, fallback));
  });
  renderWorkspaceHeading();
}

function renderWorkspaceHeading() {
  const [title, description, breadcrumb] = PANEL_META[state.tab];
  setText($("page-title"), title);
  setText($("page-description"), description);
  setText($("breadcrumb-current"), breadcrumb);
  document.title = `${breadcrumb} · AEB 控制台`;
}

let toastTimer = null;
function toast(message, tone) {
  const node = $("toast");
  setText(node, message);
  node.dataset.tone = tone || "";
  node.hidden = false;
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => {
    node.hidden = true;
  }, 3600);
}

/** Banner with up to two recovery actions.  `null` hides a button. */
function showBanner({ text, tone, primary, secondary }) {
  const banner = $("banner");
  setText($("banner-text"), text);
  banner.dataset.tone = tone || "";
  banner.hidden = false;

  const primaryBtn = $("banner-primary");
  const secondaryBtn = $("banner-secondary");
  bindBannerButton(primaryBtn, primary);
  bindBannerButton(secondaryBtn, secondary);
}

function bindBannerButton(button, spec) {
  button.hidden = !spec;
  button.onclick = null;
  if (!spec) return;
  setText(button, spec.label);
  button.onclick = () => {
    hideBanner();
    spec.run();
  };
}

function hideBanner() {
  $("banner").hidden = true;
}

function setFieldError(fieldId, errorId, message) {
  const field = $(fieldId);
  const error = $(errorId);
  if (field) {
    if (message) {
      field.setAttribute("aria-invalid", "true");
    } else {
      field.removeAttribute("aria-invalid");
    }
  }
  if (error) {
    setText(error, message || "");
    error.hidden = !message;
  }
}

function setSaveState(node, message, tone) {
  setText(node, message || "");
  node.dataset.tone = tone || "";
}

/* ─────────────────────────────── api adapter ─────────────────────────── */

function parseRejection(error) {
  const raw = error && typeof error.message === "string" ? error.message : "";
  const match = raw.match(/\[UPPER:([a-z_]+)\]/);
  const code = match ? match[1] : "unknown";
  const detail = match ? raw.slice(match.index + match[0].length).trim() : raw;
  return {
    code,
    message: ERROR_TEXT[code] || ERROR_TEXT.unknown,
    detail,
  };
}

async function apiGet(endpoint, params) {
  try {
    const data = await bridge.apiGet(endpoint, params || {});
    return { ok: true, data };
  } catch (error) {
    return { ok: false, error: parseRejection(error) };
  }
}

async function apiPost(endpoint, body) {
  try {
    const data = await bridge.apiPost(endpoint, body || {});
    return { ok: true, data };
  } catch (error) {
    return { ok: false, error: parseRejection(error) };
  }
}

/** One place that decides how a failed call is surfaced. */
function reportFailure(error, { onConflict, onReload } = {}) {
  if (error.code === "revision_conflict") {
    showBanner({
      text: `${error.message}${error.detail ? `（${error.detail}）` : ""}`,
      tone: "warn",
      primary: onReload ? { label: "重新载入", run: onReload } : null,
      secondary: onConflict ? { label: "复制草稿", run: onConflict } : null,
    });
    return;
  }
  showBanner({
    text: `${error.message}${error.detail ? `（${error.detail}）` : ""}`,
    tone: error.code === "dependency_unavailable" ? "warn" : "",
    primary: { label: "刷新", run: () => refreshAll() },
    secondary: null,
  });
}

async function copyToClipboard(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast("草稿已复制到剪贴板。", "ok");
  } catch {
    showBanner({
      text: "浏览器拒绝了剪贴板访问。请手动选中下方内容后复制。",
      tone: "warn",
      primary: null,
      secondary: null,
    });
    $("banner-text").appendChild(document.createElement("br"));
    const pre = document.createElement("pre");
    pre.className = "preview";
    pre.textContent = text;
    $("banner-text").appendChild(pre);
  }
}

/* ─────────────────────────────── confirm dialog ──────────────────────── */

let dialogResolve = null;

function askConfirm({ title, body, okText, danger = false }) {
  const dialog = $("confirm-dialog");
  if (dialog.open) dialog.close("cancel");
  setText($("confirm-title"), title);
  setText($("confirm-body"), body);
  setText($("confirm-ok"), okText || "继续");
  $("confirm-ok").className = danger ? "btn btn-danger" : "btn btn-primary";
  $("confirm-cancel").textContent = "取消";

  return new Promise((resolve) => {
    dialogResolve = resolve;
    dialog.showModal();
  });
}

function wireConfirmDialog() {
  const dialog = $("confirm-dialog");
  dialog.addEventListener("close", () => {
    const resolve = dialogResolve;
    dialogResolve = null;
    if (resolve) resolve(dialog.returnValue === "ok");
  });
}

/* ─────────────────────────────── status chips ────────────────────────── */

function renderStatus() {
  const runtime = state.settings && state.settings.runtime ? state.settings.runtime : null;
  const controlChip = $("status-control");
  const controlText = $("status-control-text");

  if (!runtime || runtime.control_state === "unavailable") {
    controlChip.dataset.state = "unknown";
    setText(controlText, "通道未装配");
  } else if (runtime.control_state === "running") {
    controlChip.dataset.state = "ok";
    setText(
      controlText,
      runtime.input_ready ? "通道运行中 · 可接收" : "通道运行中 · 输入未就绪",
    );
  } else if (runtime.control_state === "stopped") {
    controlChip.dataset.state = "warn";
    setText(controlText, "通道已停止");
  } else {
    controlChip.dataset.state = "bad";
    setText(controlText, "通道异常");
  }

  const exChip = $("status-ex");
  const exLabel = state.tab === "duplex" ? "EX 目录" : "EX";
  const ex = state.actions.ex;
  if (!ex || ex.state === "unknown") {
    exChip.dataset.state = "unknown";
    setText($("status-ex-text"), exLabel + " 未知");
  } else if (ex.state === "online") {
    exChip.dataset.state = "ok";
    setText($("status-ex-text"), exLabel + " 在线");
  } else {
    exChip.dataset.state = "warn";
    setText($("status-ex-text"), exLabel + " 离线");
  }

  setText(
    $("status-revision"),
    state.settings ? `rev ${state.settings.revision}` : "rev —",
  );
  renderOverview();
}

function renderOverview() {
  const records = state.actions.records;
  setText($("overview-actions-value"), state.loaded.actions ? records.length : "—");
  setText($("overview-actions-note"), state.loaded.actions
    ? `${records.filter((record) => record.enabled !== false).length} 项已在目录中启用`
    : "目录数据暂不可用");
  setText($("nav-action-count"), state.loaded.actions ? records.length : "—");
  setText($("overview-prompts-value"), state.loaded.prompts
    ? PROMPT_KINDS.filter((kind) => state.prompts?.prompts[kind]).length : "—");
  setText($("overview-records-value"), state.loaded.plans ? state.plans.items.length : "—");
  setText($("overview-records-note"), state.plans.nextCursor ? "已载入部分，更多请查看计划记录" : "当前载入的本地计划");
  const settings = state.settings?.settings;
  setText($("overview-upper-value"), settings ? settings.upper_enabled ? "已启用" : "未启用" : "未知");
  setText($("overview-robot"), settings?.robot_id || "尚未配置");
  setText($("overview-peer"), settings?.control_peer_id || "尚未配置");
  ["channel", "ex"].forEach((name) => {
    const chip = $(name === "channel" ? "status-control" : "status-ex");
    const text = $(name === "channel" ? "status-control-text" : "status-ex-text");
    const badge = $(`overview-${name}-status`);
    badge.dataset.state = chip.dataset.state;
    setText(badge, text.textContent);
  });

  const recent = $("overview-recent");
  recent.replaceChildren();
  const plans = state.loaded.plans ? state.plans.items.slice(0, 3) : [];
  $("overview-recent-empty").hidden = plans.length > 0;
  setText($("overview-recent-empty"), state.loaded.plans ? "还没有本地计划记录。" : "计划数据暂不可用。");
  plans.forEach((plan) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "recent-plan";
    const text = document.createElement("div");
    const title = document.createElement("strong");
    const detail = document.createElement("small");
    setText(title, plan.plan_id);
    setText(detail, `${ROUTE_LABEL[plan.route] || plan.route || "—"} · ${plan.segment_total} 段 · 未发送 ${plan.pending_suffix}`);
    text.append(title, detail);
    const badge = document.createElement("span");
    badge.className = "badge";
    phaseBadge(badge, plan.delivery_phase);
    button.append(text, badge);
    button.addEventListener("click", async () => {
      if (await switchTab("records")) await loadPlanDetail(plan.plan_id);
    });
    recent.appendChild(button);
  });
}

/* ─────────────────────────────── actions ─────────────────────────────── */

function visibleRecords() {
  const text = state.filter.text.trim().toLowerCase();
  return state.actions.records.filter((record) => {
    if (!text) return true;
    return [record.name, record.description, record.action_id, record.action_ref]
      .filter(Boolean)
      .some((value) => String(value).toLowerCase().includes(text));
  });
}

function renderActionList() {
  const list = $("action-list");
  const rows = visibleRecords();
  list.textContent = "";
  const template = $("action-item-template");
  setText($("action-count"), `${rows.length} 项`);

  rows.forEach((record) => {
    const item = template.content.firstElementChild.cloneNode(true);
    const button = item.querySelector(".action-item-button");
    item.dataset.enabled = String(record.enabled !== false);
    setText(item.querySelector(".action-item-name"), record.name || "(未命名)");
    setText(item.querySelector(".action-item-description"), record.description || "尚未填写动作说明");
    setText(item.querySelector(".action-item-level"), { primitive: "原子", basic: "基础", skill: "技能" }[record.level] || record.level);
    const meta = record.action_id ? `${record.level} · ${record.action_id}` : record.level;
    setText(item.querySelector(".action-item-meta"), meta);
    const active = state.draft?.action_ref === record.action_ref;
    if (active) button.setAttribute("aria-current", "true");
    button.addEventListener("click", () => selectRecord(record.action_ref));
    list.appendChild(item);
  });

  $("action-empty").hidden = rows.length > 0;
  if (!rows.length) {
    setText(
      $("action-empty"),
      state.actions.records.length ? "没有匹配的条目。" : "暂无动作。点击「从 EX 获取」同步注册目录。",
    );
  }
}

function actionDirty() {
  if (!state.draft || !state.draftBase) return false;
  return !sameJson(state.draft, state.draftBase);
}

async function guardDraft() {
  if (!actionDirty()) return true;
  const proceed = await askConfirm({
    title: "有未保存的改动",
    body: "当前条目的改动还没有保存。离开会丢弃这些改动。",
    okText: "丢弃并离开",
    danger: true,
  });
  if (proceed) {
    state.draft = null;
    state.draftBase = null;
    renderEditor();
  }
  return proceed;
}

async function selectRecord(actionRef) {
  if (state.busy.syncActions) return;
  if (!(await guardDraft())) return;
  const record = state.actions.records.find((item) => item.action_ref === actionRef);
  if (!record) return;
  state.draft = clone(record);
  state.draftBase = clone(record);
  renderActionList();
  renderEditor();
}

async function syncActions() {
  if (state.busy.syncActions || state.busy.saveAction || !state.loaded.actions) return;
  if (!(await guardDraft())) return;
  if (state.busy.syncActions || state.busy.saveAction) return;
  state.busy.syncActions = true;
  const button = $("btn-sync-actions");
  const form = $("action-form");
  button.disabled = true;
  form.inert = true;
  setText(button, "获取中…");
  let result;
  try {
    result = await apiPost(ENDPOINT.actionsSync, { expected_revision: state.actions.revision });
  } finally {
    state.busy.syncActions = false;
    button.disabled = false;
    form.inert = false;
    setText(button, "从 EX 获取");
  }
  if (!result.ok) {
    reportFailure(result.error, { onReload: () => refreshAll() });
    return;
  }
  const selected = state.draft?.action_ref;
  applyActionList(result.data);
  const record = state.actions.records.find((row) => row.action_ref === selected);
  state.draft = record ? clone(record) : null;
  state.draftBase = record ? clone(record) : null;
  renderActionList();
  renderEditor();
  const { added, removed } = result.data.sync;
  toast(`已同步 ${state.actions.records.length} 项 · 新增 ${added} · 移除 ${removed}`, "ok");
}

function renderEditor() {
  const form = $("action-form");
  const empty = $("editor-empty");
  if (!state.draft) {
    form.hidden = true;
    empty.hidden = false;
    return;
  }
  empty.hidden = true;
  form.hidden = false;

  const draft = state.draft;
  setText($("editor-title"), "动作详情");
  setText($("action-ref-badge"), `rev ${draft.revision}`);

  const ex = state.actions.ex;
  const badge = $("action-ex-badge");
  const online = ex?.state === "online";
  badge.dataset.state = !online ? "unknown" : draft.ex_available === false ? "warn" : "ok";
  setText(badge, !online ? "EX 未连接 · 上次同步" : draft.ex_available === false ? "上次同步 · 暂不可用" : "已从 EX 同步");

  $("field-name").value = draft.name || "";
  $("field-action-id").value = draft.action_id || "";
  $("field-description").value = draft.description || "";
  $("field-stages").value = (draft.usage_stages || []).join(", ");
  $("field-skill").value = draft.skill_markdown || "";
  $("field-enabled").checked = draft.enabled !== false;

  renderParamRows();
  hideSkillPreview();
  setSaveState($("save-state"), "");
  clearActionErrors();
}

function renderParamRows() {
  const body = $("param-rows");
  body.textContent = "";
  const params = state.draft && Array.isArray(state.draft.parameters) ? state.draft.parameters : [];
  if (!params.length) {
    const row = document.createElement("tr");
    const cell = document.createElement("td");
    cell.colSpan = 5;
    cell.className = "hint";
    setText(cell, "还没有参数说明。");
    row.appendChild(cell);
    body.appendChild(row);
    return;
  }
  params.forEach((param, index) => body.appendChild(buildParamRow(param, index)));
}

function buildParamRow(param, index) {
  const row = $("param-row-template").content.firstElementChild.cloneNode(true);
  row.dataset.index = String(index);
  row.querySelector('[data-role="param-name"]').value = param.name || "";
  row.querySelector('[data-role="param-description"]').value = param.description || "";
  row.querySelector('[data-role="param-unit"]').value = param.unit || "";
  row.querySelector('[data-role="param-required"]').checked = param.required === true;

  const labelIndex = ` ${index + 1}`;
  row.querySelectorAll(".sr-only").forEach((label) => {
    setText(label, label.textContent + labelIndex);
  });
  row
    .querySelector('[data-role="param-remove"]')
    .addEventListener("click", () => removeParam(index));
  return row;
}

function collectParams() {
  const rows = $$("#param-rows .param-row");
  return rows.map((row) => ({
    name: row.querySelector('[data-role="param-name"]').value.trim(),
    description: row.querySelector('[data-role="param-description"]').value.trim(),
    unit: row.querySelector('[data-role="param-unit"]').value.trim(),
    required: row.querySelector('[data-role="param-required"]').checked,
  }));
}

function syncDraftFromForm() {
  if (!state.draft) return;
  const draft = state.draft;
  draft.name = $("field-name").value.trim();
  draft.description = $("field-description").value;
  draft.usage_stages = $("field-stages")
    .value.split(",")
    .map((item) => item.trim())
    .filter(Boolean);
  draft.skill_markdown = $("field-skill").value;
  draft.enabled = $("field-enabled").checked;
  draft.parameters = collectParams().filter((param) => param.name || param.description);
}

function clearActionErrors() {
  ["name", "description"].forEach((name) => {
    setFieldError(`field-${name}`, `error-${name}`, "");
  });
}

function validateDraft() {
  clearActionErrors();
  const draft = state.draft;
  let firstInvalid = null;
  const fail = (field, errorField, message) => {
    setFieldError(field, errorField, message);
    if (!firstInvalid) firstInvalid = $(field);
  };

  if (!draft.name) {
    fail("field-name", "error-name", "请填写名称，便于在目录里识别这个动作。");
  }
  if (firstInvalid) firstInvalid.focus();
  return !firstInvalid;
}

async function saveAction() {
  if (state.busy.saveAction || state.busy.syncActions) return;
  syncDraftFromForm();
  if (!validateDraft()) {
    setSaveState($("save-state"), "请先修正标红的字段。", "bad");
    return;
  }

  state.busy.saveAction = true;
  const button = $("btn-save-action");
  button.disabled = true;
  setText(button, "保存中…");
  setSaveState($("save-state"), "");

  const record = clone(state.draft);
  delete record.ex_available;
  const result = await apiPost(ENDPOINT.actionsSave, {
    record,
    expected_revision: state.actions.revision,
  });

  state.busy.saveAction = false;
  button.disabled = false;
  setText(button, "保存");

  if (!result.ok) {
    setSaveState($("save-state"), "保存失败，草稿已保留。", "bad");
    reportFailure(result.error, {
      onConflict: () => copyToClipboard(JSON.stringify(state.draft, null, 2)),
      onReload: async () => {
        state.draft = null;
        state.draftBase = null;
        await loadActions();
        renderEditor();
      },
    });
    return;
  }

  state.actions.revision = result.data.revision;
  const actionRef = result.data.action_ref;
  await loadActions();
  const saved = state.actions.records.find((item) => item.action_ref === actionRef);
  if (saved) {
    state.draft = clone(saved);
    state.draftBase = clone(saved);
  } else {
    state.draft = null;
    state.draftBase = null;
  }
  renderActionList();
  renderEditor();
  setSaveState($("save-state"), `已保存 · rev ${result.data.revision}`, "ok");
  renderStatus();
  toast("动作已保存。", "ok");
}

function hideSkillPreview() {
  $("preview-skill").hidden = true;
  $("btn-preview-skill").setAttribute("aria-expanded", "false");
}

function toggleSkillPreview() {
  const preview = $("preview-skill");
  const button = $("btn-preview-skill");
  const next = preview.hidden;
  preview.hidden = !next;
  button.setAttribute("aria-expanded", String(next));
  if (next) {
    const text = $("field-skill").value;
    preview.textContent = text || "（空）";
  }
}

/* ─────────────────────────────── prompts ─────────────────────────────── */

function promptEditorContent(info) {
  return info ? info.effective_content ?? info.content ?? "" : "";
}

function promptDirty(kind) {
  if (!state.prompts) return false;
  const loaded = state.prompts.prompts[kind];
  if (!loaded) return false;
  return $(`prompt-${kind}`).value !== promptEditorContent(loaded);
}

function anyPromptDirty() {
  return PROMPT_KINDS.some((kind) => promptDirty(kind));
}

function renderPrompts() {
  if (!state.prompts) return;
  PROMPT_KINDS.forEach((kind) => {
    const info = state.prompts.prompts[kind];
    const card = document.querySelector(`.card[data-kind="${kind}"]`);
    if (!card || !info) return;
    $(`prompt-${kind}`).value = promptEditorContent(info);

    const badge = card.querySelector('[data-role="source"]');
    const isOverride = info.source === "override";
    badge.dataset.state = isOverride ? "warn" : "";
    setText(badge, isOverride ? "自定义" : "默认");

    const bytes = info.bytes || 0;
    setText(
      card.querySelector('[data-role="meta"]'),
      `${isOverride ? "自定义规范" : "默认规范"} · ${bytes} 字节 · hash ${String(
        info.hash || "",
      ).slice(0, 12)}`,
    );
  });
  setText(
    $("status-revision"),
    state.settings ? `rev ${state.settings.revision}` : "rev —",
  );
  updatePromptStats();
  renderOverview();
}

function updatePromptStats() {
  PROMPT_KINDS.forEach((kind) => {
    const input = $(`prompt-${kind}`);
    setText(document.querySelector(`[data-prompt-count="${kind}"]`), `${Array.from(input.value).length.toLocaleString()} 字符`);
    const label = document.querySelector(`[data-prompt-state="${kind}"]`);
    const dirty = promptDirty(kind);
    label.dataset.dirty = String(dirty);
    setText(label, dirty ? "有未保存的修改" : "与已加载规范一致");
    const preview = $(`preview-${kind}`);
    if (!preview.hidden) setText(preview, input.value || state.prompts?.prompts[kind]?.effective_content || "（空）");
  });
}

function wirePromptEditor() {
  const dialog = $("prompt-dialog");
  const expanded = $("prompt-expanded");
  function syncCount() {
    setText($("prompt-expanded-count"), `${Array.from(expanded.value).length.toLocaleString()} 字符 · 尚需保存`);
  }
  $$("[data-role='expand']").forEach((button) => {
    button.addEventListener("click", () => {
      const kind = button.dataset.kind;
      dialog.dataset.kind = kind;
      setText($("prompt-dialog-title"), kind === "routing" ? "路由规范 · 专注编辑" : "编排规范 · 专注编辑");
      expanded.value = $(`prompt-${kind}`).value;
      syncCount();
      dialog.showModal();
      expanded.focus();
    });
  });
  expanded.addEventListener("input", () => {
    $(`prompt-${dialog.dataset.kind}`).value = expanded.value;
    updatePromptStats();
    syncCount();
  });
  PROMPT_KINDS.forEach((kind) => $(`prompt-${kind}`).addEventListener("input", updatePromptStats));
}

function togglePromptPreview(kind) {
  const preview = $(`preview-${kind}`);
  const button = document.querySelector(`[data-role="preview"][data-kind="${kind}"]`);
  const next = preview.hidden;
  preview.hidden = !next;
  button.setAttribute("aria-expanded", String(next));
  if (!next) return;
  const info = state.prompts && state.prompts.prompts[kind];
  const local = $(`prompt-${kind}`).value;
  const effective = local || (info ? info.effective_content : "");
  preview.textContent = effective || "（空）";
}

async function savePrompt(kind, content = $(`prompt-${kind}`).value) {
  if (state.busy.savePrompt[kind]) return;
  const button = document.querySelector(`[data-role="save"][data-kind="${kind}"]`);
  state.busy.savePrompt[kind] = true;
  button.disabled = true;
  const original = button.textContent;
  setText(button, "保存中…");

  const info = state.prompts && state.prompts.prompts[kind];
  const result = await apiPost(ENDPOINT.promptsSave, {
    kind,
    content: content === promptEditorContent(info) ? info?.content || "" : content,
    expected_revision: state.settings ? state.settings.revision : 0,
  });

  state.busy.savePrompt[kind] = false;
  button.disabled = false;
  setText(button, original);

  if (!result.ok) {
    reportFailure(result.error, {
      onReload: () => refreshAll(),
      onConflict: () => copyToClipboard($(`prompt-${kind}`).value),
    });
    return;
  }

  if (state.settings) state.settings.revision = result.data.revision;
  await Promise.all([loadPrompts({ savedKind: kind }), loadSettings({ quiet: true })]);
  renderStatus();
  toast(kind === "routing" ? "路由规范已保存。" : "编排规范已保存。", "ok");
}

async function restorePrompt(kind) {
  const proceed = await askConfirm({
    title: "恢复默认规范？",
    body: "当前的自定义内容将替换为默认规范，完整文本会重新显示在编辑框中。",
    okText: "恢复默认",
    danger: true,
  });
  if (!proceed) return;
  await savePrompt(kind, "");
}

/* ─────────────────────────────── settings ────────────────────────────── */

function renderSettings() {
  if (!state.settings) return;
  const values = state.settings.settings;
  $("field-timeout").value = values.model_timeout_s;
  $("field-routing-backend").value = values.routing_backend || "host";
  $("field-routing-url").value = values.routing_url || "";
  $("field-routing-model").value = values.routing_model || "";
  $("field-routing-key").value = "";
  $("field-routing-key-clear").checked = false;
  setText($("routing-key-state"), state.settings.routing_key_configured ? "已保存 Key；不会回显。" : "尚未保存 Key。允许免 Key 的本地接口。");
  updateRoutingFields();
  $("field-upper-enabled").checked = values.upper_enabled === true;
  $("field-control-enabled").checked = values.control_enabled === true;
  $("field-bind-host").value = values.control_bind_host || "";
  $("field-port").value = values.control_port;
  $("field-peer").value = values.control_peer_id || "";
  $("field-robot").value = values.robot_id || "";

  const runtime = state.settings.runtime || {};
  setText(
    $("runtime-note"),
    runtime.control_state === "running"
      ? `实际运行：监听 ${values.control_bind_host}:${values.control_port} · peer ${
          runtime.control_peer || "未设置"
        } · ${runtime.input_ready ? "可接收输入" : "输入未就绪"}`
      : "实际运行：control 通道尚未运行。保存不会启动通道，需要重载插件。",
  );
  $("reload-badge").hidden = true;
  setSaveState($("settings-save-state"), "");
}

function collectSettings() {
  return {
    upper_enabled: $("field-upper-enabled").checked,
    control_enabled: $("field-control-enabled").checked,
    control_bind_host: $("field-bind-host").value.trim(),
    control_port: Number($("field-port").value),
    control_peer_id: $("field-peer").value.trim(),
    robot_id: $("field-robot").value.trim(),
    model_timeout_s: Number($("field-timeout").value),
    routing_backend: $("field-routing-backend").value,
    routing_url: $("field-routing-url").value.trim(),
    routing_model: $("field-routing-model").value.trim(),
    ...($("field-routing-key").value ? {routing_api_key:$("field-routing-key").value} : {}),
    ...($("field-routing-key-clear").checked ? {routing_api_key_clear:true} : {}),
  };
}

function settingsDirty() {
  if (!state.settings) return false;
  const values = state.settings.settings;
  const current = collectSettings();
  return Object.keys(current).some((key) => {
    const before = values[key];
    const after = current[key];
    if (typeof before === "number" || typeof after === "number") {
      return Number(before) !== Number(after);
    }
    return before !== after;
  });
}

function validateSettings() {
  let ok = true;
  if ($("field-routing-backend").value === "openai" &&
      (!$("field-routing-url").value.trim() || !$("field-routing-model").value.trim())) {
    toast("请填写副脑 URL 和模型名。", "bad");
    return false;
  }
  if ($("field-routing-key-clear").checked && $("field-routing-key").value) {
    toast("请只选择更换或清除 Key。", "bad");
    return false;
  }
  const port = Number($("field-port").value);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    setFieldError("field-port", "error-port", "端口需要是 1 到 65535 之间的整数。");
    ok = false;
  } else {
    setFieldError("field-port", "error-port", "");
  }
  const timeout = Number($("field-timeout").value);
  if (!Number.isFinite(timeout) || timeout < 1 || timeout > 600) {
    setFieldError("field-timeout", "error-timeout", "超时需要是 1 到 600 秒之间的数值。");
    ok = false;
  } else {
    setFieldError("field-timeout", "error-timeout", "");
  }
  const host = $("field-bind-host").value.trim();
  if (!host || host.includes("/") || host.includes("://")) {
    setFieldError(
      "field-bind-host",
      "error-bind-host",
      "这里只填写主机名或 IP，例如 127.0.0.1。",
    );
    ok = false;
  } else {
    setFieldError("field-bind-host", "error-bind-host", "");
  }
  if (!ok) {
    const invalid = document.querySelector("#settings-form [aria-invalid='true']");
    if (invalid) invalid.focus();
  }
  return ok;
}

function updateRoutingFields() {
  $("routing-llm-fields").hidden = $("field-routing-backend").value !== "openai";
}

async function testRouting() {
  if (!state.settings || state.busy.testRouting) return;
  const button = $("btn-test-routing");
  const settings = collectSettings();
  const draft = Object.fromEntries(Object.entries(settings).filter(([key]) =>
    key.startsWith("routing_") || key === "model_timeout_s"));
  const signature = JSON.stringify(draft);
  const revision = state.settings.revision;
  const resultNode = $("routing-test-result");
  state.busy.testRouting = true;
  button.disabled = true;
  setText(resultNode, "正在测试副脑分类响应…");
  const result = await apiPost(ENDPOINT.routingTest, {expected_revision:revision, settings:draft});
  state.busy.testRouting = false;
  button.disabled = false;
  const current = Object.fromEntries(Object.entries(collectSettings()).filter(([key]) =>
    key.startsWith("routing_") || key === "model_timeout_s"));
  if (revision !== state.settings?.revision || signature !== JSON.stringify(current)) {
    setText(resultNode, "配置已修改，上次测速结果已失效。请重新测速。");
    return;
  }
  setText(resultNode, result.ok
    ? `响应 ${result.data.elapsed_ms} ms · 测试路由：${ROUTE_LABEL[result.data.route] || result.data.route} · 未保存配置`
    : "测速失败，请检查 URL、模型名、Key 与连接。");
}

async function saveSettings() {
  if (state.busy.saveSettings) return;
  if (!state.settings) return;
  if (!validateSettings()) {
    setSaveState($("settings-save-state"), "请先修正标红的字段。", "bad");
    return;
  }

  const current = collectSettings();
  const before = state.settings.settings;
  const changed = {};
  Object.keys(current).forEach((key) => {
    const differs =
      typeof current[key] === "number"
        ? Number(before[key]) !== Number(current[key])
        : before[key] !== current[key];
    if (differs) changed[key] = current[key];
  });

  if (!Object.keys(changed).length) {
    setSaveState($("settings-save-state"), "没有需要保存的修改。");
    return;
  }

  state.busy.saveSettings = true;
  const button = $("btn-save-settings");
  button.disabled = true;
  setText(button, "保存中…");

  const result = await apiPost(ENDPOINT.settingsSave, {
    settings: changed,
    expected_revision: state.settings.revision,
  });

  state.busy.saveSettings = false;
  button.disabled = false;
  setText(button, "保存设置");

  if (!result.ok) {
    setSaveState($("settings-save-state"), "保存失败，输入已保留。", "bad");
    reportFailure(result.error, { onReload: () => refreshAll() });
    return;
  }

  state.settings.revision = result.data.revision;
  await loadSettings({ quiet: true });
  renderStatus();

  const reload = result.data.reload_required || [];
  $("reload-badge").hidden = reload.length === 0;
  if (reload.length) {
    setSaveState(
      $("settings-save-state"),
      `已保存。以下字段需要重载插件后生效：${reload.join("、")}`,
      "ok",
    );
  } else {
    setSaveState($("settings-save-state"), "已保存，下次输入即生效。", "ok");
  }
  toast("设置已保存。保存不会向 EX 发送测试任务。", "ok");
}

/* ─────────────────────────────── plans ───────────────────────────────── */

function phaseBadge(node, phase) {
  const normalised = PHASE_LABEL[phase] ? phase : "unknown";
  node.dataset.state = PHASE_STATE[normalised] || "";
  setText(node, PHASE_LABEL[normalised]);
}

function renderPlanRows() {
  const body = $("record-rows");
  body.textContent = "";
  const template = $("record-row-template");

  state.plans.items.forEach((plan) => {
    const row = template.content.firstElementChild.cloneNode(true);
    setText(row.querySelector(".cell-plan"), plan.plan_id);
    setText(row.querySelector(".cell-route"), ROUTE_LABEL[plan.route] || plan.route || "—");
    setText(row.querySelector(".cell-total"), plan.segment_total);
    setText(row.querySelector(".cell-sent"), plan.sent_prefix);
    setText(row.querySelector(".cell-pending"), plan.pending_suffix);
    phaseBadge(row.querySelector(".cell-phase"), plan.delivery_phase);
    setText(
      row.querySelector(".cell-version"),
      `plan r${plan.plan_revision ?? "—"} / ${String(plan.catalog_version || "—").slice(0, 8)}`,
    );
    if (plan.plan_id === state.selectedPlanId) row.setAttribute("aria-current", "true");
    row.addEventListener("click", () => loadPlanDetail(plan.plan_id));
    body.appendChild(row);
  });

  $("record-empty").hidden = state.plans.items.length > 0;
  $("btn-more-plans").hidden = !state.plans.nextCursor;
  renderOverview();
}

function renderPlanDetail(plan) {
  const card = $("record-detail");
  if (!plan) {
    card.hidden = true;
    return;
  }
  card.hidden = false;
  setText($("record-detail-title"), plan.plan_id);
  phaseBadge($("record-detail-phase"), plan.delivery_phase);

  const meta = $("record-detail-meta");
  meta.textContent = "";
  const rows = [
    ["路由", ROUTE_LABEL[plan.route] || plan.route || "—"],
    ["段落", `${plan.segment_total} 段 · 已发前缀 ${plan.sent_prefix} · 待发后缀 ${plan.pending_suffix}`],
    ["计划版本", `r${plan.plan_revision ?? "—"}`],
    ["提示词版本", String(plan.prompt_version || "—").slice(0, 16)],
    ["目录版本", String(plan.catalog_version || "—").slice(0, 16)],
    ["创建时间", plan.created_at || "—"],
  ];
  rows.forEach(([label, value]) => {
    const wrap = document.createElement("div");
    const dt = document.createElement("dt");
    const dd = document.createElement("dd");
    setText(dt, label);
    setText(dd, value);
    wrap.append(dt, dd);
    meta.appendChild(wrap);
  });

  const segmentList = $("record-segments");
  segmentList.textContent = "";
  (plan.segments || []).forEach((segment, index) => {
    const item = document.createElement("li");
    item.dataset.pending = String(index >= plan.sent_prefix);
    const metaLine = document.createElement("span");
    metaLine.className = "segment-meta";
    setText(
      metaLine,
      `${segment.segment_id || `#${segment.ordinal}`} · ${
        index < plan.sent_prefix ? "本次已发送" : "留在 AEB"
      }`,
    );
    item.appendChild(metaLine);
    item.appendChild(document.createTextNode(segment.text || ""));
    segmentList.appendChild(item);
  });

  const deliveryList = $("record-deliveries");
  deliveryList.textContent = "";
  const deliveries = plan.deliveries || [];
  if (!deliveries.length) {
    const item = document.createElement("li");
    setText(item, "还没有投递记录。");
    deliveryList.appendChild(item);
  }
  deliveries.forEach((delivery) => {
    const item = document.createElement("li");
    const badge = document.createElement("span");
    badge.className = "badge";
    phaseBadge(badge, delivery.phase);
    item.appendChild(badge);
    const detail = document.createElement("span");
    setText(
      detail,
      ` · ${delivery.batch_id || "—"} · ${String(delivery.payload_hash || "—").slice(0, 12)} · ${
        delivery.attempted_at || "—"
      }`,
    );
    item.appendChild(detail);
    deliveryList.appendChild(item);
  });
}

async function loadPlanDetail(planId) {
  const result = await apiGet(ENDPOINT.planGet, { plan_id: planId });
  if (!result.ok) {
    reportFailure(result.error, { onReload: () => refreshAll() });
    return;
  }
  state.selectedPlanId = planId;
  renderPlanRows();
  renderPlanDetail(result.data.plan);
}

/* ─────────────────────────────── loaders ─────────────────────────────── */

async function loadSettings({ quiet = false } = {}) {
  const result = await apiGet(ENDPOINT.settings);
  if (!result.ok) {
    state.settings = null;
    renderStatus();
    if (!quiet) {
      showBanner({
        text: `${result.error.message} 设置与提示词暂时不可编辑。`,
        tone: "warn",
        primary: { label: "重试", run: () => refreshAll() },
        secondary: null,
      });
    }
    return result;
  }
  state.settings = result.data;
  renderSettings();
  renderStatus();
  return result;
}

async function loadActions() {
  const result = await apiGet(ENDPOINT.actions);
  if (!result.ok) {
    state.loaded.actions = false;
    state.actions.ex = null;
    $("btn-sync-actions").disabled = true;
    renderStatus();
    showBanner({
      text: result.error.message,
      tone: "warn",
      primary: { label: "重试", run: () => refreshAll() },
      secondary: null,
    });
    return result;
  }
  applyActionList(result.data);
  renderActionList();
  return result;
}

function applyActionList(data) {
  state.actions.records = data.actions || [];
  state.actions.revision = data.revision;
  state.actions.catalogVersion = data.catalog_version || "";
  state.actions.ex = data.ex_availability || null;
  state.loaded.actions = true;
  if (!state.busy.syncActions) $("btn-sync-actions").disabled = false;
  renderStatus();
}

async function loadPrompts({ savedKind = null } = {}) {
  const result = await apiGet(ENDPOINT.prompts);
  if (!result.ok) {
    state.loaded.prompts = false;
    renderOverview();
    return result;
  }
  const drafts = PROMPT_KINDS
    .filter((kind) => savedKind && kind !== savedKind && promptDirty(kind))
    .map((kind) => [kind, $(`prompt-${kind}`).value]);
  state.prompts = result.data;
  state.loaded.prompts = true;
  renderPrompts();
  drafts.forEach(([kind, content]) => { $(`prompt-${kind}`).value = content; });
  updatePromptStats();
  return result;
}

async function loadPlans({ append = false } = {}) {
  const params = { limit: 20 };
  if (append && state.plans.nextCursor) params.cursor = state.plans.nextCursor;
  const result = await apiGet(ENDPOINT.plans, params);
  if (!result.ok) {
    state.loaded.plans = false;
    renderOverview();
    reportFailure(result.error, { onReload: () => refreshAll() });
    return result;
  }
  const incoming = result.data.plans || [];
  state.plans.items = append ? state.plans.items.concat(incoming) : incoming;
  state.plans.nextCursor = result.data.next_cursor || null;
  state.loaded.plans = true;
  renderPlanRows();
  if (!append) {
    state.selectedPlanId = null;
    renderPlanDetail(null);
  }
  return result;
}

async function refreshAll() {
  hideBanner();
  const button = $("btn-refresh");
  button.disabled = true;
  setText(button, "刷新中…");
  // Initial reads complete independently. Editing before all reads finish
  // can let a late prompt/provider response replace a new draft.
  const main = $("main");
  main.inert = true;
  main.setAttribute("aria-busy", "true");
  try {
    const results = await Promise.all([loadSettings(), loadActions(), loadPrompts(), loadPlans()]);
    setText($("sync-state"), results.every((result) => result?.ok)
      ? `更新于 ${new Date().toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })}`
      : "部分数据未更新");
  } finally {
    main.inert = false;
    main.removeAttribute("aria-busy");
    button.disabled = false;
    setText(button, t("pages.upper-control.refresh", "刷新"));
  }
}

/* ─────────────────────────────── tabs ────────────────────────────────── */

const duplex = duplexPanel({ apiGet, apiPost, askConfirm, setSaveState });

function anyDirty(tab) {
  if (tab === "duplex") return duplex.dirty();
  if (tab === "actions") return actionDirty();
  if (tab === "prompts") return anyPromptDirty();
  if (tab === "settings") return settingsDirty();
  return false;
}

async function switchTab(next) {
  if (!PANEL_META[next]) return false;
  if (next === state.tab) return true;
  if (anyDirty(state.tab)) {
    const proceed = await askConfirm({
      title: "有未保存的改动",
      body: "切换分区会保留当前草稿。关闭或刷新页面前，请先保存修改。",
      okText: "保留草稿并切换",
    });
    if (!proceed) return false;
  }

  state.tab = next;
  $$(".tab").forEach((tab) => {
    const selected = tab.dataset.panel === next;
    tab.setAttribute("aria-selected", String(selected));
    tab.tabIndex = selected ? 0 : -1;
  });
  $$(".panel").forEach((panel) => {
    panel.hidden = panel.id !== `panel-${next}`;
  });
  renderWorkspaceHeading();
  renderStatus();
  duplex.activate(next === "duplex");
  if (next === "records") await loadPlans();
  window.scrollTo({ top: 0, behavior: "auto" });
  return true;
}

function wireTabs() {
  const tabs = $$(".tab");
  const narrow = window.matchMedia("(max-width: 720px)");
  const syncOrientation = () => document.querySelector(".tabs").setAttribute("aria-orientation", narrow.matches ? "horizontal" : "vertical");
  syncOrientation();
  narrow.addEventListener("change", syncOrientation);
  tabs.forEach((tab) => {
    tab.addEventListener("click", () => switchTab(tab.dataset.panel));
    tab.addEventListener("keydown", (event) => {
      const index = tabs.indexOf(tab);
      let target = null;
      if (event.key === "ArrowRight" || event.key === "ArrowDown") target = tabs[(index + 1) % tabs.length];
      if (event.key === "ArrowLeft" || event.key === "ArrowUp") target = tabs[(index - 1 + tabs.length) % tabs.length];
      if (event.key === "Home") target = tabs[0];
      if (event.key === "End") target = tabs[tabs.length - 1];
      if (!target) return;
      event.preventDefault();
      target.focus();
      switchTab(target.dataset.panel);
    });
  });
}

/* ─────────────────────────────── wiring ──────────────────────────────── */

function wireActions() {
  $("btn-refresh").addEventListener("click", async () => {
    if (Object.keys(PANEL_META).some(anyDirty)) {
      const proceed = await askConfirm({ title: "刷新工作空间？", body: "重新载入会覆盖未保存的修改。", okText: "丢弃并刷新", danger: true });
      if (!proceed) return;
    }
    duplex.reset();
    await refreshAll();
  });
  $$("[data-go]").forEach((button) => button.addEventListener("click", () => switchTab(button.dataset.go)));
  $("banner-dismiss").addEventListener("click", () => hideBanner());

  $("action-search").addEventListener("input", (event) => {
    state.filter.text = event.target.value;
    renderActionList();
  });

  $("btn-sync-actions").addEventListener("click", () => syncActions());
  $("btn-save-action").addEventListener("click", () => saveAction());
  $("btn-discard-action").addEventListener("click", async () => {
    if (!state.draft) return;
    await selectRecord(state.draft.action_ref);
  });

  // Every edit must reach the draft, otherwise the unsaved-changes guard and
  // the revision CAS would both work off a stale copy.
  const onActionInput = (event) => {
    syncDraftFromForm();
    if (event && event.target) {
      const id = event.target.id;
      if (id === "field-name") setFieldError("field-name", "error-name", "");
    }
  };

  ["field-name", "field-description", "field-stages", "field-skill"].forEach(
    (id) => {
      $(id).addEventListener("input", onActionInput);
    },
  );
  $("field-enabled").addEventListener("change", onActionInput);

  $("param-rows").addEventListener("input", onActionInput);
  $("param-rows").addEventListener("change", onActionInput);

  $("btn-add-param").addEventListener("click", () => {
    syncDraftFromForm();
    state.draft.parameters = (state.draft.parameters || []).concat([
      { name: "", description: "", unit: "", required: false },
    ]);
    renderParamRows();
    const rows = $$("#param-rows .param-row");
    const last = rows[rows.length - 1];
    if (last) last.querySelector('[data-role="param-name"]').focus();
  });

  $("btn-preview-skill").addEventListener("click", () => toggleSkillPreview());

  PROMPT_KINDS.forEach((kind) => {
    document
      .querySelector(`[data-role="save"][data-kind="${kind}"]`)
      .addEventListener("click", () => savePrompt(kind));
    document
      .querySelector(`[data-role="restore"][data-kind="${kind}"]`)
      .addEventListener("click", () => restorePrompt(kind));
    document
      .querySelector(`[data-role="preview"][data-kind="${kind}"]`)
      .addEventListener("click", () => togglePromptPreview(kind));
  });

  $("btn-save-settings").addEventListener("click", () => saveSettings());
  $("field-routing-backend").addEventListener("change", updateRoutingFields);
  $("btn-test-routing").addEventListener("click", testRouting);
  $("settings-form").addEventListener("input", () => {
    setText($("routing-test-result"), "配置已修改，请重新测速。测速不会保存或控制机械臂。");
  });
  $("btn-more-plans").addEventListener("click", () => loadPlans({ append: true }));
}

function removeParam(index) {
  syncDraftFromForm();
  state.draft.parameters = (state.draft.parameters || []).filter((_item, i) => i !== index);
  renderParamRows();
}

function wireUnloadGuard() {
  window.addEventListener("beforeunload", (event) => {
    if (Object.keys(PANEL_META).some(anyDirty)) {
      event.preventDefault();
      event.returnValue = "";
    }
  });
  const off = bridge && typeof bridge.onContext === "function"
    ? bridge.onContext(() => applyI18n())
    : null;
  if (off) window.addEventListener("beforeunload", off);
}

/* ─────────────────────────────── boot ────────────────────────────────── */

function fatal(message) {
  showBanner({
    text: message,
    tone: "",
    primary: { label: "重试", run: () => window.location.reload() },
    secondary: null,
  });
}

async function boot() {
  wireConfirmDialog();

  if (!bridge || typeof bridge.ready !== "function") {
    fatal("没有检测到插件页面桥接。请从插件详情页重新打开这个页面。");
    return;
  }

  try {
    state.context = await bridge.ready();
  } catch {
    fatal("插件页面桥接没有就绪。请刷新页面或重新打开插件详情。");
    return;
  }

  applyI18n();
  wireTabs();
  wireActions();
  wirePromptEditor();
  wireUnloadGuard();
  renderEditor();
  renderPlanRows();
  await refreshAll();
}

boot();
