"""One short-lived, owner-scoped notification slot per duplex listener."""
import asyncio
from dataclasses import dataclass, field
from time import monotonic

from ..task_models import TaskError

QUIET = 1.25
TTL = 60.
PLAY_TIMEOUT = 12.


def message(state):
    status = state.get("status")
    if status == "completed" and state.get("verified") is True:
        count = state.get("total")
        if type(count) is int and 0 < count == state.get("completed"):
            return f"任务已完成，全部{count}个步骤都已核实。"
    return {
        "unverified": "任务结果还未核实，请查看任务状态。",
        "resume_review": "任务需要人工复核，请查看任务状态。",
        "lease_lost": "任务连接异常，请检查执行状态。",
        "planning_failed": "任务规划失败，请查看任务状态。",
        "canceled": "任务已取消，请另外确认设备状态。",
    }.get(status)


@dataclass
class DeliveryWindow:
    """Shared across short EX reconnects, never persisted or replayed at startup."""
    owner: tuple | None = None
    task: str | None = None
    reported: set = field(default_factory=set)
    deadline: float = 0.
    detached: float = 0.


class Notifications:
    def __init__(self, session, window):
        self.session = session
        self.quiet = getattr(session.host, "config", {}).get("duplex_notice_quiet_ms", QUIET * 1000) / 1000
        self.host = session.host
        self.tasks = self.host.tasks
        self.window = window
        self.signal = asyncio.Event()
        self.pending = self.active = None
        self.started = self.speaking = self.disabled = False
        self.last_voice = monotonic()
        self.last_input = 0.
        self.response = None
        self.peer = self.tasks.plugin.task_peer_id
        self.attached = False
        self.awaiting_drain = False

    def owner(self):
        return (self.tasks.authority, self.peer, self.host.cid)

    def resume(self):
        w = self.window
        if w.owner == self.owner() and w.task and w.detached and monotonic() - w.detached < TTL:
            # Prefer a newer live task. Only the previous owner may recover
            # a completion that arrived while EX was briefly disconnected.
            if not self.tasks.snapshot().get("task_id"):
                self.tasks.task_id = w.task
                w.deadline = w.deadline or w.detached + TTL
        else:
            w.task = w.owner = None
            w.deadline = 0.
            w.reported.clear()
        w.detached = 0.

    def detach(self):
        if self.tasks.authority and self.window.task == self.tasks.task_id:
            self.window.owner = self.owner()
            self.window.detached = monotonic()

    def observe(self, state):
        w = self.window
        tid = state.get("task_id")
        self.pending = None
        if not tid:
            return
        status = state["status"]
        if tid != w.task or (not self.attached and self.owner() != w.owner):
            w.task, w.owner, w.deadline = tid, self.owner(), 0.
            w.reported.clear()
            # Never read an old terminal snapshot aloud on initial attachment.
            if message(state):
                w.reported.add(status)
        self.attached = True
        w.owner = self.owner()
        if not message(state):
            w.deadline = 0.
        elif status not in w.reported:
            w.deadline = w.deadline or monotonic() + TTL
            self.pending = (tid, status)
            self.signal.set()

    def consumed(self, state):
        if isinstance(state, dict) and state.get("task_id") == self.window.task and message(state):
            self.window.reported.add(state["status"])
            self.pending = None

    def dismiss(self):
        if self.pending:
            self.window.reported.add(self.pending[1])
            self.pending = None

    def cut(self):
        if self.active and not self.started:
            # This API does not echo our request ID. Until the tagged stream
            # drains, its late start could otherwise be mistaken for a new one.
            self.awaiting_drain = True
        self.active = self.response = None
        self.started = False
        self.last_voice = monotonic()

    def input(self, frame, near):
        self.last_input = monotonic()
        # EX normally sends post-AEC VAD. A legacy/virtual device may omit it.
        if near is None:
            pcm = memoryview(frame).cast("h")
            near = bool(pcm) and (max(pcm) >= 640 or min(pcm) <= -640)
        if near is True:
            self.last_voice = self.last_input
            return self.active is not None
        return False

    def idle(self):
        s = self.session
        now = monotonic()
        return (not self.speaking and not s.user and not s.early and not self.tasks.pending
                and not self.awaiting_drain and not s.tool_jobs
                and not (s.playing and not s.played) and not s.closing
                and now - self.last_voice >= self.quiet and now - self.last_input < .5)

    def current(self, key):
        auth = self.tasks.authority
        plugin = self.tasks.plugin
        if (not auth or plugin.task_peer_id != self.peer or plugin.task_robot_id != auth.robot_id
                or not plugin.task_planning_enabled):
            return None
        try:
            if plugin._task_peer(auth.robot_id, auth.route_ref) != self.peer.encode():
                return None
        except TaskError:
            return None
        state = self.tasks.snapshot()
        if (state.get("task_id"), state.get("status")) == key:
            return message(state)
        return None

    async def run(self):
        while True:
            await self.signal.wait()
            self.signal.clear()
            while self.pending or self.active:
                if self.active:
                    if monotonic() >= self.timeout:
                        self.disabled = True
                        await self.session._cut()
                        return
                    if not self.current(self.active):
                        await self.session._cut()
                elif monotonic() >= self.window.deadline:
                    self.dismiss()
                elif self.idle():
                    key = self.pending
                    try:
                        allowed = await asyncio.wait_for(self.host.notice_allowed(), 2)
                    except Exception:
                        allowed = False
                    if key != self.pending or not self.idle():
                        continue
                    text = self.current(key)
                    if not text or not allowed or self.disabled or monotonic() >= self.window.deadline:
                        self.dismiss()
                        continue
                    # Consume before sending. A lost ack must not result in two
                    # announcements or bind delayed audio to a later notification.
                    self.dismiss()
                    self.active, self.text = key, text
                    self.session.decision = None
                    self.timeout = monotonic() + PLAY_TIMEOUT
                    try:
                        await asyncio.wait_for(self.session.provider.announce(text), 2)
                    except Exception:
                        self.disabled = True
                        if self.active:
                            await self.session._cut()
                        return
                await asyncio.sleep(.05)

    async def audio(self, event):
        if not self.active:
            if event.kind == "notice_end":
                self.awaiting_drain = False
            return
        s = self.session
        if event.kind == "notice_start" and not self.started:
            if not self.idle() or not self.current(self.active):
                self.cut()
                return
            self.started = True
            self.response = event.response
            s._begin_audio(event.response)
        elif self.started and self.response == event.response and not s.finished:
            if event.kind == "notice_audio":
                s._enqueue(event.value)
            elif event.kind == "notice_end":
                s.finished = True
                s.frames.put_nowait(None)

    async def played(self):
        text = self.text
        self.cut()
        await self.session.send("transcript", role="assistant", text=text, source="task")
        self.session._spawn(self.host.record_notice(text))
