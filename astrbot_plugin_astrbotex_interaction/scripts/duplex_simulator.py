"""Test-only HostTask rig. Never opens the EX device or control channel."""
import asyncio
import json
from types import SimpleNamespace

from astrbot.api.star import Context
from astrbot.core.provider.entities import LLMResponse

from astrbot_plugin_astrbotex_interaction.main import AstrBotEXPlatformAdapter
from astrbot_plugin_astrbotex_interaction.duplex.provider import Event
from astrbot_plugin_astrbotex_interaction.output_router import PublicOutputRouter
from astrbot_plugin_astrbotex_interaction.task_coordinator import TaskCoordinator
from astrbot_plugin_astrbotex_interaction.task_store import TaskStore
from astrbot_plugin_astrbotex_interaction.tests.test_chat_tasks import OfflineProvider, capabilities
from astrbot_plugin_astrbotex_interaction.tests.test_task_coordinator import FakeDecision, goal_args
from astrbot_plugin_astrbotex_interaction.tests.test_task_store import steps


def check(condition, reason):
    if not condition:
        raise AssertionError(reason)


class Planner(OfflineProvider):
    """Script just the private planning LLM. Exercise the real AstrBot tool dispatcher."""
    async def text_chat(self, **kwargs):
        task = json.loads(kwargs["contexts"][0].content)["task"]
        index = task["active_step"]
        if index == 2:
            # Let the watch loop observe all steps done before the planner closes the task.
            await asyncio.sleep(.15)
        calls = []
        if not task["steps"]:
            calls.append(("save_plan", {"steps": steps(2), "expected_revision": task["plan_revision"]}))
        if index < 2 and not task["current_goal"]:
            calls.append(("submit_current_goal", goal_args(f"step-{index}")))
        calls.append(("finish_planning_turn", {"outcome": "completed" if index == 2 else "waiting_feedback"}))
        return LLMResponse(role="assistant", tools_call_name=[name for name, _ in calls],
                           tools_call_args=[args for _, args in calls],
                           tools_call_ids=[f"{name}-{index}" for name, _ in calls])


class Simulator:
    def __init__(self, plugin, trace, *, unverified=False):
        self.plugin, self.trace = plugin, trace
        self.unverified = unverified
        self.stats = trace.stats
        self.ex = FakeDecision()
        self.job = None
        self.query = False
        self.task_id = None
        self.public = 0
        planner = object.__new__(Planner)

        class Manager:
            async def get_provider_by_id(self, name):
                check(name == "session-provider", "planning_provider")
                return planner

        host = object.__new__(Context)
        host.provider_manager = Manager()
        plugin.context.llm_generate = host.llm_generate
        plugin.context.get_provider_by_id = lambda name: planner if name == "session-provider" else None
        plugin._adapter = AstrBotEXPlatformAdapter({}, {}, asyncio.Queue())
        plugin.task_peer_id = "ex-sim"
        plugin.task_robot_id = "sim-robot"
        plugin.task_provider_id = "session-provider"
        plugin.task_planning_enabled = True
        plugin.plugin_config["duplex_tasks"] = True
        plugin.text_channel = SimpleNamespace(online_peers=lambda: (b"ex-sim",))
        plugin.request_text = self.request
        self.store = plugin.task_store = TaskStore("tasks.sqlite3")
        plugin.task_coordinator = TaskCoordinator(
            self.store, plugin._request_decision, host=plugin.context, provider_id=plugin.task_provider_id,
            router=PublicOutputRouter(self.store, plugin._send_task_message), turn_sync=plugin._sync_task_turn)
        plugin.task_coordinator.start()

    async def request(self, method, payload, *, peer=None, **kwargs):
        check(peer == b"ex-sim", "unexpected_route")
        if method == "decision.capabilities.get":
            return capabilities(self.ex)
        if method == "interaction.task.turn":
            return {"ok": True}
        if method == "interaction.reply":
            self.public += 1
            return {"ok": True}
        if method == "decision.state.get" and self.ex.fact and self.ex.fact["status"] == "succeeded":
            # Model an asynchronous EX state read after the durable receipt.
            await asyncio.sleep(.08)
        return await self.ex("sim-robot", "sim-route", method, payload)

    def proposal(self, msg, controls):
        check(self.job is None and msg["operation"] == "create" and msg["robot"] == "sim-robot",
              "unexpected_proposal")
        check("巡检" in msg["text"] and not self.store.active_tasks() and not self.ex.goals, "task_intent")
        self.job = asyncio.create_task(self.execute(msg["token"], controls))

    def observe(self, msg):
        if msg.get("task_id"):
            check(self.task_id in (None, msg["task_id"]), "task_changed")
            self.task_id = msg["task_id"]
        if msg.get("verified"):
            check(not self.unverified and msg["seq"] == 4 and msg["completed"] == 2, "early_verification")

    def check_worker(self):
        if self.job and self.job.done():
            self.job.result()

    def ready_for_query(self):
        if self.stats["stage"] == "notify_barge":
            start = self.stats.get("notice_pcm_ms")
            if start is None or self.trace.ms() < start + 400:
                return False
        if self.query and isinstance(self.trace.inner, ScriptedVoice):
            self.trace.inner.arm = True
        return self.query

    async def step(self, index):
        with self.store.changes() as changed:
            while True:
                changed.clear()
                active = self.store.active_tasks()
                if active:
                    task, = active
                    if task["status"] == "executing" and not task["turn_id"] and task["active_step"] == index:
                        return task
                await asyncio.wait_for(changed.wait(), 4)

    async def feedback(self, task, status, verified=True):
        fact = self.ex.feedback(task, status, verified=verified)
        handle = self.plugin._handle_decision_feedback
        if fact["event_seq"] == 1:
            bad = await handle(b"other", {"payload": fact}, None)
            check(bad.get("error") == "owner_mismatch" and self.store.cursor("sim-robot", "ex1") == 0,
                  "wrong_peer_accepted")
            self.stats["rejected_peer"] = True
        ack = await handle(b"ex-sim", {"payload": fact}, None)
        check(ack.get("ok") and ack.get("acked_event_seq") == fact["event_seq"], "failed_ack")
        self.stats["acks"] = fact["event_seq"]
        if fact["event_seq"] == 2:
            repeat = await handle(b"ex-sim", {"payload": fact}, None)
            check(repeat == ack, "bad_replay")
            self.stats["replayed"] = True

    async def execute(self, token, controls):
        controls.put({"type": "confirm", "token": "0" * 32 if token != "0" * 32 else "1" * 32})
        await asyncio.sleep(.1)
        check(not self.store.active_tasks() and not self.ex.goals, "wrong_token_accepted")
        self.stats["confirmed"] += 1
        controls.put({"type": "confirm", "token": token})
        controls.put({"type": "confirm", "token": token})
        first = await self.step(0)
        await self.feedback(first, "running")
        await asyncio.sleep(.15)
        await self.feedback(first, "succeeded")
        second = await self.step(1)
        await self.feedback(second, "running")
        self.query = True
        stage = self.stats["stage"]
        if stage.startswith("notify"):
            await asyncio.wait_for(self.trace.first_played.wait(), 15)
            if stage == "notify_playing":
                await asyncio.wait_for(self.trace.reply_started.wait(), 12)
            else:
                await asyncio.sleep(.65)
            await self.feedback(second, "succeeded", verified=not self.unverified)
            return
        await asyncio.wait_for(self.trace.status_requested.wait(), 20)
        await asyncio.sleep(.25)
        self.stats["waiting_at_feedback"] = not any(r["name"] == "task_status" for r in self.stats["returns"])
        await self.feedback(second, "succeeded", verified=not self.unverified)

    async def verify(self):
        check(self.job is not None, "missing_proposal")
        await asyncio.wait_for(self.job, 3)
        task = self.store.get(self.task_id)
        submits = [args for _, _, method, args in self.ex.calls if method == "decision.goal.submit"]
        self.stats["goals"] = len(submits)
        check(len(self.ex.goals) == 2 and [s["step_id"] for s in submits] == ["step-0", "step-1"], "goals")
        check(not self.public and task["last_event_seq"] == 4, "async_order")
        if self.stats["stage"].startswith("notify"):
            self.verify_notification(task)
            return
        check(self.stats["waiting_at_feedback"] and not self.trace.notice, "query_duplicate")
        check(self.stats["calls"] == ["robot_task", "task_status"], "tool_sequence")
        create, status = self.stats["returns"]
        utterances = [answer.strip(" ，,！!。.") for answer in self.trace.answers]
        check(create.get("verified") is False and utterances[0] == "已受理", "early_completion")
        check(any(row[1:] == [1, False] for row in self.stats["task_events"]), "progress_missing")
        if self.unverified:
            check(status.get("status") == "unverified" and status.get("verified") is False
                  and status.get("completed") == 1
                  and task["status"] != "completed" and utterances[-1] == "未核实", "false_success")
            check(self.stats["task_events"][-1] == ["unverified", 1, False], "missing_unverified")
        else:
            check(task["status"] == "completed" and task["completion_evidence_seq"] == 4, "final_state")
            check(status.get("verified") is True and status.get("completed") == 2, "tool_result")
            check(self.stats["task_events"][-1] == ["completed", 2, True], "final_event")
            check(utterances[-1] == "巡检完成", "final_answer")

    def verify_notification(self, task):
        s = self.stats
        check(s["calls"] == ["robot_task"] and s.get("notices") == 1, "unexpected_tool_or_repeat")
        check(s["returns"][0].get("verified") is False and "已受理" in self.trace.answers[0], "admission")
        check(s["result_ms"] <= s["notice_ms"] <= s["notice_pcm_ms"], "notice_order")
        if self.unverified:
            check(task["status"] != "completed" and "未核实" in self.trace.notice, "false_completion")
        else:
            check(task["status"] == "completed" and task["completion_evidence_seq"] == 4
                  and "已完成" in self.trace.notice, "missing_proof")
        if s["stage"] == "notify_barge":
            check(s["notice_pcm_ms"] < s["second_input_ms"] <= s["cut_ms"] < s["second_reply_ms"], "barge")
        else:
            check("cut_ms" not in s and s["notice_ms"] - s["play_ms"][-2] >= 1200, "overlap")
        if s["stage"] == "notify_busy":
            check(s["second_input_ms"] < s["result_ms"] < s["play_ms"][1], "busy_timing")
        if s["stage"] == "notify_playing":
            check(s["second_reply_ms"] <= s["result_ms"] < s["play_ms"][1], "reply_timing")
        if "second_input_ms" in s:
            check(s.get("weather_input") and s.get("weather_answer"), "new_request_ignored")

    async def close(self):
        if self.job:
            self.job.cancel()
            await asyncio.gather(self.job, return_exceptions=True)
        await self.plugin.task_coordinator.close()
        self.store.close()


class ScriptedVoice:
    """Deterministic offline events, for verifying dispatch and timing only."""
    def __init__(self, stage):
        self.stage = stage
        self.events = asyncio.Queue()
        self.turn = 0
        self.arm = True

    async def open(self, instructions, tools):
        check({t["name"] for t in tools} == {"robot_task", "task_status"}, "tool_list")

    async def next(self):
        return await self.events.get()

    async def audio(self, pcm):
        if not self.arm or not any(pcm):
            return
        self.arm = False
        self.turn += 1
        if self.turn == 1:
            name, text = "robot_task", "请创建一个模拟巡检任务，检查两个测试点。"
            args = {"operation": "create", "text": text}
        elif self.stage.startswith("notify"):
            self.events.put_nowait(Event("speech"))
            await asyncio.sleep(.06)
            self.events.put_nowait(Event("user", "请只回答天气晴朗。"))
            for event in (Event("start", response="chat"), Event("audio", b"\x00\x10" * 36000, "chat"),
                          Event("answer", "天气晴朗", "chat"), Event("end", response="chat")):
                self.events.put_nowait(event)
            return
        else:
            name, text = "task_status", "请查询任务状态并等待结果。"
            args = {"wait": True}
        self.events.put_nowait(Event("speech"))
        self.events.put_nowait(Event("user", text))
        self.events.put_nowait(Event("calls", [{"call_id": str(self.turn), "name": name, "arguments": args}]))

    async def results(self, items):
        (key, result), = items
        text = "已受理" if self.turn == 1 else ("巡检完成" if result.get("verified") else "未核实")
        for event in (Event("start", response=key), Event("audio", b"\x00\x10" * 2400, key),
                      Event("answer", text, key), Event("end", response=key)):
            self.events.put_nowait(event)

    async def announce(self, text):
        for event in (Event("notice_start", response="n"), Event("notice_audio", b"\x00\x10" * 48000, "n"),
                      Event("notice_end", response="n")):
            self.events.put_nowait(event)

    async def cancel(self):
        pass

    async def close(self):
        pass
