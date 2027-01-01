import asyncio
from unittest.mock import AsyncMock, Mock
import pytest

from astrbot_plugin_astrbotex_interaction.duplex.provider import Event, create, register
from astrbot_plugin_astrbotex_interaction.duplex.session import Session


def test_registry():
    register("fake", lambda cfg: cfg["name"])
    assert create({"duplex_provider": "fake", "name": "native"}) == "native"
    with pytest.raises(ValueError):
        register("fake", Mock())
    with pytest.raises(ValueError):
        create({"duplex_provider": "unknown"})


def test_burst_can_be_interrupted_while_queue_is_full_of_future_audio():
    async def run():
        events = asyncio.Queue()
        host, provider, send = AsyncMock(), AsyncMock(), AsyncMock()
        host.invalidate = Mock()
        host.prepare.return_value = ("", [])
        provider.next = events.get
        session = Session(provider, host, send)
        await session.start()
        events.put_nowait(Event("speech"))
        events.put_nowait(Event("user", "请朗读"))
        events.put_nowait(Event("start", response="burst"))
        events.put_nowait(Event("audio", bytes(96000), "burst"))
        events.put_nowait(Event("end", response="burst"))
        await asyncio.sleep(.04)
        await session.receive({"type": "interrupt"}, None)
        await asyncio.sleep(.04)
        assert 0 < len(send.await_args_list) < 30
        assert any(c.args[0] == "output" for c in send.await_args_list)
        assert send.await_args.args == ("flush",)
        assert not any(c.args[0] == "finish" for c in send.await_args_list)
        assert not session.failed
        await session.close()
    asyncio.run(run())


def test_interrupted_and_verified_turns():
    async def run():
        events = asyncio.Queue()
        host, provider, send = AsyncMock(), AsyncMock(), AsyncMock()
        host.invalidate = Mock()
        host.prepare.return_value = ("persona", [])
        provider.next = events.get
        session = Session(provider, host, send)
        await session.start()
        for rid in ("first", "second"):
            for kind, val in [("speech", None), ("user", rid), ("start", None),
                              ("audio", b"ok"), ("answer", "reply"), ("end", None)]:
                events.put_nowait(Event(kind, val, rid))
            events.put_nowait(Event("audio", b"late", "first"))
            await asyncio.sleep(.005)
        for _ in range(2):
            events.put_nowait(Event("calls", [{"call_id": "x"}]))
        await asyncio.sleep(.01)
        host.record.assert_not_awaited()
        for stream in (1, 2, 2):
            await session.receive({"type": "played", "stream": stream}, None)
        await asyncio.sleep(.01)
        host.record.assert_awaited_once_with("second", "reply")
        host.invoke.assert_awaited_once()
        provider.results.assert_awaited_once()
        assert [c.args[1] for c in send.await_args_list if c.args[0] == "output"] == [b"ok"] * 2
        await session.close()
        provider.close.assert_awaited_once()
    asyncio.run(run())
