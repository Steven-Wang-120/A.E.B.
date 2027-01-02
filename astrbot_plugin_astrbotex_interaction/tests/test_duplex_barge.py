"""Offline proof of the two-turn probe. Never use a real key or sound device."""
import asyncio
import base64
import json
import os
import wave

import pytest
from websockets.asyncio.server import serve

from astrbot_plugin_astrbotex_interaction.duplex import doubao
from astrbot_plugin_astrbotex_interaction.scripts.verify_duplex_barge import run


@pytest.mark.skipif(not os.getenv("ASTREX_ROOT"), reason="requires EX checkout")
@pytest.mark.parametrize("reply,split", [("收到。", ""), ("继续数", ""), ("收到。", "别数了"), ("收到。", "还有一件事")])
def test_barge_without_local_cancel(monkeypatch, tmp_path, reply, split):
    monkeypatch.syspath_prepend(os.environ["ASTREX_ROOT"])
    monkeypatch.setenv("DOUBAO_DUPLEX_API_KEY", "test")
    first = b"\x00\x02" * 320
    second = b"\x00\x03" * 320
    output = tmp_path / "stereo.wav"
    sent = []

    async def handler(ws):
        async def emit(kind, **payload):
            await ws.send(json.dumps(dict(type=kind, **payload)))

        async def hear(text):
            prefix = "conversation.item.input_audio_transcription."
            await emit(prefix + "started")
            await emit(prefix + "completed", transcript=text)

        async def pcm(rid, frames):
            data = (first if rid == "one" else second) * (frames * 3 // 2)
            await emit("response.output_audio.delta", response_id=rid, delta=base64.b64encode(data).decode())

        assert json.loads(await ws.recv())["type"] == "session.create"
        await emit("session.created")
        async for raw in ws:
            msg = json.loads(raw)
            sent.append(msg["type"])
            if msg["type"] == "session.close":
                break
            if msg["type"] != "input_audio_buffer.append":
                continue
            frame = base64.b64decode(msg["audio"])
            if frame == first:
                await hear("数到二十")
                await emit("response.output_audio.started", response_id="one")
                await pcm("one", 90)
                await emit("response.output_text.done", response_id="one", text="一二三")
            elif frame == second:
                if split:
                    await hear(split)
                    await emit("response.output_audio.started", response_id="extra")
                    await pcm("extra", 2)
                await hear("请说收到")
                await emit("response.output_audio.started", response_id="two")
                await pcm("one", 2)
                await pcm("two", 2)
                await emit("response.output_text.done", response_id="two", text=reply)
                await emit("response.output_audio.done", response_id="two")

    async def check():
        async with serve(handler, "127.0.0.1", 0) as srv:
            monkeypatch.setattr(doubao, "URL", f"ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}")
            return await asyncio.wait_for(run(first, second, output), timeout=5)

    result = asyncio.run(check())
    assert "response.cancel" not in sent
    assert result["speech_events"] == 2 + bool(split) and result["discarded_ms"] > 0
    assert result["cuts"] == 1 + bool(split) and result["stale_frames"] == 0
    assert result["records"] == 1 and result["played"] == [2 + (split == "还有一件事")]
    assert result["ignored"]["voice_stop"] == (split == "别数了")
    assert result["clean_playback"] == (reply == "收到。" and split != "还有一件事")
    assert result["passed"] == output.exists() == (reply == "收到。" and not split)
    if output.exists():
        with wave.open(str(output)) as wav:
            assert (wav.getframerate(), wav.getnchannels()) == (16000, 2)
            data = wav.readframes(wav.getnframes())
        assert data[3::4].count(3) == 640
        assert 2 not in data[3::4][data[3::4].index(3):]
