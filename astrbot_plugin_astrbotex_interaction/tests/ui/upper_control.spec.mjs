/**
 * B08 — Playwright spec for the AEB upper-control plugin page.
 *
 * Two modes, selected by environment:
 *
 *   fake_bridge (default)  Serves `pages/upper-control/` from a local static
 *                          server and injects a bridge double that talks to a
 *                          Node-side fixture backend.  Asserts requests, save
 *                          results and DOM state — not screenshots.
 *
 *   real_host              Uses a running Dashboard.  Requires
 *                          UPPER_HOST_URL and either UPPER_HOST_STORAGE (a
 *                          Playwright storageState JSON) or UPPER_HOST_COOKIE.
 *
 * When Chromium, the Playwright module or the Host is unavailable the suite
 * reports an explicit `NOT_RUN: ...` skip and writes `upper_control.NOT_RUN.txt`
 * next to this file.  It never claims a pass it did not observe.
 *
 * Run: node --test tests/ui/upper_control.spec.mjs
 */

import assert from "node:assert/strict";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import { after, before, test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const PAGE_ROOT = path.resolve(HERE, "../../pages/upper-control");
const ARTIFACT_DIR = process.env.UPPER_UI_EVIDENCE_DIR || path.join(HERE, "artifacts");
const NOT_RUN_FILE = path.join(ARTIFACT_DIR, "upper_control.NOT_RUN.txt");
const EVIDENCE_FILE = path.join(ARTIFACT_DIR, "upper_control_evidence.json");
const PLUGIN_NAME = "astrbot_plugin_astrbotex_interaction";

const MODE = (process.env.UPPER_UI_MODE || "fake_bridge").toLowerCase();
const VIEWPORT_WIDE = { width: 1280, height: 900 };
const VIEWPORT_NARROW = { width: 390, height: 844 };

const runtime = {
  playwright: null,
  browser: null,
  server: null,
  baseUrl: "",
  reason: "",
  extra: {},
};

/* ─────────────────────────── runtime discovery ─────────────────────────── */

async function loadPlaywright() {
  const candidates = [
    process.env.PLAYWRIGHT_MODULE,
    "playwright",
    "playwright-core",
    "@playwright/test",
  ].filter(Boolean);
  for (const candidate of candidates) {
    const specifier = normalizeModuleSpecifier(candidate);
    try {
      const loaded = await import(specifier);
      const module = loaded && loaded.chromium ? loaded : loaded.default;
      if (module && module.chromium) return module;
    } catch {
      /* try the next candidate */
    }
  }
  return null;
}

/** Accept a bare specifier, an absolute directory or an absolute file path. */
function normalizeModuleSpecifier(candidate) {
  if (candidate.startsWith("file://")) return candidate;
  if (!candidate.includes("/") && !candidate.includes("\\")) return candidate;
  const resolved = path.resolve(candidate);
  try {
    if (fs.statSync(resolved).isDirectory()) {
      return pathToFileURL(path.join(resolved, "index.js")).href;
    }
  } catch {
    return pathToFileURL(resolved).href;
  }
  return pathToFileURL(resolved).href;
}

function markNotRun(reason, extra = {}) {
  runtime.reason = reason;
  const lines = [
    `status=NOT_RUN`,
    `mode=${MODE}`,
    `reason=${reason}`,
    `page_root=${PAGE_ROOT}`,
    `node=${process.version}`,
    `os=${process.platform}`,
    `cwd=${process.cwd()}`,
    ...Object.entries(extra).map(([key, value]) => `${key}=${value}`),
    "",
    "This file records that the UI suite did not observe the page.",
    "A NOT_RUN result must not be reported as a pass.",
  ];
  try {
    fs.mkdirSync(ARTIFACT_DIR, { recursive: true });
    fs.writeFileSync(NOT_RUN_FILE, lines.join("\n"), "utf8");
  } catch {
    /* evidence file is best effort */
  }
  console.log(`[NOT_RUN] ${reason}`);
}

function requireRuntime(t) {
  if (runtime.browser && runtime.baseUrl) return true;
  t.skip(`NOT_RUN: ${runtime.reason || "browser or Host unavailable"}`);
  return false;
}

/* ─────────────────────────── static file server ────────────────────────── */

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".mjs": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
};

function startStaticServer(root) {
  return new Promise((resolve, reject) => {
    const server = http.createServer((request, response) => {
      const url = new URL(request.url || "/", "http://127.0.0.1");
      let pathname = decodeURIComponent(url.pathname);
      if (pathname === "/" || pathname.endsWith("/")) pathname += "index.html";
      const target = path.resolve(root, `.${pathname}`);
      if (!target.startsWith(root)) {
        response.writeHead(403).end("forbidden");
        return;
      }
      fs.readFile(target, (error, buffer) => {
        if (error) {
          response.writeHead(404, { "content-type": "text/plain" }).end("not found");
          return;
        }
        response.writeHead(200, {
          "content-type": MIME[path.extname(target)] || "application/octet-stream",
          "cache-control": "no-store",
        });
        response.end(buffer);
      });
    });
    server.on("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address();
      resolve({ server, url: `http://127.0.0.1:${port}` });
    });
  });
}

/* ─────────────────────────── fixture backend ───────────────────────────── */

const APPLY_SCOPE = {
  upper_enabled: "next_input",
  routing_prompt: "next_input",
  planning_prompt: "next_input",
  model_timeout_s: "next_input",
  routing_backend: "next_input",
  routing_url: "next_input",
  routing_model: "next_input",
  control_enabled: "reload_required",
  control_bind_host: "reload_required",
  control_port: "reload_required",
  control_peer_id: "reload_required",
  robot_id: "reload_required",
};

function defaultSettings() {
  return {
    upper_enabled: false,
    routing_prompt: "",
    planning_prompt: "",
    control_enabled: false,
    control_bind_host: "127.0.0.1",
    control_port: 8769,
    control_peer_id: "",
    robot_id: "",
    model_timeout_s: 30,
    routing_backend: "host",
    routing_url: "",
    routing_model: "",
  };
}

function planFixture(planId, { segments = 3, sent = 1, phase = "injected" } = {}) {
  return {
    plan_id: planId,
    route: "speech_and_action",
    input_key: `input-${planId}`,
    plan_revision: 1,
    sent_prefix: sent,
    prompt_version: "prompt-abcdef123456",
    catalog_version: "cat-abcdef123456",
    created_at: "2026-11-02T06:00:00Z",
    delivery_phase: phase,
    segments: Array.from({ length: segments }, (_value, index) => ({
      segment_id: `seg-${index}`,
      ordinal: index,
      text: `第 ${index + 1} 段：寻找红色杯子并对齐同一个目标。`,
    })),
    deliveries: [
      {
        batch_id: "batch-1",
        phase,
        payload_hash: "deadbeefdeadbeef",
        segment_ids: ["seg-0"],
        attempted_at: "2026-11-02T06:00:02Z",
      },
    ],
  };
}

function createFixture() {
  return {
    settings: defaultSettings(),
    settingsRevision: 1,
    records: [],
    catalogRevision: 1,
    catalogVersion: "cat-1",
    exActionIds: ["ex.pick_object"],
    plans: [planFixture("plan-1")],
    exState: "offline",
    failures: [],
    requests: [],
  };
}

function fail(fixture, endpoint, status, code) {
  fixture.failures.push({ endpoint, status, code });
}

function takeFailure(fixture, endpoint) {
  const index = fixture.failures.findIndex((item) => item.endpoint === endpoint);
  if (index === -1) return null;
  return fixture.failures.splice(index, 1)[0];
}

function reject(code, text) {
  return { ok: false, message: `[UPPER:${code}] ${text}` };
}

function providerRows() {
  return [
    { id: "prov-a", name: "主模型", model: "gpt-x", type: "openai", available: true, reason: null },
    { id: "prov-b", name: "备用模型", model: "claude-y", type: "anthropic", available: true, reason: null },
  ];
}

function catalogData(fixture) {
  return {
    actions: fixture.records.map((record) => ({ ...record })),
    revision: fixture.catalogRevision,
    catalog_version: fixture.catalogVersion,
    ex_availability: { state: fixture.exState },
  };
}

function handleRequest(fixture, method, endpoint, params, body) {
  const injected = takeFailure(fixture, endpoint);
  if (injected) return reject(injected.code, "注入的失败");

  const query = params || {};
  const payload = body || {};

  if (endpoint.startsWith("upper/duplex") && fixture.duplex) {
    if (fixture.duplexOffline && method === "GET") return reject("internal_error", "offline");
    const data = fixture.duplex;
    if (endpoint === "upper/duplex/test") {
      fixture.probes++;
      return {ok: true, data: {result: fixture.probeResult || "ok", latency_ms: 86}};
    }
    if (endpoint === "upper/duplex/save") {
      if (payload.revision !== data.revision) return reject("revision_conflict", "版本过期");
      const {duplex_api_key: key, ...changes} = payload.settings;
      if (key !== undefined) data.credential = key ? "config" : "env";
      Object.assign(data.settings, changes);
      data.revision += "a";
    }
    return {ok: true, data};
  }

  if (method === "GET" && endpoint === "upper/settings") {
    return {
      ok: true,
      data: {
        settings: { ...fixture.settings },
        revision: fixture.settingsRevision,
        apply_scope: { ...APPLY_SCOPE },
        sources: {},
        runtime: {
          control_state: "stopped",
          control_enabled: fixture.settings.control_enabled,
          control_peer: fixture.settings.control_peer_id || null,
          ex_session: null,
          input_ready: false,
          last_delivery: null,
        },
        fields: Object.keys(APPLY_SCOPE).map((name) => ({
          name,
          type: "string",
          apply_scope: APPLY_SCOPE[name],
        })),
      },
    };
  }

  if (method === "POST" && endpoint === "upper/settings/save") {
    if (payload.expected_revision !== fixture.settingsRevision) {
      return reject("revision_conflict", "设置已被其他页面更新");
    }
    const changed = [];
    for (const [key, value] of Object.entries(payload.settings || {})) {
      if (!(key in APPLY_SCOPE)) return reject("field_not_allowed", `字段 ${key} 不接受`);
      if (fixture.settings[key] !== value) changed.push(key);
      fixture.settings[key] = value;
    }
    fixture.settingsRevision += 1;
    return {
      ok: true,
      data: {
        revision: fixture.settingsRevision,
        changed,
        reload_required: changed.filter((key) => APPLY_SCOPE[key] === "reload_required"),
        next_input: changed.filter((key) => APPLY_SCOPE[key] === "next_input"),
      },
    };
  }

  if (method === "GET" && endpoint === "upper/providers") {
    return {
      ok: true,
      data: {
        providers: providerRows(),
        selected: {
        },
        stale: [],
        installed: true,
      },
    };
  }

  if (method === "GET" && endpoint === "upper/actions") {
    return { ok: true, data: catalogData(fixture) };
  }

  if (method === "POST" && endpoint === "upper/actions/sync") {
    if (payload.expected_revision !== fixture.catalogRevision) {
      return reject("revision_conflict", "动作目录已被其他页面更新");
    }
    const previous = new Map(fixture.records.map((record) => [record.action_id, record]));
    const added = fixture.exActionIds.filter((id) => !previous.has(id)).length;
    const removed = fixture.records.filter((record) => !fixture.exActionIds.includes(record.action_id)).length;
    if (added || removed) {
      fixture.catalogRevision += 1;
      fixture.catalogVersion = `cat-${fixture.catalogRevision}`;
      fixture.records = fixture.exActionIds.map((id) => previous.get(id) || {
        action_ref: `ref-${id}`, action_id: id, level: "primitive", name: id,
        description: "", parameters: [], usage_stages: [], skill_markdown: "",
        enabled: true, revision: 1, ex_available: true,
      });
    }
    fixture.exState = "online";
    return { ok: true, data: { ...catalogData(fixture), sync: { added, removed } } };
  }

  if (method === "POST" && endpoint === "upper/actions/save") {
    if (payload.expected_revision !== fixture.catalogRevision) {
      return reject("revision_conflict", "动作目录已被其他页面更新");
    }
    const record = payload.record || {};
    if (!record.name) return reject("invalid_request", "名称不能为空");
    const actionRef = record.action_ref;
    const index = fixture.records.findIndex((item) => item.action_ref === actionRef);
    const previous = fixture.records[index];
    if (!previous || previous.action_id !== record.action_id || previous.level !== record.level) {
      return reject("invalid_request", "只能编辑已从 EX 获取的动作");
    }
    fixture.catalogRevision += 1;
    fixture.catalogVersion = `cat-${fixture.catalogRevision}`;
    const saved = { ...previous, ...record, revision: previous.revision + 1 };
    fixture.records[index] = saved;
    return {
      ok: true,
      data: {
        action_ref: actionRef,
        revision: fixture.catalogRevision,
        catalog_version: fixture.catalogVersion,
        action: saved,
      },
    };
  }

  if (method === "GET" && endpoint === "upper/prompts") {
    const prompt = (kind, field) => {
      const override = fixture.settings[field] || "";
      const builtin = kind === "routing" ? "内置路由规范" : "内置编排规范";
      const effective = override || builtin;
      return {
        kind,
        content: override,
        effective_content: effective,
        source: override ? "override" : "builtin",
        hash: `${kind}-hash-${effective.length}`,
        default_hash: `${kind}-hash-${builtin.length}`,
        bytes: effective.length,
      };
    };
    return {
      ok: true,
      data: {
        revision: fixture.settingsRevision,
        prompts: {
          routing: prompt("routing", "routing_prompt"),
          planning: prompt("planning", "planning_prompt"),
        },
      },
    };
  }

  if (method === "POST" && endpoint === "upper/prompts/save") {
    if (payload.expected_revision !== fixture.settingsRevision) {
      return reject("revision_conflict", "设置已被其他页面更新");
    }
    const field = payload.kind === "routing" ? "routing_prompt" : "planning_prompt";
    if (!(payload.kind === "routing" || payload.kind === "planning")) {
      return reject("invalid_request", "kind 只接受 routing 或 planning");
    }
    fixture.settings[field] = payload.content || "";
    fixture.settingsRevision += 1;
    return {
      ok: true,
      data: {
        kind: payload.kind,
        revision: fixture.settingsRevision,
        source: payload.content ? "override" : "builtin",
        hash: `${payload.kind}-hash`,
        bytes: (payload.content || "").length,
        reload_required: [],
      },
    };
  }

  if (method === "GET" && endpoint === "upper/plans") {
    const limit = Number(query.limit || 20);
    const offset = query.cursor ? Number(Buffer.from(query.cursor, "base64").toString("ascii")) : 0;
    const window = fixture.plans.slice(offset, offset + limit);
    const hasMore = offset + limit < fixture.plans.length;
    return {
      ok: true,
      data: {
        plans: window.map((plan) => ({
          plan_id: plan.plan_id,
          route: plan.route,
          input_key: plan.input_key,
          plan_revision: plan.plan_revision,
          segment_total: plan.segments.length,
          sent_prefix: plan.sent_prefix,
          pending_suffix: plan.segments.length - plan.sent_prefix,
          delivery_phase: plan.delivery_phase,
          prompt_version: plan.prompt_version,
          catalog_version: plan.catalog_version,
          created_at: plan.created_at,
        })),
        limit,
        next_cursor: hasMore
          ? Buffer.from(String(offset + window.length)).toString("base64")
          : null,
        count: window.length,
      },
    };
  }

  if (method === "GET" && endpoint === "upper/plans/get") {
    const plan = fixture.plans.find((item) => item.plan_id === query.plan_id);
    if (!plan) return reject("not_found", "未找到该计划");
    return {
      ok: true,
      data: {
        plan: {
          ...plan,
          segment_total: plan.segments.length,
          pending_suffix: plan.segments.length - plan.sent_prefix,
          pending_segments: plan.segments.slice(plan.sent_prefix),
          visibility: "decision_only",
        },
      },
    };
  }

  return reject("not_found", `未实现 ${method} ${endpoint}`);
}

/* ─────────────────────────── page helpers ──────────────────────────────── */

async function openFakePage(browser, fixture, options = {}) {
  const context = await browser.newContext({
    viewport: options.viewport || VIEWPORT_WIDE,
    colorScheme: options.colorScheme || "light",
  });
  const page = await context.newPage();
  const errors = [];
  page.on("pageerror", (error) => errors.push(String(error)));
  page.on("console", (message) => {
    if (message.type() === "error") errors.push(message.text());
  });

  await page.exposeFunction("__upperHandle", async (method, endpoint, params, body) => {
    fixture.requests.push({ method, endpoint, params: params || null, body: body || null });
    if (options.beforeRequest) await options.beforeRequest(method, endpoint);
    return handleRequest(fixture, method, endpoint, params, body);
  });

  await page.addInitScript(() => {
    window.AstrBotPluginPage = {
      ready: async () => ({
        pluginName: "astrbot_plugin_astrbotex_interaction",
        displayName: "AstrBotEX ZeroMQ Integration",
        pageName: "upper-control",
        pageTitle: "上位控制",
        locale: "zh-CN",
        i18n: {},
        isDark: false,
      }),
      getContext: () => ({ isDark: false, locale: "zh-CN" }),
      getLocale: () => "zh-CN",
      getI18n: () => ({}),
      t: (_key, fallback) => fallback,
      onContext: () => () => {},
      apiGet: async (endpoint, params) => {
        const result = await window.__upperHandle("GET", endpoint, params || {}, null);
        if (!result.ok) throw new Error(result.message);
        return result.data;
      },
      apiPost: async (endpoint, body) => {
        const result = await window.__upperHandle("POST", endpoint, null, body || {});
        if (!result.ok) throw new Error(result.message);
        return result.data;
      },
    };
  });

  await page.goto(`${runtime.baseUrl}/index.html`, { waitUntil: "domcontentloaded" });
  await page.waitForSelector("#tab-actions");
  await page.waitForFunction(() => {
    const chip = document.getElementById("status-revision");
    return chip && chip.textContent.trim() !== "rev —";
  });
  if (options.waitUntilReady !== false) await page.waitForSelector("#btn-refresh:not([disabled])");
  if (options.initialPanel !== "overview") {
    await page.click(`#tab-${options.initialPanel || "actions"}`);
    await page.waitForSelector(`#panel-${options.initialPanel || "actions"}:not([hidden])`);
  }
  return { context, page, errors };
}

async function waitRealHostFrame(page) {
  const iframe = await page.waitForSelector("iframe.plugin-page-frame", { timeout: 30000 });
  const frame = await iframe.contentFrame();
  assert.ok(frame, "Dashboard must create the real plugin iframe");
  await frame.waitForFunction(() =>
    window.AstrBotPluginPage && typeof window.AstrBotPluginPage.apiGet === "function" &&
    /rev \d+/.test(document.querySelector("#status-revision")?.textContent || "") &&
    document.querySelector("#main")?.inert === false &&
    document.querySelector("#btn-refresh")?.disabled === false);
  return frame;
}

async function openRealHostPage(browser) {
  const storage = process.env.UPPER_HOST_STORAGE;
  const cookie = process.env.UPPER_HOST_COOKIE;
  const context = await browser.newContext({
    viewport: VIEWPORT_WIDE,
    storageState: storage || undefined,
  });
  // The Host's first-use announcement is outside this plugin's acceptance scope.
  await context.addInitScript(() => {
    if (window === window.top) localStorage.setItem("astrbot:first_notice_seen:v1", "1");
  });
  if (cookie && !storage) {
    const url = new URL(process.env.UPPER_HOST_URL);
    await context.addInitScript((token) => {
      if (window === window.top) localStorage.setItem("token", token);
    }, cookie);
    await context.addCookies([
      { name: process.env.UPPER_HOST_COOKIE_NAME || "astrbot_dashboard_jwt",
        value: cookie, domain: url.hostname, path: "/" },
    ]);
  }
  const page = await context.newPage();
  const errors = [];
  const requests = [];
  page.on("pageerror", (error) => errors.push(String(error)));
  page.on("response", (response) => {
    if (response.url().includes("/upper/")) requests.push({
      url: response.url().split("/upper/")[1], status: response.status(),
      method: response.request().method(), body: response.request().postData(),
    });
  });
  const url = `${process.env.UPPER_HOST_URL.replace(/\/$/, "")}/#/plugin-page/${PLUGIN_NAME}/upper-control`;
  await page.goto(url, { waitUntil: "domcontentloaded" });
  const frame = await waitRealHostFrame(page);
  await frame.click("#tab-actions");
  await frame.waitForSelector("#panel-actions:not([hidden])");
  return { context, page, frame, errors, requests };
}

async function setTheme(page, theme) {
  await page.evaluate((value) => {
    document.documentElement.setAttribute("data-theme", value);
  }, theme);
}

async function horizontalOverflow(page) {
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  );
  if (overflow > 1) {
    console.log("Layout overflow:", JSON.stringify(await page.evaluate(() => {
      const width = document.documentElement.clientWidth;
      return Array.from(document.querySelectorAll("body *"))
        .filter((node) => node.getBoundingClientRect().right > width + 1)
        .slice(0, 18).map((node) => ({ node: node.id || node.className?.baseVal || node.className || node.tagName,
          right: Math.round(node.getBoundingClientRect().right), width: Math.round(node.getBoundingClientRect().width) }));
    })));
  }
  return overflow;
}

async function selectAction(page) {
  await page.locator(".action-item-button").first().click();
  await page.waitForSelector("#action-form:not([hidden])");
}

async function syncActionDraft(page) {
  await page.click("#btn-sync-actions");
  await selectAction(page);
}

/**
 * Screenshot plus the API fact it is evidence for.
 *
 * B08 asks for real operation screenshots *and* the matching API assertions, so
 * each capture records the request it depended on.  A screenshot failure is
 * swallowed: evidence must never turn into a false test failure.
 */
const evidence = [];

async function capture(page, file, { area, note, assertion, request }) {
  await page.waitForTimeout(60);
  let saved = false;
  try {
    fs.mkdirSync(ARTIFACT_DIR, { recursive: true });
    await page.screenshot({ path: path.join(ARTIFACT_DIR, file) });
    saved = true;
  } catch {
    /* best effort */
  }
  evidence.push({ file: saved ? file : null, area, note, assertion, request: request || null });
  return saved;
}

function writeEvidence() {
  try {
    fs.mkdirSync(ARTIFACT_DIR, { recursive: true });
    fs.writeFileSync(
      EVIDENCE_FILE,
      JSON.stringify(
        { mode: MODE, generated_at: new Date().toISOString(), page_root: PAGE_ROOT, entries: evidence },
        null,
        2,
      ),
      "utf8",
    );
  } catch {
    /* evidence file is best effort */
  }
}

async function fillAction(page, { name, skill = "" }) {
  await page.fill("#field-name", name);
  await page.fill("#field-skill", skill);
  await page.fill("#field-description", "按已配置方案执行，用于界面回归测试。");
}

/* ─────────────────────────── suite lifecycle ───────────────────────────── */

before(async () => {
  if (MODE === "real_host") {
    const host = process.env.UPPER_HOST_URL;
    if (!host) {
      markNotRun("real_host mode needs UPPER_HOST_URL");
      return;
    }
    runtime.playwright = await loadPlaywright();
    if (!runtime.playwright) {
      markNotRun("playwright module not resolvable (set PLAYWRIGHT_MODULE)");
      return;
    }
    try {
      runtime.browser = await runtime.playwright.chromium.launch({
        executablePath: process.env.UPPER_UI_CHROMIUM_EXECUTABLE || undefined,
      });
    } catch (error) {
      markNotRun(`chromium launch failed: ${error.message}`);
      return;
    }
    runtime.baseUrl = host;
    runtime.extra.host = host;
    return;
  }

  if (!fs.existsSync(path.join(PAGE_ROOT, "index.html"))) {
    markNotRun(`page entry missing at ${PAGE_ROOT}/index.html`);
    return;
  }
  runtime.playwright = await loadPlaywright();
  if (!runtime.playwright) {
    markNotRun("playwright module not resolvable (set PLAYWRIGHT_MODULE)");
    return;
  }
  try {
    runtime.browser = await runtime.playwright.chromium.launch({
      executablePath: process.env.UPPER_UI_CHROMIUM_EXECUTABLE || undefined,
    });
  } catch (error) {
    markNotRun(`chromium launch failed: ${error.message}`);
    return;
  }
  try {
    const started = await startStaticServer(PAGE_ROOT);
    runtime.server = started.server;
    runtime.baseUrl = started.url;
    runtime.extra.base_url = started.url;
  } catch (error) {
    markNotRun(`static server failed: ${error.message}`);
  }
});

after(async () => {
  writeEvidence();
  if (runtime.browser) await runtime.browser.close().catch(() => {});
  if (runtime.server) await new Promise((resolve) => runtime.server.close(resolve));
});

function fakeTest(name, callback) {
  if (MODE !== "real_host") test(name, callback);
}

/* ─────────────────────────── tests ────────────────────────────────────── */

fakeTest("late initial reads keep editing locked until every draft is loaded", async (t) => {
  if (!requireRuntime(t)) return;
  let release;
  const pending = new Promise((resolve) => { release = resolve; });
  const session = await openFakePage(runtime.browser, createFixture(), {
    waitUntilReady: false,
    beforeRequest: async (_method, endpoint) => {
      if (endpoint === "upper/prompts") await pending;
    },
  });
  try {
    assert.equal(await session.page.locator("#main").evaluate((node) => node.inert), true);
    release();
    await session.page.waitForSelector("#btn-refresh:not([disabled])");
    assert.equal(await session.page.locator("#main").evaluate((node) => node.inert), false);
    await session.page.click("#tab-prompts");
    await session.page.fill("#prompt-routing", "draft after complete load");
    assert.equal(await session.page.inputValue("#prompt-routing"), "draft after complete load");
  } finally {
    release();
    await session.context.close();
  }
});

fakeTest("duplex management preserves drafts, tests explicitly and hides credentials", async (t) => {
  if (!requireRuntime(t)) return;
  const fixture = createFixture();
  fixture.probes = 0;
  fixture.duplex = {
    revision: "r1", providers: ["doubao"], credential: "env", readers: ["read_calendar"],
    personas: ["小月"], reload_required: false,
    settings: {
      duplex_provider: "doubao", duplex_voice: "zh_female_xiaohe_jupiter_bigtts", duplex_model: "1.2.6.1",
      duplex_persona: "", duplex_disabled_readers: [], duplex_wake_words: "", duplex_enabled: true,
      duplex_bind_host: "127.0.0.1", duplex_port: 8775, duplex_history: false, duplex_expert: false,
      duplex_tasks: false, duplex_task_notifications: true, duplex_pause_ms: 520, duplex_notice_quiet_ms: 1250,
      duplex_input_rate: -1, duplex_output_rate: -1, duplex_billing_unit: "minute", duplex_debug_text: false
    },
    runtime: {listener:"listening", endpoint:"tcp://127.0.0.1:8775", phase:"closed", elapsed:33,
      server_key:true, peer_key:true, persona:"小月",
      metrics:{input_ms:32100, output_ms:8700, model:"1.2.6.1", first_audio_ms:326, cost_cny:null, priced:false},
      events:[{kind:"助手", at:1700000000000, detail:"<b>正文未记录</b>"}]}
  };
  const {context, page, errors} = await openFakePage(runtime.browser, fixture);
  try {
    await page.click("#tab-duplex");
    await page.waitForFunction(() => !document.getElementById("dx-fields").disabled);
    assert.equal(await page.isDisabled("#dx-task_notifications"), true);
    assert.equal(await page.textContent("#dx-tokens"), "—");
    assert.equal(await page.locator("#dx-events b").count(), 0);
    assert.equal(await page.isDisabled("#dx-save"), true);
    fixture.duplex.runtime.events[0].detail = "已接收 · 正文未记录";
    await page.click("#dx-refresh");
    await page.locator("#dx-events").filter({hasText:"已接收"}).waitFor();
    await page.screenshot({path:path.join(ARTIFACT_DIR,"duplex-desktop.png"),fullPage:true});
    await page.fill("#dx-wake_words", "小月");
    await page.check("#dx-tasks");
    await page.uncheck("#dx-readers input");
    await page.selectOption("#dx-persona","小月");
    await page.fill("#dx-key","test-only");
    await page.click("#dx-refresh");
    await page.waitForTimeout(150);
    assert.equal(await page.inputValue("#dx-wake_words"),"小月");
    assert.equal(fixture.probes, 0);
    fixture.duplexOffline = true;
    await page.click("#dx-refresh");
    await page.locator("#dx-alert").filter({hasText:"已保留输入"}).waitFor();
    assert.equal(await page.isDisabled("#dx-test"), true);
    assert.equal(await page.isDisabled("#dx-save"), true);
    assert.equal(await page.textContent("#dx-cloud"), "状态未知");
    fixture.duplexOffline = false;
    await page.click("#dx-refresh");
    await page.waitForFunction(() => !document.getElementById("dx-test").disabled);
    assert.equal(await page.inputValue("#dx-wake_words"),"小月");
    assert.equal(fixture.probes, 0);
    await page.click("#dx-test");
    await page.click("#confirm-ok");
    await page.locator("#dx-test-result").filter({hasText:"86 ms"}).waitFor();
    assert.equal(fixture.probes,1);
    assert.equal(fixture.duplex.settings.duplex_wake_words,"");
    await page.click("#dx-save");
    await page.waitForFunction(() => document.getElementById("dx-key").value === "");
    assert.deepEqual(fixture.duplex.settings.duplex_disabled_readers,["read_calendar"]);
    assert.equal(fixture.duplex.settings.duplex_persona,"小月");
    assert.equal(fixture.duplex.settings.duplex_wake_words,"小月");
    assert.equal(fixture.duplex.credential,"config");
    fixture.duplex.runtime.phase = "connected";
    await page.click("#dx-refresh");
    await page.locator("#dx-cloud").filter({hasText:"模型在线"}).waitFor();
    assert.equal(await page.isDisabled("#dx-test"),true);
    await page.setViewportSize({width:375,height:810});
    await page.evaluate(() => {document.documentElement.dataset.theme = "dark";window.scrollTo(0,0);});
    await page.screenshot({path:path.join(ARTIFACT_DIR,"duplex-dark-mobile.png"),fullPage:true});
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    assert.equal(fixture.probes,1);
    fixture.duplex.runtime.phase = "closed";
    fixture.duplex.runtime.events.unshift({kind:"工具", at:1700000090000, detail:"robot_task · 确认已超时，未提交操作"});
    await page.click("#dx-refresh");
    await page.locator("#dx-events").filter({hasText:"确认已超时"}).waitFor();
    fixture.probeResult = "timeout";
    await page.click("#dx-test");
    await page.click("#confirm-ok");
    await page.locator("#dx-test-result").filter({hasText:"不会自动重试"}).waitFor();
    assert.equal(fixture.probes,2);
    await page.screenshot({path:path.join(ARTIFACT_DIR,"duplex-timeout-mobile.png"),fullPage:true});
    fixture.duplex.revision = "another-tab";
    await page.click("#dx-refresh");
    await page.locator("#dx-alert").filter({hasText:"其他页面"}).waitFor();
    assert.equal(await page.isDisabled("#dx-test"), true);
    assert.equal(await page.isDisabled("#dx-save"), true);
    assert.deepEqual(errors,[]);
  } finally {
    await context.close();
  }
});

fakeTest("boots with six workspace areas and the runtime status chips", async (t) => {
  if (!requireRuntime(t)) return;
  const fixture = createFixture();
  const { context, page, errors } = await openFakePage(runtime.browser, fixture);
  try {
    assert.equal(await page.locator(".tab").count(), 6);
    assert.equal(await page.textContent("#status-revision"), "rev 1");
    assert.match(await page.textContent("#status-ex-text"), /EX 离线/);
    assert.match(await page.textContent("#status-control-text"), /通道/);
    assert.equal(await page.locator("#action-empty").isVisible(), true);
    assert.deepEqual(errors, []);
  } finally {
    await context.close();
  }
});

fakeTest("overview shows actual data, opens recent plans and supports keyboard navigation", async (t) => {
  if (!requireRuntime(t)) return;
  const fixture = createFixture();
  fixture.settings.robot_id = "robot-a";
  fixture.settings.control_peer_id = "ex-peer-a";
  fixture.records.push(...[true, false].map((enabled, index) => ({
    action_ref: `aeb-overview-${index}`, action_id: null, level: "skill", name: `技能 ${index}`,
    description: "测试目录", parameters: [], usage_stages: [], skill_markdown: "# 技能", enabled, revision: 1,
  })));
  const { context, page, errors } = await openFakePage(runtime.browser, fixture, { initialPanel: "overview" });
  try {
    assert.equal(await page.isVisible("#panel-overview"), true);
    assert.equal(await page.textContent("#overview-actions-value"), "2");
    assert.match(await page.textContent("#overview-actions-note"), /1 项/);
    assert.equal(await page.textContent("#overview-prompts-value"), "2");
    assert.equal(await page.textContent("#overview-records-value"), "1");
    assert.equal(await page.textContent("#overview-robot"), "robot-a");
    assert.equal(await page.textContent("#overview-peer"), "ex-peer-a");
    assert.match(await page.textContent("#overview-ex-status"), /离线/);
    assert.equal(fixture.requests.filter((request) => request.method === "POST").length, 0);
    fs.mkdirSync(ARTIFACT_DIR, { recursive: true });
    await page.screenshot({ path: path.join(ARTIFACT_DIR, "10-overview-light.png"), fullPage: true });
    await setTheme(page, "dark");
    await page.screenshot({ path: path.join(ARTIFACT_DIR, "11-overview-dark.png"), fullPage: true });
    await page.setViewportSize(VIEWPORT_NARROW);
    await page.waitForSelector(".tabs[aria-orientation=horizontal]");
    assert.ok((await horizontalOverflow(page)) <= 1);
    await page.screenshot({ path: path.join(ARTIFACT_DIR, "12-overview-mobile.png"), fullPage: true });
    assert.equal(await page.getAttribute(".tabs", "aria-orientation"), "horizontal");
    await page.locator(".recent-plan").click();
    await page.waitForSelector("#record-detail:not([hidden])");
    assert.equal(await page.textContent("#record-detail-title"), "plan-1");
    await page.setViewportSize(VIEWPORT_WIDE);
    await page.waitForSelector(".tabs[aria-orientation=vertical]");
    assert.equal(await page.getAttribute(".tabs", "aria-orientation"), "vertical");
    await page.focus("#tab-overview");
    await page.keyboard.press("ArrowDown");
    await page.waitForSelector("#panel-actions:not([hidden])");
    assert.equal(await page.getAttribute("#tab-actions", "aria-selected"), "true");
    await page.keyboard.press("End");
    await page.waitForSelector("#panel-records:not([hidden])");
    assert.deepEqual(errors, []);
  } finally { await context.close(); }
});

fakeTest("focused prompt editing preserves drafts and uses the existing save contract", async (t) => {
  if (!requireRuntime(t)) return;
  const fixture = createFixture();
  const { context, page, errors } = await openFakePage(runtime.browser, fixture);
  try {
    await page.click("#tab-prompts");
    const original = await page.inputValue("#prompt-routing");
    await page.click('[data-role="expand"][data-kind="routing"]');
    await page.waitForSelector("#prompt-dialog[open]");
    assert.equal(await page.inputValue("#prompt-expanded"), original);
    const draft = "# 路由规范\n先确认目标，再生成自然语言步骤。\n<img src=x onerror=alert(1)>";
    await page.fill("#prompt-expanded", draft);
    await page.screenshot({ path: path.join(ARTIFACT_DIR, "13-focused-prompt.png") });
    await page.keyboard.press("Escape");
    assert.equal(await page.isVisible("#prompt-dialog"), false);
    assert.equal(await page.inputValue("#prompt-routing"), draft);
    assert.match(await page.textContent('[data-prompt-state="routing"]'), /未保存/);
    assert.equal(fixture.requests.filter((request) => request.method === "POST").length, 0);
    await page.click('[data-role="save"][data-kind="routing"]');
    await page.waitForFunction(() => document.getElementById("toast").textContent.includes("路由规范已保存"));
    const request = fixture.requests.find((item) => item.endpoint === "upper/prompts/save");
    assert.equal(request.body.content, draft);
    await page.setViewportSize(VIEWPORT_NARROW);
    await page.click('[data-role="expand"][data-kind="routing"]');
    const bounds = await page.locator("#prompt-dialog").boundingBox();
    assert.ok(bounds.x >= 0 && bounds.x + bounds.width <= VIEWPORT_NARROW.width);
    await page.fill("#prompt-expanded", "移动端草稿");
    await page.click("#prompt-editor-done");
    assert.equal(await page.inputValue("#prompt-routing"), "移动端草稿");
    await page.click("#btn-refresh");
    await page.waitForSelector("#confirm-dialog[open]");
    await page.click("#confirm-cancel");
    assert.equal(await page.inputValue("#prompt-routing"), "移动端草稿");
    await page.click("#tab-overview");
    await page.waitForSelector("#confirm-dialog[open]");
    assert.equal(await page.textContent("#confirm-ok"), "保留草稿并切换");
    await page.click("#confirm-ok");
    await page.waitForSelector("#panel-overview:not([hidden])");
    await page.click("#tab-prompts");
    assert.equal(await page.inputValue("#prompt-routing"), "移动端草稿");
    assert.deepEqual(errors, []);
  } finally { await context.close(); }
});

fakeTest("overview marks failed reads unavailable and recovers on refresh", async (t) => {
  if (!requireRuntime(t)) return;
  const fixture = createFixture();
  fail(fixture, "upper/actions", 503, "dependency_unavailable");
  fail(fixture, "upper/plans", 503, "dependency_unavailable");
  const { context, page } = await openFakePage(runtime.browser, fixture, { initialPanel: "overview" });
  try {
    assert.equal(await page.textContent("#overview-actions-value"), "—");
    assert.equal(await page.textContent("#overview-records-value"), "—");
    assert.equal(await page.textContent("#sync-state"), "部分数据未更新");
    assert.notEqual(await page.getAttribute("#overview-ex-status", "data-state"), "ok");
    await page.click("#btn-refresh");
    await page.waitForFunction(() => document.getElementById("overview-records-value").textContent === "1");
    assert.equal(await page.textContent("#overview-actions-value"), "0");
    assert.equal(fixture.requests.filter((request) => request.method === "POST").length, 0);
  } finally { await context.close(); }
});

fakeTest("gets actions only on request and saves the display name and LLM prompt", async (t) => {
  if (!requireRuntime(t)) return;
  const fixture = createFixture();
  let session = await openFakePage(runtime.browser, fixture);
  try {
    assert.equal(await session.page.locator(".action-item").count(), 0);
    assert.equal(fixture.requests.filter((item) => item.method === "POST").length, 0);
    await syncActionDraft(session.page);
    await fillAction(session.page, { name: "抓取红色杯子", skill: "仅在杯子清晰可见时选用。" });
    await session.page.click("#btn-add-param");
    await session.page.fill('[data-role="param-name"]', "target");
    await session.page.fill('[data-role="param-description"]', "目标引用");
    await session.page.fill('[data-role="param-unit"]', "");
    await session.page.check('[data-role="param-required"]');
    await session.page.click("#btn-save-action");
    await session.page.waitForFunction(() =>
      document.getElementById("save-state").textContent.includes("已保存"),
    );

    const saved = fixture.records.at(-1);
    assert.equal(saved.name, "抓取红色杯子");
    assert.equal(saved.action_id, "ex.pick_object");
    assert.equal(saved.skill_markdown, "仅在杯子清晰可见时选用。");
    assert.equal(saved.parameters.length, 1);
    assert.equal(saved.parameters[0].required, true);
    assert.equal(fixture.records.length, 1);

    const saveRequest = fixture.requests.find((item) => item.endpoint === "upper/actions/save");
    assert.equal(saveRequest.body.expected_revision, 2);

    await session.context.close();
    session = await openFakePage(runtime.browser, fixture);
    await session.page.waitForSelector(".action-item");
    assert.equal(await session.page.locator(".action-item").count(), 1);
    assert.match(await session.page.textContent(".action-item-name"), /抓取红色杯子/);
    assert.equal(fixture.requests.filter((item) => item.endpoint === "upper/actions/sync").length, 1);
  } finally {
    await session.context.close();
  }
});

fakeTest("reconciles new and removed IDs, preserves local edits on surviving IDs and keeps the list on failure", async (t) => {
  if (!requireRuntime(t)) return;
  const fixture = createFixture();
  fixture.exActionIds.push("ex.old_action");
  const { context, page } = await openFakePage(runtime.browser, fixture);
  try {
    await syncActionDraft(page);
    await fillAction(page, { name: "接近目标" });
    await page.click("#btn-save-action");
    await page.waitForFunction(() =>
      document.getElementById("save-state").textContent.includes("已保存"),
    );

    await page.locator(".action-item-button").filter({ hasText: "接近目标" }).click();
    await page.fill("#field-name", "接近并对齐目标");
    await page.fill("#field-skill", "根据目标位置规划。");
    await page.uncheck("#field-enabled");
    await page.click("#btn-save-action");
    await page.waitForFunction(() =>
      document.getElementById("save-state").textContent.includes("已保存"),
    );
    assert.equal(fixture.records[0].name, "接近并对齐目标");
    assert.equal(fixture.records[0].enabled, false);
    assert.equal(await page.locator(".action-item").filter({ hasText: "接近并对齐目标" }).getAttribute("data-enabled"), "false");

    fixture.exActionIds = ["ex.pick_object", "ex.new_action"];
    await page.click("#btn-sync-actions");
    await page.waitForFunction(() => document.querySelector("#toast").textContent.includes("新增 1 · 移除 1"));
    assert.deepEqual(fixture.records.map((item) => item.action_id), fixture.exActionIds);
    assert.equal(await page.inputValue("#field-name"), "接近并对齐目标");
    assert.equal(await page.inputValue("#field-skill"), "根据目标位置规划。");
    fail(fixture, "upper/actions/sync", 503, "dependency_unavailable");
    fixture.exActionIds = [];
    await page.click("#btn-sync-actions");
    await page.waitForSelector("#banner:not([hidden])");
    assert.equal(await page.locator(".action-item").count(), 2);
    assert.equal(await page.inputValue("#field-skill"), "根据目标位置规划。");
  } finally {
    await context.close();
  }
});

fakeTest("EX ID is read-only and the LLM prompt preview renders text safely", async (t) => {
  if (!requireRuntime(t)) return;
  const fixture = createFixture();
  fixture.exState = "online";
  const { context, page } = await openFakePage(runtime.browser, fixture);
  try {
    await syncActionDraft(page);
    assert.equal(await page.locator("#field-action-id").evaluate((input) => input.readOnly), true);
    assert.equal(await page.inputValue("#field-action-id"), "ex.pick_object");
    await page.fill("#field-name", "抓取物体");
    const markdown = "# 标题\n<script>window.__xss=1</script>\n| a | b |";
    await page.fill("#field-skill", markdown);
    await page.click("#btn-preview-skill");
    await page.waitForSelector("#preview-skill:not([hidden])");
    assert.equal(await page.textContent("#preview-skill"), markdown);
    assert.equal(await page.evaluate(() => window.__xss), undefined);
    assert.equal(await page.locator("#preview-skill script").count(), 0);
  } finally {
    await context.close();
  }
});

fakeTest("prompts save independently and report their source", async (t) => {
  if (!requireRuntime(t)) return;
  const fixture = createFixture();
  const { context, page } = await openFakePage(runtime.browser, fixture);
  try {
    await page.click("#tab-prompts");
    await page.waitForSelector("#panel-prompts:not([hidden])");
    assert.match(await page.textContent('[data-kind="routing"] [data-role="source"]'), /默认/);
    assert.equal(await page.inputValue("#prompt-routing"), "内置路由规范");
    assert.equal(await page.inputValue("#prompt-planning"), "内置编排规范");

    await page.fill("#prompt-planning", "尚未保存的编排草稿。");
    await page.fill("#prompt-routing", "只在确认目标后执行。");
    await page.click('[data-role="save"][data-kind="routing"]');
    await page.waitForFunction(() => document.getElementById("toast").textContent.includes("路由规范"));

    assert.equal(fixture.settings.routing_prompt, "只在确认目标后执行。");
    assert.equal(fixture.settings.planning_prompt, "");
    assert.equal(await page.inputValue("#prompt-planning"), "尚未保存的编排草稿。");
    const saveRequest = fixture.requests.find((item) => item.endpoint === "upper/prompts/save");
    assert.deepEqual(saveRequest.body, {
      kind: "routing",
      content: "只在确认目标后执行。",
      expected_revision: 1,
    });

    await page.click("#tab-prompts");
    assert.match(
      await page.textContent('[data-kind="routing"] [data-role="source"]'),
      /自定义/,
    );
  } finally {
    await context.close();
  }
});

fakeTest("visible default prompts stay clean and saving them keeps the default source", async (t) => {
  if (!requireRuntime(t)) return;
  const fixture = createFixture();
  const { context, page } = await openFakePage(runtime.browser, fixture);
  try {
    await page.click("#tab-prompts");
    await page.click("#tab-settings");
    await page.waitForSelector("#panel-settings:not([hidden])");
    assert.equal(await page.locator("#confirm-dialog[open]").count(), 0);
    await page.click("#tab-prompts");
    await page.click('[data-role="save"][data-kind="routing"]');
    await page.waitForFunction(() => document.getElementById("toast").textContent.includes("路由规范"));
    assert.equal(fixture.settings.routing_prompt, "");
    assert.equal(await page.inputValue("#prompt-routing"), "内置路由规范");
    await page.reload();
    await page.click("#tab-prompts");
    assert.equal(await page.inputValue("#prompt-routing"), "内置路由规范");
    assert.equal(await page.inputValue("#prompt-planning"), "内置编排规范");
  } finally {
    await context.close();
  }
});

fakeTest("restoring each prompt shows its default text and a failed restore keeps the draft", async (t) => {
  if (!requireRuntime(t)) return;
  const fixture = createFixture();
  fixture.settings.routing_prompt = "自定义路由规范";
  fixture.settings.planning_prompt = "自定义编排规范";
  const { context, page } = await openFakePage(runtime.browser, fixture);
  try {
    await page.click("#tab-prompts");
    await page.fill("#prompt-routing", "恢复失败时保留这份草稿。");
    fail(fixture, "upper/prompts/save", 503, "dependency_unavailable");
    await page.click('[data-role="restore"][data-kind="routing"]');
    await page.click("#confirm-ok");
    await page.waitForSelector("#banner:not([hidden])");
    assert.equal(await page.inputValue("#prompt-routing"), "恢复失败时保留这份草稿。");
    assert.equal(fixture.settings.routing_prompt, "自定义路由规范");

    for (const [kind, builtin] of [["routing", "内置路由规范"], ["planning", "内置编排规范"]]) {
      await page.click(`[data-role="restore"][data-kind="${kind}"]`);
      await page.click("#confirm-ok");
      await page.waitForFunction(({ kind, builtin }) =>
        document.getElementById(`prompt-${kind}`).value === builtin, { kind, builtin });
      assert.equal(fixture.settings[`${kind}_prompt`], "");
      assert.match(await page.textContent(`[data-kind="${kind}"] [data-role="source"]`), /默认/);
    }
    await page.reload();
    await page.click("#tab-prompts");
    assert.equal(await page.inputValue("#prompt-routing"), "内置路由规范");
    assert.equal(await page.inputValue("#prompt-planning"), "内置编排规范");
  } finally {
    await context.close();
  }
});

fakeTest("Host LLM inheritance and channel saves flag the fields that need a reload", async (t) => {
  if (!requireRuntime(t)) return;
  const fixture = createFixture();
  const { context, page } = await openFakePage(runtime.browser, fixture);
  try {
    await page.click("#tab-settings");
    await page.waitForSelector("#panel-settings:not([hidden])");
    assert.equal(await page.locator("#field-routing-provider, #field-generation-provider").count(), 0);
    assert.match(await page.textContent("#model-source"), /AstrBot/);
    const backend = page.locator("#field-routing-backend");
    const routingKey = page.locator('#field-routing-key[type="password"]');
    assert.equal(await backend.inputValue(), "host");
    assert.equal(await page.locator('input[type="password"]:visible').count(), 0);
    await backend.selectOption("openai");
    assert.equal(await routingKey.isVisible(), true);
    await backend.selectOption("host");
    assert.equal(await routingKey.isVisible(), false);

    await page.fill("#field-port", "8790");
    await page.check("#field-upper-enabled");
    await page.click("#btn-save-settings");
    await page.waitForFunction(() =>
      document.getElementById("settings-save-state").textContent.includes("已保存"),
    );

    assert.equal(fixture.settings.control_port, 8790);
    const savedSettings = fixture.requests.find((item) => item.endpoint === "upper/settings/save").body.settings;
    assert.deepEqual(savedSettings, { control_port: 8790, upper_enabled: true });
    assert.equal(fixture.settings.upper_enabled, true);
    assert.equal(await page.locator("#reload-badge").isVisible(), true);
    const note = await page.textContent("#settings-save-state");
    assert.match(note, /control_port/);
    assert.doesNotMatch(note, /upper_enabled/);
    // Saving settings performs exactly one write and never triggers a control
    // or model call from the page.
    const writes = fixture.requests.filter((item) => item.method === "POST");
    assert.deepEqual(
      writes.map((item) => item.endpoint),
      ["upper/settings/save"],
    );
  } finally {
    await context.close();
  }
});

fakeTest("revision conflict keeps the draft and offers reload or copy", async (t) => {
  if (!requireRuntime(t)) return;
  const fixture = createFixture();
  const first = await openFakePage(runtime.browser, fixture);
  await syncActionDraft(first.page);
  const second = await openFakePage(runtime.browser, fixture);
  try {
    await fillAction(first.page, { name: "先保存的条目" });
    await first.page.click("#btn-save-action");
    await first.page.waitForFunction(() =>
      document.getElementById("save-state").textContent.includes("已保存"),
    );

    await selectAction(second.page);
    await fillAction(second.page, { name: "后保存的条目" });
    await second.page.click("#btn-save-action");
    await second.page.waitForSelector("#banner:not([hidden])");

    const banner = await second.page.textContent("#banner-text");
    assert.match(banner, /其他页面更新/);
    assert.equal(await second.page.isVisible("#banner-primary"), true);
    assert.equal(await second.page.isVisible("#banner-secondary"), true);
    // The draft must still be in the form.
    assert.equal(await second.page.inputValue("#field-name"), "后保存的条目");
    assert.equal(await second.page.textContent("#save-state"), "保存失败，草稿已保留。");
    assert.equal(fixture.records.length, 1);
  } finally {
    await first.context.close();
    await second.context.close();
  }
});

fakeTest("503 and network failures keep every input", async (t) => {
  if (!requireRuntime(t)) return;
  const fixture = createFixture();
  const { context, page } = await openFakePage(runtime.browser, fixture);
  try {
    await syncActionDraft(page);
    await fillAction(page, { name: "依赖不可用时的草稿" });
    await page.fill("#field-description", "这段文字在失败后必须还在。");
    fail(fixture, "upper/actions/save", 503, "dependency_unavailable");
    await page.click("#btn-save-action");
    await page.waitForSelector("#banner:not([hidden])");

    assert.match(await page.textContent("#banner-text"), /依赖/);
    assert.equal(await page.inputValue("#field-name"), "依赖不可用时的草稿");
    assert.equal(await page.inputValue("#field-description"), "这段文字在失败后必须还在。");
    assert.equal(await page.isEnabled("#btn-save-action"), true);
  } finally {
    await context.close();
  }
});

fakeTest("records show delivery phases without claiming execution", async (t) => {
  if (!requireRuntime(t)) return;
  const fixture = createFixture();
  fixture.plans = [
    planFixture("plan-sentinel", { segments: 3, sent: 1, phase: "injected" }),
    planFixture("plan-unknown", { phase: "delivery_unknown" }),
  ];
  const { context, page } = await openFakePage(runtime.browser, fixture);
  try {
    await page.click("#tab-records");
    await page.waitForSelector("#panel-records:not([hidden])");
    await page.waitForSelector(".record-row");

    assert.equal(await page.locator(".record-row").count(), 2);
    const phases = await page.locator(".record-row .cell-phase").allTextContents();
    assert.deepEqual(phases, ["已注入", "未知"]);

    await page.click(".record-row");
    await page.waitForSelector("#record-detail:not([hidden])");
    assert.equal(await page.locator("#record-segments li").count(), 3);
    assert.equal(await page.locator('#record-segments li[data-pending="true"]').count(), 2);

    // No badge may claim completion, and the detail view offers no action.
    const badges = await page.locator(".badge").allTextContents();
    assert.ok(
      badges.every((label) => !/执行完成|已完成|成功/.test(label)),
      `unexpected completion label: ${badges.join(",")}`,
    );
    assert.match(await page.textContent("#panel-records .panel-intro"), /不代表执行完成/);
    assert.equal(await page.locator("#record-detail button").count(), 0);
    assert.equal(await page.locator("#panel-records button:visible:not(.record-open)").count(), 0);

    // The sentinel text stays inside the local records area.
    const outside = await page.evaluate(() => {
      const marker = "寻找红色杯子";
      const records = document.getElementById("panel-records");
      return Array.from(document.querySelectorAll("body *"))
        .filter((node) => node.children.length === 0 && node.textContent.includes(marker))
        .filter((node) => !records.contains(node)).length;
    });
    assert.equal(outside, 0);
  } finally {
    await context.close();
  }
});

fakeTest("layout holds at 1280px and 390px, in both themes", async (t) => {
  if (!requireRuntime(t)) return;
  const fixture = createFixture();
  fixture.records.push({
    action_ref: "aeb-900",
    action_id: "ex.pick_object",
    level: "primitive",
    name: "超长名称：" + "抓取红色杯子并保持目标引用".repeat(6),
    description: "很长的中文说明".repeat(40),
    parameters: [{ name: "target", description: "目标引用", unit: "", required: true }],
    usage_stages: ["定位", "接近", "抓取"],
    skill_markdown:
      "| 列 | 说明 |\n| --- | --- |\n" +
      Array.from({ length: 60 }, (_value, index) => `第 ${index + 1} 行：长内容用于验证滚动与换行。`).join("\n"),
    enabled: true,
    revision: 2,
  });
  const wide = await openFakePage(runtime.browser, fixture, { viewport: VIEWPORT_WIDE });
  try {
    await wide.page.waitForSelector(".action-item");
    await wide.page.click(".action-item-button");
    assert.ok((await horizontalOverflow(wide.page)) <= 1, "1280px must not scroll sideways");

    const textColorLight = await wide.page.evaluate(
      () => getComputedStyle(document.body).color,
    );
    await setTheme(wide.page, "dark");
    const darkColors = await wide.page.evaluate(() => ({
      background: getComputedStyle(document.body).backgroundColor,
      color: getComputedStyle(document.body).color,
      overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
    }));
    assert.notEqual(darkColors.color, textColorLight);
    const rgb = darkColors.color.match(/\d+/g).map(Number);
    assert.ok(rgb.slice(0, 3).every((channel) => channel > 150), "dark theme text must be light");
    const bg = darkColors.background.match(/\d+/g).map(Number);
    assert.ok(bg.slice(0, 3).every((channel) => channel < 80), "dark theme surface must be dark");
    assert.ok(darkColors.overflow <= 1);

    const skillScrollable = await wide.page.evaluate(() => {
      const node = document.getElementById("field-skill");
      return {
        horizontal: node.scrollWidth - node.clientWidth,
        vertical: node.scrollHeight - node.clientHeight,
      };
    });
    assert.ok(skillScrollable.horizontal <= 1, "skill textarea must not scroll sideways");
    assert.ok(skillScrollable.vertical > 0, "long skill text must scroll inside the box");
  } finally {
    await wide.context.close();
  }

  const narrow = await openFakePage(runtime.browser, fixture, { viewport: VIEWPORT_NARROW });
  try {
    await narrow.page.waitForSelector(".action-item");
    await narrow.page.click(".action-item-button");
    assert.ok((await horizontalOverflow(narrow.page)) <= 1, "390px must not scroll sideways");

    const stacked = await narrow.page.evaluate(() => {
      const list = document.querySelector(".list-col").getBoundingClientRect();
      const editor = document.querySelector(".editor-col").getBoundingClientRect();
      return editor.top >= list.bottom - 1;
    });
    assert.equal(stacked, true, "narrow layout stacks list above editor");

    const tapTarget = await narrow.page.evaluate(
      () => document.getElementById("btn-save-action").getBoundingClientRect().height,
    );
    assert.ok(tapTarget >= 40, `touch target ${tapTarget}px is too small`);
  } finally {
    await narrow.context.close();
  }
});

fakeTest("unsaved changes are guarded before switching areas", async (t) => {
  if (!requireRuntime(t)) return;
  const fixture = createFixture();
  const { context, page } = await openFakePage(runtime.browser, fixture);
  try {
    await syncActionDraft(page);
    await page.fill("#field-name", "还没保存");
    await page.click("#tab-prompts");
    await page.waitForSelector("#confirm-dialog[open]");
    await page.click("#confirm-cancel");
    assert.equal(await page.isVisible("#panel-actions"), true);
    assert.equal(await page.inputValue("#field-name"), "还没保存");

    await page.click("#tab-prompts");
    await page.waitForSelector("#confirm-dialog[open]");
    await page.click("#confirm-ok");
    await page.waitForSelector("#panel-prompts:not([hidden])");
  } finally {
    await context.close();
  }
});

fakeTest("captures the operator walkthrough with its API assertions", async (t) => {
  if (!requireRuntime(t)) return;
  const fixture = createFixture();
  fixture.plans = [
    planFixture("plan-sentinel", { segments: 3, sent: 1, phase: "injected" }),
    planFixture("plan-unknown", { phase: "delivery_unknown" }),
  ];

  const wide = await openFakePage(runtime.browser, fixture, { viewport: VIEWPORT_WIDE });
  try {
    await capture(wide.page, "01-actions-empty.png", {
      area: "actions",
      note: "空动作目录，右侧显示空状态",
      assertion: "GET upper/actions 返回 actions=[] 且 revision=1",
      request: fixture.requests.at(-1),
    });

    await syncActionDraft(wide.page);
    await fillAction(wide.page, { name: "抓取红色杯子" });
    await wide.page.click("#btn-add-param");
    await wide.page.fill('[data-role="param-name"]', "target");
    await wide.page.fill('[data-role="param-description"]', "目标引用");
    await wide.page.fill('[data-role="param-unit"]', "");
    await wide.page.check('[data-role="param-required"]');
    await capture(wide.page, "02-action-draft.png", {
      area: "actions",
      note: "从 EX 获取后编辑动作，尚未保存",
      assertion: "已同步目录，编辑表单没有发出保存请求",
      request: null,
    });
    assert.equal(fixture.requests.filter((item) => item.method === "POST").length, 1);

    await wide.page.click("#btn-save-action");
    await wide.page.waitForFunction(() =>
      document.getElementById("save-state").textContent.includes("已保存"),
    );
    const saveRequest = fixture.requests.find((item) => item.endpoint === "upper/actions/save");
    assert.equal(saveRequest.body.expected_revision, 2);
    assert.equal(fixture.records.length, 1);
    await capture(wide.page, "03-action-saved.png", {
      area: "actions",
      note: "保存后条目出现在列表并保持选中",
      assertion: "POST upper/actions/save 带 expected_revision=2，目录 revision 变为 3",
      request: saveRequest,
    });

    await wide.page.fill("#field-name", "还未保存的自定义名称");
    await wide.page.click("#btn-sync-actions");
    await wide.page.waitForSelector("#confirm-dialog[open]");
    await capture(wide.page, "04-sync-draft-confirm.png", {
      area: "actions",
      note: "同步前确认是否放弃未保存的编辑",
      assertion: "确认之前不发出同步请求",
      request: null,
    });
    assert.equal(fixture.requests.filter((item) => item.endpoint === "upper/actions/sync").length, 1);
    await wide.page.click("#confirm-cancel");
    await wide.page.click("#btn-discard-action");
    await wide.page.waitForSelector("#confirm-dialog[open]");
    await wide.page.click("#confirm-ok");

    await wide.page.click("#tab-prompts");
    await wide.page.waitForSelector("#panel-prompts:not([hidden])");
    await wide.page.fill("#prompt-routing", "只在确认目标后执行。");
    await wide.page.click('[data-role="save"][data-kind="routing"]');
    await wide.page.waitForFunction(() => document.getElementById("toast").textContent.includes("路由规范"));
    const promptRequest = fixture.requests.find((item) => item.endpoint === "upper/prompts/save");
    assert.deepEqual(promptRequest.body, {
      kind: "routing",
      content: "只在确认目标后执行。",
      expected_revision: 1,
    });
    assert.equal(fixture.settings.planning_prompt, "");
    await capture(wide.page, "05-prompts.png", {
      area: "prompts",
      note: "路由规范单独保存，编排规范保持内置",
      assertion: "POST upper/prompts/save 只提交 routing，planning_prompt 仍为空",
      request: promptRequest,
    });

    await wide.page.click("#tab-settings");
    await wide.page.waitForSelector("#panel-settings:not([hidden])");
    await wide.page.fill("#field-port", "8790");
    await wide.page.click("#btn-save-settings");
    await wide.page.waitForFunction(() =>
      document.getElementById("settings-save-state").textContent.includes("已保存"),
    );
    assert.equal(fixture.settings.control_port, 8790);
    const savedSettings = fixture.requests.find((item) => item.endpoint === "upper/settings/save").body.settings;
    assert.equal(Object.hasOwn(savedSettings, "routing_provider_id"), false);
    assert.equal(Object.hasOwn(savedSettings, "generation_provider_id"), false);
    const settingsRequest = fixture.requests.find((item) => item.endpoint === "upper/settings/save");
    await capture(wide.page, "06-settings.png", {
      area: "settings",
      note: "保存后重载提示只列出 reload_required 字段",
      assertion: "POST upper/settings/save 返回 reload_required 含 control_port",
      request: settingsRequest,
    });

    await wide.page.click("#tab-records");
    await wide.page.waitForSelector(".record-row");
    await wide.page.click(".record-row");
    await wide.page.waitForSelector("#record-detail:not([hidden])");
    const badges = await wide.page.locator(".badge").allTextContents();
    assert.ok(badges.every((label) => !/执行完成|已完成/.test(label)));
    await capture(wide.page, "07-records-detail.png", {
      area: "records",
      note: "投递阶段与待发段，无任何完成字样或操作按钮",
      assertion: "GET upper/plans/get 返回 phase=injected 且 pending_segments 非空",
      request: fixture.requests.filter((item) => item.endpoint === "upper/plans/get").at(-1),
    });

    await setTheme(wide.page, "dark");
    await wide.page.click("#tab-actions");
    await wide.page.waitForSelector("#panel-actions:not([hidden])");
    assert.ok((await horizontalOverflow(wide.page)) <= 1);
    await capture(wide.page, "08-dark-actions.png", {
      area: "actions",
      note: "暗色主题下动作区无横向溢出",
      assertion: "scrollWidth - clientWidth <= 1",
      request: null,
    });
  } finally {
    await wide.context.close();
  }

  const narrow = await openFakePage(runtime.browser, fixture, { viewport: VIEWPORT_NARROW });
  try {
    await setTheme(narrow.page, "dark");
    await narrow.page.click("#tab-records");
    await narrow.page.waitForSelector(".record-row");
    await narrow.page.click(".record-row");
    await narrow.page.waitForSelector("#record-detail:not([hidden])");
    assert.ok((await horizontalOverflow(narrow.page)) <= 1, "390px must not scroll sideways");
    const tapTarget = await narrow.page.evaluate(
      () => document.getElementById("tab-actions").getBoundingClientRect().height,
    );
    assert.ok(tapTarget >= 40, `touch target ${tapTarget}px is too small`);
    await capture(narrow.page, "09-narrow-dark-records.png", {
      area: "records",
      note: "390px 暗色主题，记录详情纵向堆叠且无横向溢出",
      assertion: "scrollWidth - clientWidth <= 1 且标签高度 >= 40px",
      request: null,
    });
  } finally {
    await narrow.context.close();
  }

  assert.equal(evidence.length, 9);
  assert.ok(evidence.every((entry) => entry.file), "every walkthrough step must produce a screenshot");
});

if (MODE === "real_host" && !process.env.UPPER_HOST_TEST_ACTION_ID) test("real Host page: offline sync preserves the catalog; settings and prompts persist", async (t) => {
  if (!requireRuntime(t)) return;
  const first = await openRealHostPage(runtime.browser);
  const endpoint = `${process.env.UPPER_HOST_URL.replace(/\/$/, "")}/api/v1/plugins/extensions/${PLUGIN_NAME}`;
  try {
    const settings = await first.frame.evaluate(async () => {
      const response = await window.AstrBotPluginPage.apiGet("upper/settings");
      return response;
    });
    assert.equal(typeof settings.revision, "number");
    assert.equal(settings.settings.upper_enabled, false, "use a disposable, feature-off Host");
    assert.equal(settings.runtime.control_state, "stopped");

    const anonymous = await runtime.browser.newContext();
    try {
      for (const path of ["upper/settings", "upper/actions", "upper/prompts", "upper/plans"]) {
        const response = await anonymous.request.get(`${endpoint}/${path}`);
        assert.ok([401, 403].includes(response.status()), `anonymous ${path} must fail`);
      }
      const response = await anonymous.request.post(`${endpoint}/upper/settings/save`, {
        data: { expected_revision: settings.revision, settings: { upper_enabled: true } },
      });
      assert.ok([401, 403].includes(response.status()), "anonymous writes must fail");
    } finally {
      await anonymous.close();
    }

    const readActions = () => first.frame.evaluate(() => window.AstrBotPluginPage.apiGet("upper/actions"));
    const before = await readActions();
    await first.frame.click("#tab-actions");
    const failed = first.page.waitForResponse((r) => r.url().endsWith("/upper/actions/sync") && r.request().method() === "POST");
    await first.frame.click("#btn-sync-actions");
    assert.equal((await failed).status(), 503);
    await first.frame.waitForSelector("#banner:not([hidden])");
    const after = await readActions();
    assert.deepEqual(after.actions, before.actions);
    assert.equal(after.revision, before.revision);

    await first.frame.click("#tab-settings");
    const newTimeout = settings.settings.model_timeout_s === 31 ? "32" : "31";
    await first.frame.fill("#field-timeout", newTimeout);
    await first.frame.click("#btn-save-settings");
    await first.frame.waitForFunction(() => document.querySelector("#settings-save-state").textContent.includes("已保存"));
    await first.page.reload();
    first.frame = await waitRealHostFrame(first.page);
    await first.frame.click("#tab-settings");
    await first.frame.waitForFunction((value) => document.querySelector("#field-timeout").value === value, newTimeout);

    await first.frame.click("#tab-prompts");
    const prompt = `真实 Host 提示词持久化 ${Date.now()}`;
    await first.frame.fill("#prompt-routing", prompt);
    const promptSaved = first.page.waitForResponse((r) => r.url().endsWith("/upper/prompts/save"));
    await first.frame.click('[data-role="save"][data-kind="routing"]');
    assert.equal((await promptSaved).status(), 200);
    await first.page.reload();
    first.frame = await waitRealHostFrame(first.page);
    await first.frame.click("#tab-prompts");
    await first.frame.waitForFunction((value) => document.querySelector("#prompt-routing").value === value, prompt);
    assert.deepEqual(first.errors, []);
    fs.mkdirSync(ARTIFACT_DIR, { recursive: true });
    await first.page.screenshot({ path: path.join(ARTIFACT_DIR, "real-host.png") });
    evidence.push({ file: "real-host.png", area: "real_host", note: "offline sync failure, anonymous refusal and settings/prompt persistence", assertion: "Page→bridge→API→store" });
  } finally {
    fs.mkdirSync(ARTIFACT_DIR, { recursive: true });
    fs.writeFileSync(path.join(ARTIFACT_DIR, "real-host-initial-requests.json"),
      JSON.stringify(first.requests, null, 2));
    await first.context.close();
  }
});

if (MODE === "real_host" && process.env.UPPER_HOST_TEST_ACTION_ID) test("real Host sync and edit, prompts, reload and four viewport/theme combinations", async (t) => {
  if (!requireRuntime(t)) return;
  const actionId = process.env.UPPER_HOST_TEST_ACTION_ID;
  const session = await openRealHostPage(runtime.browser);
  const requests = [];
  session.page.on("response", async (response) => {
    if (!response.url().includes("/upper/")) return;
    requests.push({ url: response.url().split("/upper/")[1], status: response.status(),
      method: response.request().method(), body: response.request().postData() });
  });
  const read = (path) => session.frame.evaluate((path) => window.AstrBotPluginPage.apiGet(path), path);
  async function clickSave(selector, suffix) {
    const saved = session.page.waitForResponse((r) => r.url().endsWith(suffix) && r.request().method() === "POST");
    await session.frame.click(selector);
    const response = await saved;
    assert.equal(response.status(), 200, await response.text());
    await session.frame.waitForSelector("#btn-refresh:not([disabled])");
    return response.json();
  }
  try {
    const name = `真实基础动作 ${Date.now()}`;
    await session.frame.click("#tab-actions");
    const synced = await clickSave("#btn-sync-actions", "/upper/actions/sync");
    const registered = synced.actions.find((item) => item.action_id === actionId);
    assert.ok(registered, `test EX did not register ${actionId}`);
    await session.frame.locator(".action-item-button").filter({ hasText: registered.name }).first().click();
    assert.equal(await session.frame.inputValue("#field-action-id"), actionId);
    await fillAction(session.frame, {name});
    await session.frame.fill("#field-stages", "寻找、对齐、抓取");
    await session.frame.fill("#field-skill", "# 独立说明\n只用于目录验收。\n".repeat(12));
    await session.frame.click("#btn-add-param");
    await session.frame.fill('[data-role="param-name"]', "distance");
    await session.frame.fill('[data-role="param-description"]', "目标距离");
    await session.frame.fill('[data-role="param-unit"]', "m");
    await session.frame.check('[data-role="param-required"]');
    const created = await clickSave("#btn-save-action", "/upper/actions/save");
    let catalog = await read("upper/actions");
    let action = catalog.actions.find((a) => a.action_ref === created.action_ref);
    assert.equal(action.name,name);
    assert.equal(action.parameters[0].unit,"m");
    assert.equal(action.parameters[0].required,true);
    assert.match(action.skill_markdown,/独立说明/);
    await session.frame.fill("#field-description", "修改后的基础动作说明");
    await session.frame.uncheck("#field-enabled");
    await clickSave("#btn-save-action", "/upper/actions/save");
    catalog = await read("upper/actions");
    action = catalog.actions.find((a) => a.action_ref === created.action_ref);
    assert.equal(action.enabled,false);
    assert.equal(action.description,"修改后的基础动作说明");

    const resynced = await clickSave("#btn-sync-actions", "/upper/actions/sync");
    assert.equal(resynced.actions.find((a) => a.action_ref === created.action_ref).name, name);

    await session.frame.click("#tab-prompts");
    for (const kind of ["routing","planning"]) {
      const content=`# ${kind} 公共覆盖\n长中文与 Markdown **验收**。\n`.repeat(15);
      await session.frame.fill(`#prompt-${kind}`,content);
      await clickSave(`[data-role="save"][data-kind="${kind}"]`,"/upper/prompts/save");
      const info=(await read("upper/prompts")).prompts[kind];
      assert.equal(info.effective_content,content);
      assert.equal(info.source,"override");
      assert.match(info.hash,/^[a-f0-9]{64}$/);
      await session.frame.click(`[data-role="preview"][data-kind="${kind}"]`);
      assert.equal(await session.frame.textContent(`#preview-${kind}`),content);
      await session.frame.click(`[data-role="restore"][data-kind="${kind}"]`);
      await session.frame.waitForSelector("#confirm-dialog[open]");
      await clickSave("#confirm-ok","/upper/prompts/save");
      const restored=(await read("upper/prompts")).prompts[kind];
      assert.equal(restored.content,"");
      assert.equal(restored.source,"builtin");
      assert.equal(restored.hash,restored.default_hash);
    }
    const providers=await read("upper/providers");
    for (const provider of providers.providers) {
      assert.ok(!Object.keys(provider).some((key) => /key|secret|token/i.test(key)));
    }
    // Real Host plugin manager unload/reload, not a browser-only refresh.
    const reload=await session.page.evaluate(async (plugin) => {
      const response=await fetch("/api/plugin/reload", {method:"POST",
        headers:{"Content-Type":"application/json", Authorization:`Bearer ${localStorage.getItem("token")}`},
        body:JSON.stringify({name:plugin})});
      return {status:response.status,body:await response.json()};
    },PLUGIN_NAME);
    assert.equal(reload.status,200,JSON.stringify(reload.body));
    assert.equal(reload.body.status,"ok",JSON.stringify(reload.body));
    await session.page.reload();
    session.frame=await waitRealHostFrame(session.page);
    catalog=await read("upper/actions");
    action=catalog.actions.find((a) => a.action_ref===created.action_ref);
    assert.equal(action.name,name);
    assert.equal(action.enabled,false);
    assert.match(action.skill_markdown,/独立说明/);
    for (const width of [1280,390]) {
      await session.page.setViewportSize({width,height:900});
      for (const theme of ["light","dark"]) {
        await setTheme(session.frame,theme);
        await session.frame.click("#tab-actions");
        await session.frame.locator(".action-item").filter({hasText:name}).first().click();
        await session.frame.click("#btn-preview-skill");
        assert.ok((await horizontalOverflow(session.frame))<=1,`${width} ${theme} overflow`);
        await session.frame.locator("#btn-save-action").scrollIntoViewIfNeeded();
        await session.frame.locator("#btn-save-action").focus();
        assert.equal(await session.frame.evaluate(()=>document.activeElement.id),"btn-save-action");
        fs.mkdirSync(ARTIFACT_DIR,{recursive:true});
        const file=`real-host-${width}-${theme}.png`;
        await session.page.screenshot({path:path.join(ARTIFACT_DIR,file)});
        evidence.push({file,area:"real_host",assertion:"real sync/edit/reload, reachable save and no horizontal overflow"});
      }
    }
    assert.deepEqual(session.errors,[]);
    fs.writeFileSync(path.join(ARTIFACT_DIR,"real-host-requests.json"),JSON.stringify(requests,null,2));
  } finally {
    await session.context.close();
  }
});
