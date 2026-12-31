import asyncio
from unittest.mock import Mock, AsyncMock

import pytest
from astrbot_plugin_astrbotex_interaction.duplex.tasks import Tasks
from astrbot_plugin_astrbotex_interaction.host_tasks import HostTaskContext
from astrbot_plugin_astrbotex_interaction.task_store import TaskStore
from astrbot_plugin_astrbotex_interaction.tests.test_task_store import authority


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
