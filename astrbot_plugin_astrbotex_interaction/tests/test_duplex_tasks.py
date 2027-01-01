import asyncio
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock

import pytest
from astrbot_plugin_astrbotex_interaction.duplex.host import Host
from astrbot_plugin_astrbotex_interaction.duplex.provider import Event
from astrbot_plugin_astrbotex_interaction.duplex.session import Session
from astrbot_plugin_astrbotex_interaction.duplex.tasks import Tasks
from astrbot_plugin_astrbotex_interaction.host_tasks import HostTaskContext
from astrbot_plugin_astrbotex_interaction.task_store import TaskStore
from astrbot_plugin_astrbotex_interaction.tests.test_task_store import authority


def test_success_receipt_alone_cannot_prove_completion():
    evidence = dict(verified=True, goal_id="g", goal_revision=2, succeeded_actions=["pick"])
    fact = dict(status="succeeded", goal_id="g", goal_revision=2, details={"completion_evidence": evidence})
    goal = dict(last_feedback=fact, payload={"completion": {"required_success_actions": ["pick"]}})
    plugin = Mock()
    plugin.task_store.authorize.return_value = dict(status="executing", current_goal=goal,
        last_event_seq=4, active_step=0, steps=[{"status": "awaiting_review"}])
    tasks = Tasks(plugin, AsyncMock())
    tasks.authority, tasks.task_id = authority(), "current"
    assert tasks.snapshot()["status"] == "verifying" and not tasks.snapshot()["verified"]
    for bad in (dict(goal_id="other"), dict(goal_revision=True), dict(verified=False),
                dict(succeeded_actions=["different"]), dict(succeeded_actions=[{}])):
        fact["details"]["completion_evidence"] = dict(evidence, **bad)
        assert tasks.snapshot()["status"] == "unverified" and not tasks.snapshot()["verified"]
    plugin.task_store.authorize.return_value["status"] = "resume_review"
    assert tasks.snapshot()["status"] == "resume_review"


def test_status_read_only_boolean_compatibility():
    async def run():
        tasks = Tasks(Mock(), AsyncMock())
        tasks.task_id = "current"
        tasks.snapshot = Mock(return_value={"status": "executing"})
        tasks.changed = Mock(wait=AsyncMock())
        for value in (True, "True", "true", " TRUE "):
            await tasks.invoke("task_status", {"wait": value})
        assert tasks.changed.wait.await_count == 4
        for value in (False, "false", "False"):
            await tasks.invoke("task_status", {"wait": value})
        assert tasks.changed.wait.await_count == 4
        for args in ({"wait": 1}, {"wait": "yes"}, {"wait": None}, {"wait": []},
                     {"wait": "true", "task_id": "other"}):
            with pytest.raises(ValueError):
                await tasks.invoke("task_status", args)
        with pytest.raises(ValueError):
            await tasks.invoke("robot_task", {"operation": "cancel", "wait": "true"})

    asyncio.run(run())


def test_wait_does_not_consume_final_planning_transition():
    async def run():
        tasks = Tasks(Mock(), AsyncMock())
        tasks.snapshot = Mock(side_effect=[
            {"status": "executing", "completed": 1, "total": 2},
            {"status": "verifying", "completed": 1, "total": 2},
            {"status": "planning", "completed": 2, "total": 2},
            {"status": "completed", "verified": True},
        ])
        tasks.changed = Mock(wait=AsyncMock())
        state = await tasks.invoke("task_status", {"wait": "True"})
        assert state["verified"] and tasks.changed.wait.await_count == 3
        for status in ("unavailable", "completed", "unverified", "canceled", "waiting_input", "resume_review"):
            tasks.snapshot = Mock(return_value={"status": status})
            assert (await tasks.invoke("task_status", {"wait": True}))["status"] == status
        assert tasks.changed.wait.await_count == 3

    asyncio.run(run())


def test_interruption_revokes_operator_token():
    async def run():
        plugin = Mock()
        plugin._host_task_context = AsyncMock(return_value=HostTaskContext(authority(), b"peer", "m1", "s", 1, "p"))
        send = AsyncMock()
        tasks = Tasks(plugin, send)
        job = asyncio.create_task(tasks.invoke("robot_task", {"operation": "create", "text": "模拟任务"}))
        await asyncio.sleep(.01)
        token = send.await_args.kwargs["token"]
        tasks.invalidate()
        tasks.confirm(token)
        with pytest.raises(asyncio.CancelledError):
            await job
        plugin.task_coordinator.wake.assert_not_called()
        assert not tasks.pending
    asyncio.run(run())


def test_expired_operator_confirmation_is_not_reusable(monkeypatch):
    async def run():
        plugin = Mock()
        plugin._host_task_context = AsyncMock(return_value=HostTaskContext(authority(), b"peer", "m1", "s", 1, "p"))
        send = AsyncMock()
        tasks = Tasks(plugin, send)

        async def expire(future, timeout):
            assert timeout == 45
            future.cancel()
            raise asyncio.TimeoutError

        monkeypatch.setattr(asyncio, "wait_for", expire)
        result = await tasks.invoke("robot_task", {"operation": "create", "text": "测试"})
        assert result == {"status": "confirmation_expired"}
        token = send.await_args_list[0].kwargs["token"]
        assert token and send.await_args.kwargs["token"] == ""
        tasks.confirm(token)
        assert tasks.pending is None
        plugin.task_coordinator.wake.assert_not_called()
        plugin.task_store.create.assert_not_called()

    asyncio.run(run())


def test_interrupted_wait_keeps_ex_events_but_drops_stale_voice_result():
    async def run():
        store = TaskStore(":memory:")
        auth = authority()
        store.bind_route(auth, b"peer")
        tid = store.create(auth, "模拟巡检", "create")["task_id"]
        store.mutate(tid, lambda task: task.update(status="executing"))
        plugin = SimpleNamespace(context=SimpleNamespace(), plugin_config={}, duplex_readers={},
                                 task_store=store, duplex_event=lambda _: None, _task_authority=lambda _: auth)
        states, events, replies = asyncio.Queue(), asyncio.Queue(), asyncio.Queue()
        waiting, resolved = asyncio.Event(), asyncio.Event()

        async def send(kind, *args, **fields):
            if kind == "task":
                states.put_nowait(fields)

        class ObservedHost(Host):
            async def invoke(self, call):
                if call["call_id"] == "old":
                    waiting.set()
                    result = await super().invoke(call)
                    resolved.set()
                    return result
                return await super().invoke(call)

        provider = AsyncMock()
        provider.next = events.get
        provider.results = replies.put
        host = ObservedHost(plugin, send, Tasks(plugin, send))
        session = Session(provider, host, send)

        def query(key):
            events.put_nowait(Event("speech"))
            events.put_nowait(Event("user", "请查询巡检结果。"))
            events.put_nowait(Event("calls", [{"call_id": key, "name": "task_status",
                                               "arguments": {"wait": True}}]))

        try:
            await session.start()
            assert (await states.get())["status"] == "executing"
            query("old")
            await waiting.wait()
            await session.receive({"type": "interrupt"}, None)
            store.mutate(tid, lambda task: task.update(status="completed", active=False, last_event_seq=4,
                         completion_evidence_seq=4, steps=[{"status": "completed"}]))
            assert (await states.get())["verified"]
            await resolved.wait()
            query("new")
            (call_id, state), = await replies.get()
            assert call_id == "new" and state["verified"] and state["task_id"] == tid
            assert replies.empty()
            provider.cancel.assert_awaited_once()
        finally:
            await session.close()
            store.close()

    asyncio.run(asyncio.wait_for(run(), 3))


def test_status_timeout_returns_fresh_snapshot_without_extending_budget(monkeypatch):
    async def run():
        tasks = Tasks(Mock(), AsyncMock())
        tasks.snapshot = Mock(side_effect=[
            {"status": "executing"},
            {"status": "verifying"},
            {"status": "verifying", "verified": False, "seq": 4},
        ])
        budgets = []

        async def wait_for(event, timeout):
            event.close()
            budgets.append(timeout)
            if len(budgets) == 2:
                raise asyncio.TimeoutError
            await asyncio.sleep(.01)

        monkeypatch.setattr(asyncio, "wait_for", wait_for)
        result = await tasks.invoke("task_status", {"wait": True})
        assert result["seq"] == 4 and not result["verified"]
        assert 0 < budgets[1] < budgets[0] <= 15

    asyncio.run(run())


def test_admission_feedback_and_reconnect():
    async def run():
        store = TaskStore(":memory:")
        auth = authority()
        store.bind_route(auth, b"peer")
        plugin = Mock(task_store=store)
        plugin.task_coordinator.store = store
        plugin._task_authority.return_value = auth
        plugin._host_task_context = AsyncMock(return_value=HostTaskContext(auth, b"peer", "m1", "s", 1, "p"))
        send = AsyncMock()
        tasks = Tasks(plugin, send)
        intent = {"operation": "create", "text": "模拟任务"}
        with pytest.raises(ValueError):
            await tasks.invoke("robot_task", dict(intent, robot="other"))
        job = asyncio.create_task(tasks.invoke("robot_task", intent))
        await asyncio.sleep(.01)
        token = send.await_args.kwargs["token"]
        tasks.confirm("wrong")
        assert not store.active_tasks()
        tasks.confirm(token)
        tasks.confirm(token)
        result = await job
        assert result["status"] == "planning" and not result["verified"]
        plugin.task_coordinator.wake.assert_called_once()
        resumed = Tasks(plugin, send)
        watcher = asyncio.create_task(resumed.watch())
        await asyncio.sleep(.01)
        assert resumed.task_id == result["task_id"]
        waiting = asyncio.create_task(resumed.invoke("task_status", {"wait": True}))
        await asyncio.sleep(.01)
        store.mutate(resumed.task_id, lambda t: t.update(status="completed", active=False))
        assert (await asyncio.wait_for(waiting, 2))["status"] == "unverified"
        store.mutate(resumed.task_id, lambda t: t.update(completion_evidence_seq=3, steps=[{"status": "completed"}]))
        assert resumed.snapshot()["verified"]
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        store.close()
    asyncio.run(run())
