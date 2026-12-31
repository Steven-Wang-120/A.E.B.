import asyncio
import base64
import json
import wave

import pytest
from websockets.asyncio.server import serve
from websockets.http11 import Response
from websockets.datastructures import Headers

from astrbot_plugin_astrbotex_interaction.duplex import doubao
from astrbot_plugin_astrbotex_interaction.scripts.verify_doubao_live import load_audio, run


def check(monkeypatch, stage, handler, output=None, **kwargs):
    async def scenario():
        async with serve(handler, "127.0.0.1", 0, **kwargs) as srv:
            monkeypatch.setattr(doubao, "URL", f"ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}")
            return await asyncio.wait_for(run(stage, b"\x01\0" * 320, {}, output), 3)
    monkeypatch.setenv("DOUBAO_DUPLEX_API_KEY", "only-a-test")
    return asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["basic", "tool", "interrupt"])
def test_live_probe_offline(monkeypatch, mode, tmp_path):
    async def handler(ws):
        async def send(kind, **payload):
            await ws.send(json.dumps(dict(type=kind, **payload)))

        async def read(kind):
            async for raw in ws:
                msg = json.loads(raw)
                if msg["type"] == kind:
                    return msg
                assert msg["type"] == "input_audio_buffer.append"
            raise AssertionError("premature disconnect")

        start = await read("session.create")
        assert bool(start["session"]["tools"]) == (mode == "tool")
        await send("session.created")
        frame = await read("input_audio_buffer.append")
        assert len(base64.b64decode(frame["audio"])) == 640
        await send("conversation.item.input_audio_transcription.completed", transcript="你好")
        if mode == "tool":
            await send("response.function_call_arguments.done", items=[
                {"call_id": "1", "name": "read_phrase", "arguments": "{}"}])
            result = await read("conversation.item.create")
            assert result["items"][0]["call_id"] == "1"
        await send("response.output_audio.started")
        await send("response.output_audio.delta", delta=base64.b64encode(b"\x20\x01"*480).decode())
        if mode == "interrupt":
            await read("response.cancel")
            await send("response.canceled")
        else:
            await send("response.output_text.done", text="蓝色风筝" if mode == "tool" else "测试成功")
            await send("response.output_audio.done")
        await read("session.close")

    output = tmp_path / "reply.wav"
    result = check(monkeypatch, mode, handler, output=output)
    with wave.open(str(output)) as wav:
        assert (wav.getframerate(), wav.getnchannels(), wav.getnframes()) == (24000, 1, 480)
    assert result["passed"] and result["output_ms"] == 20


def test_rejected_handshake_has_no_credentials(monkeypatch):
    def deny(conn, request):
        return Response(403, "Forbidden", Headers(), json.dumps({"error": {
            "code": "45000000", "message": request.headers["X-Api-Key"]}}).encode())

    async def handler(ws):
        raise AssertionError("should not connect")

    result = check(monkeypatch, "basic", handler, process_request=deny)
    assert not result["passed"] and result["http"] == 403 and result["code"] == "45000000"
    assert "only-a-test" not in json.dumps(result)


@pytest.mark.parametrize("status,code,message,reason", [
    (401, "45000010", "Invalid X-Api-Key", "invalid_api_key"),
    (400, "45000000", "app key not found in header or query", "missing_api_key"),
    (401, "45000010", "only-a-test", None),
])
def test_handshake_diagnostics(monkeypatch, status, code, message, reason):
    def deny(conn, request):
        payload = {"error": {"code": code, "message": message}}
        return Response(status, "Rejected", Headers(), json.dumps(payload).encode())

    async def handler(ws):
        raise AssertionError("unexpected upgrade")

    result = check(monkeypatch, "basic", handler, process_request=deny)
    assert result["http"] == status and result["code"] == code
    assert result.get("reason") == reason and result["frames"] == 0
    assert "only-a-test" not in json.dumps(result)


def test_rejected_session_preserves_only_numeric_error(monkeypatch):
    async def handler(ws):
        await ws.recv()
        await ws.send(json.dumps({"type": "error", "error": {"code": "45000001", "message": "private"}}))
        await ws.wait_closed()
    result = check(monkeypatch, "basic", handler)
    assert not result["passed"] and not result["connected"] and result["code"] == "45000001"
    assert "private" not in json.dumps(result)


@pytest.mark.parametrize("rate,pcm", [(24000, b"\x01\0"*4000), (16000, bytes(4000))])
def test_invalid_wav_never_sent(tmp_path, rate, pcm):
    path = tmp_path / "fixture.wav"
    with wave.open(str(path), "wb") as f:
        f.setparams((1, 2, rate, 0, "NONE", ""))
        f.writeframes(pcm)
    with pytest.raises(ValueError):
        load_audio(path)
