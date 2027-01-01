import asyncio
import base64
import json

from websockets.asyncio.server import serve
from astrbot_plugin_astrbotex_interaction.duplex import doubao
from astrbot_plugin_astrbotex_interaction.duplex.provider import create


def test_full_duplex_ws(monkeypatch):
    received = []
    monkeypatch.setenv("DOUBAO_DUPLEX_API_KEY", "test-only")

    async def server(ws):
        assert ws.request.headers["X-Api-Key"] == "test-only"
        received.append(json.loads(await ws.recv()))
        await ws.send('{"type":"session.created"}')
        received.append(json.loads(await ws.recv()))
        for kind, extra in [
            ("conversation.item.input_audio_transcription.started", {}),
            ("conversation.item.input_audio_transcription.completed", {"transcript": "你好"}),
            ("response.function_call_arguments.done", {"items": [{"call_id": "a"}]}),
            ("response.output_audio.started", {}),
            ("response.output_audio.delta", {"delta": "b2s="}),
            ("response.output_text.done", {"text": "你好啊"}),
            ("response.done", {"response": {"id": "r1", "usage": {"input_tokens": 42, "output_tokens": 16}}}),
            ("response.output_audio.done", {}),
            ("conversation.item.input_audio_transcription.failed", {}),
        ]:
            await ws.send(json.dumps(dict(type=kind, **extra)))
        for _ in range(3):
            received.append(json.loads(await ws.recv()))

    async def run():
        async with serve(server, "127.0.0.1", 0) as srv:
            monkeypatch.setattr(doubao, "URL", f"ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}")
            p = create({})
            usage = []
            p.on_usage = lambda snapshot, rid: usage.append((rid, snapshot))
            await p.open("persona", [])
            await p.audio(bytes(640))
            assert [(await p.next()).kind for _ in range(4)] == ["speech", "user", "calls", "start"]
            assert (await p.next()).value == b"ok"
            assert (await p.next()).value == "你好啊"
            assert (await p.next()).kind == "end"
            assert usage == [("r1", {"input_tokens": 42, "output_tokens": 16})]
            failed = await p.next()
            assert failed.kind == "user" and failed.value == ""
            await p.results([("a", {"result": "x"})])
            await p.cancel()
            await p.close()

    asyncio.run(run())
    assert received[0]["session"]["instructions"] == "persona"
    assert base64.b64decode(received[1]["audio"]) == bytes(640)
    assert received[2]["items"][0]["call_id"] == "a"
    assert [r["type"] for r in received[2:]] == ["conversation.item.create", "response.cancel", "session.close"]
