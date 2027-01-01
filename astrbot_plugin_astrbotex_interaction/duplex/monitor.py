"""Session counters. Never keep PCM, tool payloads, proposal tokens or full provider events."""
import os
from collections import deque
from time import monotonic, time


class Monitor:
    def __init__(self):
        self.events = deque(maxlen=64)
        self.phase = "idle"
        self.reset({})

    def reset(self, config):
        self.events.clear()
        self.started = monotonic()
        self.elapsed = 0
        self.input_ms = self.output_bytes = 0
        self.final_at = self.first_ms = None
        self.responses = {}
        self.tokens = {}
        self.totals = {}
        self.debug = config.get("duplex_debug_text") is True
        self.model = config.get("duplex_model", "1.2.6.1")
        self.persona = ""
        self.pricing = (config.get("duplex_billing_unit", "minute"),
                        config.get("duplex_input_rate", -1), config.get("duplex_output_rate", -1))
        self.secrets = [s for s in (config.get("duplex_api_key"), os.getenv("DOUBAO_DUPLEX_API_KEY"),
                                    os.getenv("AEB_DUPLEX_SECRET"), config.get("routing_api_key"))
                        if self.debug and s]

    def begin(self, config):
        self.reset(config)
        self.phase = "connecting"
        self.event("连接", "EX 已认证，正在建立模型会话")

    def end(self, reason):
        self.elapsed = round(monotonic() - self.started, 1)
        self.phase = "closed"
        self.event("断开", reason)
        self.secrets.clear()

    def event(self, kind, detail):
        self.events.appendleft({"at": int(time() * 1000), "kind": kind, "detail": str(detail)[:200]})

    def tool(self, name, result):
        # Never include tool arguments or arbitrary response text in the log.
        outcome = "已返回"
        if isinstance(result, dict):
            if "error" in result:
                outcome = "调用失败"
            elif name == "robot_task":
                if result.get("status") == "confirmation_expired":
                    outcome = "确认已超时，未提交操作"
                elif result.get("status") == "withdrawn":
                    outcome = "提议已撤回，未提交操作"
        self.event("工具", f"{name} · {outcome}")

    def sent(self, kind, data, fields):
        if kind == "output":
            self.output_bytes += len(data[0])
            if self.final_at is not None:
                self.first_ms = round(1000 * (monotonic() - self.final_at))
                self.final_at = None
        elif kind == "flush":
            self.final_at = None
        elif kind == "transcript":
            user = fields.get("role") == "user"
            if user:
                self.final_at = monotonic()
            label = "用户" if user else "任务通知" if fields.get("source") == "task" else "助手"
            text = fields.get("text", "") if self.debug else "已接收 · 正文未记录"
            for secret in self.secrets:
                text = text.replace(secret, "[已隐藏]")
            self.event(label, text)
        elif kind == "task":
            self.event("任务", "{} · {} · {}/{}".format(
                fields.get("task_id", ""), "已核实" if fields.get("verified") else fields.get("status"),
                fields.get("completed", 0), fields.get("total", 0)))
        elif kind == "proposal":
            self.event("提议", fields.get("operation") or "已失效")

    def usage(self, usage, response_id):
        # Response-level snapshots replace one another. Unscoped reports are
        # treated as session snapshots, never added to response totals.
        values = {k: v for k, v in usage.items() if k in ("input_tokens", "output_tokens", "total_tokens")
                  and type(v) is int and 0 <= v <= 10**12}
        if not values:
            return
        if not response_id:
            self.tokens = values
            return
        key = str(response_id)[:128]
        old = self.responses.get(key, {})
        if not old and len(self.responses) >= 4096:
            self.responses.pop(next(iter(self.responses)))
        self.responses[key] = {**old, **values}
        for name, count in values.items():
            self.totals[name] = self.totals.get(name, 0) + count - old.get(name, 0)
        self.tokens = self.totals.copy()

    def metrics(self):
        unit, up, down = self.pricing
        output_ms = self.output_bytes // 48
        cost = None
        if up >= 0 and down >= 0:
            if unit == "minute":
                cost = (self.input_ms * up + output_ms * down) / 60000
            elif "input_tokens" in self.tokens and "output_tokens" in self.tokens:
                cost = (self.tokens["input_tokens"] * up + self.tokens["output_tokens"] * down) / 1e6
        return dict(input_ms=self.input_ms, output_ms=output_ms, first_audio_ms=self.first_ms,
                    **self.tokens, cost_cny=round(cost, 6) if cost is not None else None,
                    cost_unit=unit, priced=up >= 0 and down >= 0, model=self.model)

    def status(self):
        active = self.phase in ("connecting", "connected")
        return dict(phase=self.phase, persona=self.persona, events=list(self.events),
                    elapsed=round(monotonic() - self.started) if active else self.elapsed,
                    metrics=self.metrics() if self.phase != "idle" else {})
