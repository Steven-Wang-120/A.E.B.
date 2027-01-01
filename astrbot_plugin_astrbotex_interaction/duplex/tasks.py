"""HostTask admission with a short-lived, single-use operator confirmation."""
import asyncio
import secrets
import uuid

from ..host_tasks import HostTaskOperations
from ..task_models import TaskError, has_completion_evidence
from .host import tool


class Tasks:
    def __init__(self, plugin, send):
        self.plugin, self.send = plugin, send
        self.pending = self.authority = self.task_id = None
        self.changed = asyncio.Event()
        self.latest = {"status": "unavailable"}
        self.notices = None

    def tools(self):
        return [
            tool("robot_task", "提议机器人任务。必须请操作员在 EX 语音页确认，不能代替用户确认。"
                 "review 仅用于用户明确要求复核并恢复时。", {
                     "operation": {"type": "string", "enum": ["create", "update", "cancel", "review"]},
                     "text": {"type": "string", "description": "仅创建或补充任务时提供原始意图"},
                 }, ["operation"]),
            tool("task_status", "查询本会话任务。wait=true 等待下一次进展，最长 15 秒。"
                 "只有 verified=true 表示完成。unverified 表示证据不足，告知用户未核实，本轮不要重复查询。",
                 {"wait": {"type": "boolean"}}, []),
        ]

    def invalidate(self):
        if self.pending:
            self.pending[1].cancel()
            self.pending = None

    def confirm(self, token):
        if self.pending and token == self.pending[0] and not self.pending[1].done():
            self.pending[1].set_result(True)

    def snapshot(self):
        if not self.authority:
            return {"status": "unavailable"}
        store = self.plugin.task_store
        try:
            if not self.task_id:
                self.task_id = store.owned_active(self.authority)["task_id"]
            task = store.authorize(self.task_id, self.authority)
        except TaskError:
            return {"status": "unavailable"}
        status = task["status"]
        verified = bool(status == "completed" and task.get("completion_evidence_seq")
                        and task["steps"] and all(s["status"] == "completed" for s in task["steps"]))
        goal = task.get("current_goal")
        fact = goal and goal.get("last_feedback")
        if status == "executing" and fact and fact["status"] == "succeeded":
            # Receipt persistence and state reconciliation are separate commits.
            status = "verifying" if has_completion_evidence(goal, fact) else "unverified"
        elif status == "completed" and not verified:
            status = "unverified"
        return {"task_id": self.task_id, "status": status,
                "step": task["active_step"], "seq": task["last_event_seq"], "verified": verified,
                "completed": sum(s["status"] == "completed" for s in task["steps"]),
                "total": len(task["steps"])}

    async def watch(self):
        while not self.authority:
            try:
                self.authority = self.plugin._task_authority(self.plugin.duplex_event(uuid.uuid4().hex))
            except TaskError:
                await asyncio.sleep(1)
        with self.plugin.task_store.changes() as committed:
            if self.notices:
                self.notices.resume()
            while True:
                committed.clear()
                state = self.snapshot()
                if state != self.latest:
                    self.latest = state
                    self.changed.set()
                    self.changed = asyncio.Event()
                    await self.send("task", **state)
                    if self.notices:
                        self.notices.observe(state)
                await committed.wait()

    async def invoke(self, name, args):
        if name == "task_status":
            wait = args.get("wait", False)
            # Doubao may quote booleans. Only this read-only option tolerates it.
            if isinstance(wait, str):
                wait = {"true": True, "false": False}.get(wait.strip().lower())
            if set(args) - {"wait"} or type(wait) is not bool:
                raise ValueError("invalid status arguments")
            state = self.snapshot()
            if not wait or state["status"] not in ("planning", "executing", "canceling", "verifying"):
                return state
            now = asyncio.get_running_loop().time
            deadline = now() + 15
            while True:
                try:
                    await asyncio.wait_for(self.changed.wait(), deadline - now())
                except (asyncio.TimeoutError, TimeoutError):
                    return self.snapshot()
                state = self.snapshot()
                # The final receipt can precede finish_planning_turn. Keep the
                # original deadline while EX still sees every intermediate state.
                finalizing = (state["status"] == "planning" and state["total"]
                              and state["completed"] == state["total"])
                if state["status"] != "verifying" and not finalizing:
                    return state
        op = args.get("operation")
        if name != "robot_task" or op not in ("create", "update", "cancel", "review"):
            raise ValueError("invalid operation")
        if op in ("create", "update"):
            text = args.get("text")
            if (set(args) != {"operation", "text"} or not isinstance(text, str)
                    or not 0 < len(text.strip()) <= 1024 or not text.isprintable()):
                raise ValueError("invalid intent")
        elif set(args) != {"operation"}:
            raise ValueError("invalid operation arguments")
        if self.pending:
            return {"error": "pending_confirmation"}
        token = secrets.token_hex(16)
        decision = asyncio.get_running_loop().create_future()
        self.pending = (token, decision)
        try:
            event = self.plugin.duplex_event(token)
            initial = await self.plugin._host_task_context(event, operation=op)
            if decision.cancelled():
                return {"status": "withdrawn"}
            target = None
            if op != "create":
                target = self.plugin.task_store.owned_active(initial.authority)["task_id"]
            await self.send("proposal", token=token, operation=op, text=args.get("text", ""),
                            robot=initial.authority.robot_id, target=target)
            try:
                await asyncio.wait_for(decision, 45)
            except (asyncio.TimeoutError, TimeoutError):
                return {"status": "confirmation_expired"}
            current = await self.plugin._host_task_context(event, operation=op)
            if (self.pending != (token, decision) or current.authority != initial.authority
                    or current.peer != initial.peer or current.ex_session != initial.ex_session
                    or (target and self.plugin.task_store.owned_active(current.authority)["task_id"] != target)):
                return {"error": "binding_changed"}
            result = await HostTaskOperations(self.plugin.task_coordinator).apply(current, args)
            self.authority, self.task_id = current.authority, result["task_id"]
            return self.snapshot()
        finally:
            if self.pending and self.pending[0] == token:
                self.pending = None
                await self.send("proposal", token="")
