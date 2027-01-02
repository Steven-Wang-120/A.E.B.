import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_astrbotex_interaction.duplex.provider import Event
from astrbot_plugin_astrbotex_interaction.duplex.session import Session
from astrbot_plugin_astrbotex_interaction.duplex.turns import TurnPolicy


@pytest.mark.parametrize("text,expected", [
    ("小王，请只回答三个字，没问题。", "unaddressed"),
    ("小李，你觉得豆包的声音好听吗？", "unaddressed"),
    ("老陈帮我拿一下书", "unaddressed"),
    ("妈妈，你看那个机器人。", "unaddressed"),
    ("豆包，帮我问问小王", "accept"),
    ("小心台阶", "accept"),
    ("小王子的作者是谁", "accept"),
    ("停一下，别数了。", "voice_stop"),
    ("请停止播报", "voice_stop"),
    ("等一下，先别讲了。", "voice_stop"),
    ("别数了，请只回答收到", "accept"),
    ("请停止数数并只说收到", "accept"),
    ("取消任务", "accept"),
    ("停", "accept"),
    ("停止运动", "accept"),
    ("停止播报并取消任务", "accept"),
    ("不要再说话了，继续做事", "accept"),
    ("", "empty"),
])
def test_natural_turn(text, expected):
    policy = TurnPolicy()
    assert policy.decide(text, True) == expected
    if expected == "voice_stop":
        assert policy.decide(text, False) == "accept"


def test_direct_address_requires_a_prefix():
    policy = TurnPolicy("豆包， 小王,EX")
    for text in ("豆包，请回答", "你好，小王，请回答", "ex，几点了？"):
        assert policy.decide(text, False) == "accept"
    assert policy.decide("豆包，别数了。", True) == "voice_stop"
    for text in ("你问问豆包", "小李，豆包在说话吗", "下楼拿快递", "example"):
        assert policy.decide(text, False) == "unaddressed"
    for value in ([], ",，", 1):
        with pytest.raises(ValueError):
            TurnPolicy(value)


def test_rejected_transcript_drops_early_audio_tools_and_history_and_next_turn_works():
    async def scenario():
        events = asyncio.Queue()
        host, provider, send = AsyncMock(), AsyncMock(), AsyncMock()
        host.invalidate = Mock()
        host.prepare.return_value = ("", [])
        provider.next = events.get
        session = Session(provider, host, send, wake_words="豆包")
        await session.start()
        try:
            for rid, text in (("a", "给小王的通知"), ("b", "豆包，几点了")):
                events.put_nowait(Event("speech"))
                events.put_nowait(Event("calls", [{"call_id": rid}], rid))
                events.put_nowait(Event("start", response=rid))
                events.put_nowait(Event("audio", rid.encode() * 2, rid))
                await asyncio.sleep(.02)
                assert not host.invoke.await_count
                assert not any(c.args[0] == "output" for c in send.await_args_list)
                events.put_nowait(Event("user", text))
                events.put_nowait(Event("answer", "答复", rid))
                events.put_nowait(Event("end", response=rid))
                if rid == "b":
                    events.put_nowait(Event("calls", [{"call_id": "a"}], "replay"))
                    events.put_nowait(Event("audio", b"late", "a"))
                await asyncio.sleep(.02)
                await session.receive({"type": "played", "stream": 1}, None)
                await asyncio.sleep(.01)
                if rid == "a":
                    host.record.assert_not_awaited()
                    host.invoke.assert_not_awaited()
                    assert all(c.args[0] == "flush" for c in send.await_args_list)
            assert not session.failed and session.ignored["unaddressed"] == 1
            host.record.assert_awaited_once_with("豆包，几点了", "答复")
            host.invoke.assert_awaited_once_with({"call_id": "b"})
            assert [c.args[1] for c in send.await_args_list if c.args[0] == "output"] == [b"bb"]
        finally:
            await session.close()
    asyncio.run(scenario())


def test_recorded_pause_window_holds_until_next_speech_and_has_a_deadline(monkeypatch):
    from astrbot_plugin_astrbotex_interaction.duplex import session as module

    async def scenario():
        clock = [8.4]
        monkeypatch.setattr(module, "monotonic", lambda: clock[0])
        host, provider, send = AsyncMock(), AsyncMock(), AsyncMock()
        host.invalidate = Mock()
        session = Session(provider, host, send)
        async def near(t):
            clock[0] = t
            await session.receive({"type": "input", "near_speech": True}, bytes(640))
        await near(8.4)
        clock[0] = 8.507
        await session._event(Event("user", "还有一件事"))
        await session._event(Event("start", response="old"))
        await session._event(Event("audio", b"old!", "old"))
        await near(8.86)
        assert session.release_at > 9.409
        clock[0] = 9.409
        await session._event(Event("speech"))
        assert not session.early and "old" in session.blocked
        await session._event(Event("user", "继续"))
        assert session.release_at == 0
        await near(10.)
        await session._event(Event("speech"))
        await session._event(Event("user", "未结束"))
        for i in range(1, 16):
            await near(10 + i / 10)
        assert session.release_at == session.hold_limit == 10 + module.MAX_HOLD
        assert not any(c.args[0] == "output" for c in send.await_args_list)
    asyncio.run(scenario())


def test_resumed_voice_suppresses_unplayed_reply_and_pending_tool_then_releases_after_quiet():
    async def scenario():
        events = asyncio.Queue()
        host, provider, send = AsyncMock(), AsyncMock(), AsyncMock()
        host.invalidate = Mock()
        host.prepare.return_value = ("", [])
        provider.next = events.get
        session = Session(provider, host, send)
        await session.start()
        try:
            for rid in ("first", "rest"):
                await session.receive({"type": "input", "near_speech": True}, bytes(640))
                for kind, val in [("speech", None), ("user", rid), ("start", None),
                                  ("audio", b"first" if rid == "first" else b"rest"),
                                  ("answer", rid), ("end", None)]:
                    events.put_nowait(Event(kind, val, rid))
                events.put_nowait(Event("calls", [{"call_id": "repeated"}], rid))
                await asyncio.sleep(.025)
                assert session.early
                assert not any(c.args[0] == "output" for c in send.await_args_list)
                host.invoke.assert_not_awaited()
            before = session.release_at
            await session.receive({"type": "input", "near_speech": True}, bytes(640))
            assert before < session.release_at <= session.hold_limit
            await asyncio.sleep(.74)
            assert session.playing and not session.failed
            assert [c.args[1] for c in send.await_args_list if c.args[0] == "output"] == [b"rest"]
            assert [c.kwargs["text"] for c in send.await_args_list if c.kwargs.get("role") == "assistant"] == ["rest"]
            host.invoke.assert_not_awaited()
            await session.receive({"type": "played", "stream": 1}, None)
            await asyncio.sleep(.01)
            host.record.assert_awaited_once_with("rest", "rest")
        finally:
            await session.close()
    asyncio.run(scenario())
