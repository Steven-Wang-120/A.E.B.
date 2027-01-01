"""Offline vertical slice with real plugin thread, CURVE, WS and synthetic PCM."""
import asyncio
import base64
import json
import os
import sys
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import zmq
from websockets.asyncio.server import serve

from astrbot_plugin_astrbotex_interaction.duplex import doubao, runtime
from astrbot_plugin_astrbotex_interaction.duplex.host import add_reader


@pytest.mark.skipif(not os.getenv("ASTREX_ROOT"), reason="requires EX checkout")
def test_duplex_vertical_slice(monkeypatch):
    sys.path.insert(0, os.environ["ASTREX_ROOT"])
    from astrbot_ex.core.audio.service import AudioService
    from plugins.special.astrbotex_voice_duplex.main import Plugin
    from plugins.special.astrbotex_voice_duplex.lib.acoustic_echo import DuplexAec

    monkeypatch.setenv("DOUBAO_DUPLEX_API_KEY", "fake")
    for prefix in ("ASTREX", "AEB"):
        public, secret = zmq.curve_keypair()
        monkeypatch.setenv(prefix + "_DUPLEX_PUBLIC", public.decode())
        monkeypatch.setenv(prefix + "_DUPLEX_SECRET", secret.decode())

    played = []
    cloud = []

    class Loopback(DuplexAec):
        def __init__(self):
            import numpy as np
            import threading
            self.np = np
            self.running = threading.Event()
            self.processor = self.output = None

        @contextmanager
        def capture_stream(self, callback, finished):
            async def clock():
                while True:
                    if self.output and not self.output.empty():
                        played.append(self.output.frames.get_nowait())
                    callback(bytes(640), 320, None, None, None)
                    await asyncio.sleep(.02)
            self.running.set()
            task = asyncio.create_task(clock())
            try:
                yield SimpleNamespace(latency=(.01, .01))
            finally:
                self.running.clear()
                task.cancel()

    async def server(ws):
        hello = json.loads(await ws.recv())
        assert hello["session"]["tools"][0]["name"] == "read_test"
        await ws.send('{"type":"session.created"}')
        first = json.loads(await ws.recv())
        assert base64.b64decode(first["audio"]) == bytes(640)
        for kind, extra in [
            ("conversation.item.input_audio_transcription.started", {}),
            ("conversation.item.input_audio_transcription.completed", {"transcript": "查一下"}),
            ("response.function_call_arguments.done", {"items": [
                {"call_id": "abc", "name": "read_test", "arguments": '{"query":"进度"}'}]}),
        ]:
            await ws.send(json.dumps(dict(type=kind, **extra)))
        async for frame in ws:
            msg = json.loads(frame)
            if msg["type"] == "conversation.item.create":
                cloud.append(msg["items"][0])
                for kind, extra in [
                    ("audio.started", {}),
                    ("audio.delta", {"delta": base64.b64encode(b"\x04\0"*480).decode()}),
                    ("text.done", {"text": "测试"}),
                    ("audio.done", {}),
                ]:
                    await ws.send(json.dumps(dict(type="response.output_" + kind, response_id="r1", **extra)))
            elif msg["type"] == "response.cancel":
                cloud.append("cancel")
            elif msg["type"] == "session.close":
                cloud.append("closed")

    async def reader(origin, query):
        return "测试" + query

    async def run():
        plugin = SimpleNamespace(context=SimpleNamespace(), duplex_readers={}, plugin_config={"duplex_port": 0})
        add_reader(plugin.duplex_readers, "read_test", "read status", reader)
        device = Loopback()
        async with serve(server, "127.0.0.1", 0) as srv:
            monkeypatch.setattr(doubao, "URL", f"ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}")
            listener = await runtime.start(plugin)
            config = {"duplex_endpoint": listener.sock.last_endpoint.decode()}
            ex = Plugin(SimpleNamespace(config=config, topic_bus=Mock()))
            ex._device = lambda: AudioService(device)
            ex.on_runtime_start()
            ex.set_streaming(True)
            try:
                for _ in range(300):
                    await asyncio.sleep(.01)
                    if played and not device.output:
                        break
                assert played == [b"\x04\0"*320], ex.get_voice_status()
                assert device.output is None
                assert [e["payload"]["text"] for e in ex.get_voice_status()["events"]] == ["查一下", "测试"]
                assert cloud[0]["call_id"] == "abc"
                assert "测试进度" in cloud[0]["content"][0]["text"]
                for _ in range(150):
                    metrics = ex.get_voice_status()["metrics"]
                    if metrics.get("output_ms"):
                        break
                    await asyncio.sleep(.01)
                assert metrics["input_ms"] >= 20 and metrics["output_ms"] == 20
                assert 0 <= metrics["first_audio_ms"] < 1500
                assert metrics["model_state"] == "online" and metrics["rtt_ms"] >= 0
                assert listener.monitor.metrics()["output_ms"] == 20
                assert any(e["kind"] == "工具" for e in listener.monitor.events)
                assert "查一下" not in str(listener.monitor.status())
                ex.voice_control("interrupt")
                for _ in range(100):
                    if "cancel" in cloud:
                        break
                    await asyncio.sleep(.01)
                assert "cancel" in cloud
                old = listener.active
                listener.worker.cancel()
                for _ in range(500):
                    if len(played) == 2 and device.output is None:
                        break
                    await asyncio.sleep(.01)
                assert listener.active and listener.active[1] != old[1]
                assert played == [b"\x04\0"*320] * 2
                assert [item["call_id"] for item in cloud if isinstance(item, dict)] == ["abc", "abc"]
            finally:
                await asyncio.to_thread(ex.on_runtime_stop)
                await asyncio.sleep(.05)
                await listener.close()
            assert not device.running.is_set()
            assert not ex.get_voice_status()["worker_running"]
            assert cloud.count("closed") == 2

    asyncio.run(run())
