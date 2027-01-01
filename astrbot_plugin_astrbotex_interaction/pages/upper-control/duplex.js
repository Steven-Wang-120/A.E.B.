/** Only explicit test clicks use the billable model route. Polls are read-only. */
export function duplexPanel({apiGet, apiPost, askConfirm, setSaveState}) {
  const el = name => document.getElementById("dx-" + name);
  const text = (name, value) => { el(name).textContent = value; };
  const badge = (name, value, tone = "unknown") => {
    text(name, value);
    el(name).dataset.state = tone;
  };
  const endpoint = "upper/duplex";
  let saved, active = false, busy = false, pending = false, generation = 0;
  let locked = false, stale = false, unavailable = false, timer, lastEvents;
  const feedback = (msg, tone) => setSaveState(el("save-state"), msg, tone);
  const result = (msg, tone) => setSaveState(el("test-result"), msg, tone);
  const errors = {
    busy: "已有会话或测试进行中", cooldown: "请间隔 5 秒再试", missing_key: "请先配置 API Key",
    timeout: "模型握手超时，请检查 A.E.B 网络与服务状态。不会自动重试。", auth: "认证失败，请检查 API Key 和服务权限",
    rejected: "未能建立会话，请检查网络、模型、音色与授权"
  };

  function fields() {
    return Object.keys(saved.settings).filter(k => el(k.slice(7)));
  }

  function patch() {
    const changes = {};
    for (const key of fields()) {
      const input = el(key.slice(7));
      const value = input.type === "checkbox" ? input.checked
        : input.type === "number" ? input.value === "" ? -1 : Number(input.value)
        : input.value.trim();
      if (value !== saved.settings[key]) changes[key] = value;
    }
    const old = saved.settings.duplex_disabled_readers || [];
    const disabled = new Set(old);
    for (const box of el("readers").querySelectorAll("input")) {
      if (box.checked) disabled.delete(box.value);
      else disabled.add(box.value);
    }
    if (disabled.size !== old.length || old.some(id => !disabled.has(id))) {
      changes.duplex_disabled_readers = [...disabled];
    }
    if (el("clear").checked) changes.duplex_api_key = "";
    else if (el("key").value) changes.duplex_api_key = el("key").value;
    return changes;
  }

  function dirty() {
    return !!saved && Object.keys(patch()).length > 0;
  }

  function linkage() {
    el("fields").disabled = busy || !saved;
    const blocked = busy || !saved || locked || stale || unavailable;
    el("save").disabled = blocked || !dirty();
    el("test").disabled = blocked;
    el("task_notifications").disabled = !el("tasks").checked;
    el("notice_quiet_ms").disabled = !el("tasks").checked || !el("task_notifications").checked;
    el("key").disabled = el("clear").checked;
    el("refresh").disabled = busy;
    const alert = unavailable ? "暂时无法读取会话状态。已保留输入，恢复后可继续操作。"
      : stale ? "其他页面已更新配置。请保留所需草稿，再用顶部刷新重新载入。"
      : locked ? "对话进行中。请先在 EX 停止对话再测试或保存。"
      : saved?.reload_required ? "监听设置已更改，重载 A.E.B 插件后生效。" : "";
    el("alert").hidden = !alert;
    setSaveState(el("alert"), alert, "warn");
  }

  function hydrate(data) {
    saved = data;
    stale = false;
    const {settings, readers, personas, providers, credential} = data;
    const choices = (id, list, first) => {
      const value = settings["duplex_" + id];
      const options = list.map(x => new Option(x === "doubao" ? "豆包 · " + x : x, x));
      if (first) options.unshift(new Option(first, ""));
      if (value && !list.includes(value)) options.push(new Option(value + "（不可用）", value));
      el(id).replaceChildren(...options);
    };
    choices("provider", providers);
    choices("persona", personas, "跟随 AstrBot");
    for (const key of fields()) {
      const input = el(key.slice(7)), value = settings[key];
      if (input.type === "checkbox") input.checked = value;
      else input.value = input.type === "number" && value === -1 ? "" : value;
    }
    text("key-label", "API Key · " + ({config: "已保存在 A.E.B", env: "来自环境变量", missing: "未配置"})[credential]);
    el("key").value = "";
    el("clear").checked = false;
    el("clear-row").hidden = credential !== "config";
    text("readers", readers.length ? "" : "暂无插件注册只读工具");
    for (const name of readers) {
      const label = document.createElement("label"), box = document.createElement("input");
      label.className = "field-inline label-inline";
      box.type = "checkbox";
      box.className = "checkbox";
      box.value = name;
      box.checked = !settings.duplex_disabled_readers.includes(name);
      label.append(box, name);
      el("readers").append(label);
    }
    feedback("保存后，下次会话使用新设置。");
  }

  function runtime(r) {
    locked = ["connecting", "connected"].includes(r.phase);
    badge("listener", {listening: "监听中", failed: "监听失败", disabled: "监听关闭"}[r.listener],
      r.listener === "listening" ? "ok" : r.listener === "failed" ? "bad" : "unknown");
    badge("peer", locked ? "EX 已连接" : "EX 未连接", locked ? "ok" : "unknown");
    badge("cloud", r.phase === "connected" ? "模型在线" : locked ? "模型连接中" : "模型状态未知",
      r.phase === "connected" ? "ok" : "unknown");
    text("endpoint", r.endpoint || "尚未监听");
    for (const [id, present] of [["server", r.server_key], ["client", r.peer_key]]) {
      badge(id, present ? "已配置" : "未配置", present ? "ok" : "warn");
    }
    const m = r.metrics;
    text("session", r.phase === "idle" ? "暂无会话" :
      [locked ? "当前会话" : "上次会话", m.model, r.persona, r.elapsed + " 秒"].filter(Boolean).join(" · "));
    const seconds = ms => (ms / 1000).toFixed(1) + " s";
    text("audio", m.input_ms == null ? "—" : seconds(m.input_ms) + " / " + seconds(m.output_ms));
    text("latency", m.first_audio_ms == null ? "—" : m.first_audio_ms + " ms");
    const total = m.total_tokens ?? (m.input_tokens != null && m.output_tokens != null ? m.input_tokens + m.output_tokens : null);
    text("tokens", total == null ? "—" : total.toLocaleString("zh-CN"));
    text("token-detail", m.input_tokens == null && m.output_tokens == null ?
      total == null ? "厂商尚未上报" : "厂商仅上报总量" : "输入 " + (m.input_tokens ?? "—") + " · 输出 " + (m.output_tokens ?? "—"));
    text("cost", m.cost_cny == null ? "—" : "¥ " + m.cost_cny.toFixed(6));
    text("cost-note", !m.model ? "按会话开始时的单价估算" : !m.priced ? "该会话未设置单价" :
      m.cost_cny == null ? "等待输入和输出 Token" : m.cost_unit === "minute" ? "按音频分钟估算" : "按已上报 Token 估算");
    const signature = JSON.stringify(r.events);
    if (signature === lastEvents) return;
    lastEvents = signature;
    text("events", r.events.length ? "" : "暂无会话事件");
    for (const event of r.events) {
      const row = document.createElement("div");
      for (const part of [new Date(event.at).toLocaleTimeString("zh-CN", {hour12:false}), event.kind, event.detail]) {
        const span = document.createElement("span");
        span.textContent = part;
        row.append(span);
      }
      el("events").append(row);
    }
  }

  async function refresh() {
    if (!active || busy || pending || document.hidden) return;
    const id = generation;
    pending = true;
    try {
      const response = await apiGet(endpoint);
      if (id !== generation || busy) return;
      unavailable = !response.ok;
      if (unavailable) {
        linkage();
        for (const id of ["listener", "peer", "cloud"]) badge(id, "状态未知");
        text("session", "读取失败，请刷新状态");
        text("events", "未获取当前会话事件");
        lastEvents = undefined;
        for (const id of ["audio", "latency", "tokens", "token-detail", "cost", "cost-note", "server", "client", "endpoint"]) text(id, "—");
        return;
      }
      if (!saved || (!dirty() && saved.revision === response.data.revision &&
          (JSON.stringify(saved.readers) !== JSON.stringify(response.data.readers) ||
           JSON.stringify(saved.personas) !== JSON.stringify(response.data.personas)))) {
        hydrate(response.data);
      }
      stale = response.data.revision !== saved.revision;
      runtime(response.data.runtime);
      linkage();
    } finally {
      pending = false;
    }
  }

  async function submit(test) {
    if (!saved || busy || locked || stale || unavailable || !el("form").reportValidity()) return;
    const revision = saved.revision;
    if (test && !await askConfirm({title: "测试模型连接？", body: "按当前输入建立一次云会话后关闭，可能计费。不保存设置，不传音频、历史或工具。", okText: "开始测试"})) return;
    if (!test && el("clear").checked && !await askConfirm({title: "清除已保存的密钥？", body: "清除后仅使用 A.E.B 环境变量。", okText: "清除并保存", danger: true})) return;
    // A status refresh can finish while the confirmation dialog is open.
    if (busy || locked || stale || unavailable || saved?.revision !== revision) return;
    const payload = {revision, settings: patch()};
    const show = test ? result : feedback;
    busy = true;
    generation++;
    document.getElementById("btn-refresh").disabled = true;
    linkage();
    show(test ? "正在建立测试会话…" : "正在保存…");
    try {
      const response = await apiPost(endpoint + (test ? "/test" : "/save"), payload);
      if (!response.ok) {
        const error = response.error;
        stale = error.code === "revision_conflict";
        show(["invalid_request", "revision_conflict"].includes(error.code) ? error.detail : error.message, "bad");
      } else if (test) {
        const {result: code, latency_ms: ms} = response.data;
        show(code === "ok" ? "模型握手通过 · " + ms + " ms" : errors[code] || "测试失败", code === "ok" ? "ok" : "bad");
      } else {
        result("");
        hydrate(response.data);
        runtime(response.data.runtime);
        feedback(response.data.reload_required ? "已保存，请重载插件。" : "已保存，下次会话生效。", "ok");
      }
    } finally {
      busy = false;
      document.getElementById("btn-refresh").disabled = false;
      linkage();
    }
  }

  function reset() {
    generation++;
    saved = null;
    locked = stale = unavailable = false;
    lastEvents = undefined;
    text("events", "正在读取会话事件…");
    el("key").value = "";
    result("");
    linkage();
    if (active) refresh();
  }

  function activate(selected) {
    active = selected;
    clearInterval(timer);
    if (active) {
      refresh();
      timer = setInterval(refresh, 3000);
    }
  }
  el("refresh").addEventListener("click", refresh);
  el("form").addEventListener("submit", event => { event.preventDefault(); submit(false); });
  el("form").addEventListener("input", () => {
    result("");
    if (el("clear").checked) el("key").value = "";
    feedback(dirty() ? "有未保存的修改" : "");
    linkage();
  });
  el("test").addEventListener("click", () => submit(true));
  document.addEventListener("visibilitychange", refresh);
  return {dirty, activate, reset};
}
