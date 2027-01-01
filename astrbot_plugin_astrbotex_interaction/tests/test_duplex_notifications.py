"""Deterministic notification timing, isolation, ownership and reconnect checks."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_astrbotex_interaction.duplex import notifications
from astrbot_plugin_astrbotex_interaction.duplex.doubao import Doubao
from astrbot_plugin_astrbotex_interaction.duplex.host import Host
from astrbot_plugin_astrbotex_interaction.duplex.provider import Event
from astrbot_plugin_astrbotex_interaction.duplex.session import Session
from astrbot_plugin_astrbotex_interaction.duplex.tasks import Tasks
from astrbot_plugin_astrbotex_interaction.task_store import TaskStore
from astrbot_plugin_astrbotex_interaction.tests.test_task_store import authority


def test_notice_wire_and_untagged_audio_chunks():
    async def run():
        provider = Doubao({})
        provider._send = AsyncMock()
        await provider.announce("任务已完成")
        provider._send.assert_awaited_once_with("speech_text_buffer.commit", text="任务已完成")
        provider._read = AsyncMock(side_effect=[
            dict(type="response.output_audio.started", tts_type="chat_tts_text", response_id="n"),
            dict(type="response.output_audio.delta", delta="YWI="),
            dict(type="response.output_audio.done", response_id="n"),
            dict(type="response.output_audio.started", tts_type="default", response_id="a"),
            dict(type="response.output_audio.delta", delta="Y2Q="),
        ])
        assert [await provider.next() for _ in range(5)] == [
            Event("notice_start", response="n"), Event("notice_audio", b"ab", "n"),
            Event("notice_end", response="n"), Event("start", response="a"), Event("audio", b"cd")]
    asyncio.run(run())


def test_message_allowlist():
    for status in ("planning", "executing", "verifying", "unavailable", "waiting_input", "completed"):
        assert not notifications.message(dict(status=status, verified=False, total=2, completed=2))
    for status in ("unverified", "resume_review", "planning_failed", "lease_lost", "canceled"):
        text = notifications.message(dict(status=status, verified=False, text="PRIVATE"))
        assert text and "PRIVATE" not in text and "已完成" not in text
    assert not notifications.message(dict(status="completed", verified=True, total=2, completed=1))


class Rig:
    def __init__(self):
        self.store = TaskStore(":memory:")
        self.auth = authority()
        self.store.bind_route(self.auth, b"peer")
        self.tid = self.store.create(self.auth, "PRIVATE", "create")["task_id"]
        self.window = notifications.DeliveryWindow()
        self.plugin = SimpleNamespace(context=SimpleNamespace(), plugin_config={}, duplex_readers={},
            duplex_event=lambda _: None, _task_authority=lambda _: self.auth,
            task_store=self.store, task_planning_enabled=True, task_peer_id="peer",
            task_robot_id=self.auth.robot_id, _task_peer=lambda robot, route: b"peer")

    async def connect(self, *, expect_task=True):
        self.states, self.incoming = asyncio.Queue(), asyncio.Queue()
        self.sent = []

        async def send(kind, *args, **kwargs):
            self.sent.append(kind)
            if kind == "task":
                self.states.put_nowait(kwargs)

        self.provider = AsyncMock()
        self.provider.next = self.incoming.get
        self.host = Host(self.plugin, send, Tasks(self.plugin, send))
        self.host.record_notice = AsyncMock()
        self.s = Session(self.provider, self.host, send, notices=self.window)
        self.n = self.s.notices
        await self.s.start()
        if expect_task:
            initial = await asyncio.wait_for(self.states.get(), 1)
        else:
            # The watcher does not send its unchanged initial unavailable snapshot.
            await asyncio.sleep(.01)
            assert self.host.tasks.authority == self.auth and self.states.empty()
            initial = self.host.tasks.snapshot()
        await self.frame()
        return initial

    def complete(self):
        self.store.mutate(self.tid, lambda row: row.update(active=False, status="completed",
                          steps=[{"status": "completed"}], last_event_seq=2, completion_evidence_seq=2))

    async def frame(self, near=False):
        await self.s.receive({"type": "input", "near_speech": near}, bytes(640))

    async def notified(self):
        async def wait():
            while not self.provider.announce.await_count:
                await asyncio.sleep(.005)
        await asyncio.wait_for(wait(), 1)
        assert self.provider.announce.await_count == 1
        assert "PRIVATE" not in self.provider.announce.await_args.args[0]

    async def replay(self):
        await self.s._event(Event("notice_start", response="n"))
        await self.s._event(Event("notice_audio", b"ab", "n"))
        await self.s._event(Event("notice_end", response="n"))
        await asyncio.sleep(.015)


@pytest.fixture
def rig(monkeypatch):
    monkeypatch.setattr(notifications, "QUIET", .025)
    r = Rig()
    yield r
    r.store.close()


def test_reconnect_while_pending_and_after_delivery(rig):
    async def run():
        await rig.connect()
        await rig.s.close()
        rig.complete()
        assert (await rig.connect())["verified"]
        await rig.notified()
        await rig.replay()
        rig.host.record_notice.assert_not_awaited()
        for stream in (0, 1, 1):
            await rig.s.receive({"type": "played", "stream": stream}, None)
        await asyncio.sleep(.01)
        rig.host.record_notice.assert_awaited_once()
        assert rig.sent.count("transcript") == 1
        await rig.s.close()
        await rig.connect()
        await asyncio.sleep(.12)
        rig.provider.announce.assert_not_awaited()
        await rig.s.close()
    asyncio.run(run())


@pytest.mark.parametrize("block", ["wrong_peer", "switched_conversation", "expired", "explicit_stop", "spoken_stop",
                                  "queried", "disconnected_owner", "cold_start", "disabled"])
def test_no_stale_or_duplicate_speech(rig, block):
    async def run():
        await rig.connect()
        await rig.frame(True)
        rig.complete()
        state = await asyncio.wait_for(rig.states.get(), 1)
        if block == "wrong_peer":
            rig.plugin._task_peer = lambda *_: b"other"
        elif block == "disabled":
            rig.plugin.task_planning_enabled = False
        elif block == "switched_conversation":
            rig.host.notice_allowed = AsyncMock(return_value=False)
        elif block == "expired":
            rig.window.deadline = 1.
        elif block == "explicit_stop":
            await rig.s.receive({"type": "interrupt"}, None)
        elif block == "spoken_stop":
            await rig.s._event(Event("speech"))
            await rig.s._event(Event("user", "请先别说话了。"))
            assert rig.s.ignored["voice_stop"] == 1
        elif block == "queried":
            rig.n.consumed(state)
            rig.n.observe(state)
        else:
            await rig.s.close()
            if block == "disconnected_owner":
                rig.auth = authority("other")
            else:
                rig.window = notifications.DeliveryWindow()
            assert (await rig.connect(expect_task=False))["status"] == "unavailable"
        await asyncio.sleep(.13)
        rig.provider.announce.assert_not_awaited()
        await rig.s.close()
    asyncio.run(run())


def test_user_confirmation_and_tools_all_precede_notifications(rig):
    async def run():
        await rig.connect()
        await rig.s._event(Event("speech"))
        rig.complete()
        await asyncio.sleep(.08)
        rig.provider.announce.assert_not_awaited()
        await rig.s._event(Event("user", ""))
        rig.s.tool_jobs.add("pending")
        await asyncio.sleep(.08)
        rig.provider.announce.assert_not_awaited()
        rig.host.tasks.pending = ("token", asyncio.get_running_loop().create_future())
        rig.s.tool_jobs.clear()
        await asyncio.sleep(.08)
        rig.provider.announce.assert_not_awaited()
        rig.host.tasks.invalidate()
        await rig.frame()
        await rig.notified()
        await rig.s.close()
    asyncio.run(run())


@pytest.mark.parametrize("phase", ["before_audio", "streaming", "draining", "timeout"])
def test_no_late_audio_or_phantom_history(rig, phase, monkeypatch):
    async def run():
        if phase == "timeout":
            monkeypatch.setattr(notifications, "PLAY_TIMEOUT", .03)
        await rig.connect()
        rig.complete()
        await rig.notified()
        if phase == "timeout":
            await asyncio.sleep(.09)
            assert rig.n.disabled
        else:
            if phase == "streaming":
                await rig.s._event(Event("notice_start", response="n"))
            if phase == "draining":
                await rig.replay()
            await rig.frame(True)
            assert rig.provider.cancel.await_count == int(phase == "streaming")
        rig.sent.clear()
        await rig.replay()
        await rig.s.receive({"type": "played", "stream": rig.s.stream}, None)
        assert not rig.n.awaiting_drain and not rig.s.failed
        assert "output" not in rig.sent and "transcript" not in rig.sent
        rig.host.record_notice.assert_not_awaited()
        await rig.s.close()
    asyncio.run(run())
