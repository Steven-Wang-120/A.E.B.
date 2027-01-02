"""Optional real-time soak. Set ASTREX_ROOT and DUPLEX_SOAK_ROUNDS (one round/s)."""
import asyncio
import base64
import json
import os
import sys
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import zmq
from websockets.asyncio.server import serve
from astrbot_plugin_astrbotex_interaction.duplex import doubao, runtime
from astrbot_plugin_astrbotex_interaction.duplex.host import Host, add_reader


@pytest.mark.skipif(not (os.getenv("ASTREX_ROOT") and os.getenv("DUPLEX_SOAK_ROUNDS")),
                    reason="explicit duration and EX checkout required")
def test_duplex_soak(monkeypatch):
    sys.path.insert(0, os.environ["ASTREX_ROOT"])
    import numpy as np
    from astrbot_ex.core.audio.service import AudioService
    from plugins.special.astrbotex_voice_duplex.main import Plugin
    from plugins.special.astrbotex_voice_duplex.lib.acoustic_echo import DuplexAec

    rounds = int(os.environ["DUPLEX_SOAK_ROUNDS"])
    assert 1 <= rounds <= 3600
    for prefix in ("ASTREX", "AEB"):
        public, secret = zmq.curve_keypair()
        monkeypatch.setenv(prefix + "_DUPLEX_PUBLIC", public.decode())
        monkeypatch.setenv(prefix + "_DUPLEX_SECRET", secret.decode())
    monkeypatch.setenv("DOUBAO_DUPLEX_API_KEY", "local-fixture")
    counts = {"input": 0, "output": 0, "tool": 0, "record": 0, "sessions": 0}
    complete = asyncio.Event()

    class Backend(DuplexAec):
        def __init__(self):
            self.running = threading.Event()
            self.np = np
            self.processor = self.output = None

        @contextmanager
        def capture_stream(self, callback, finished):
            async def clock():
                loop = asyncio.get_running_loop()
                due = loop.time()
                while True:
                    if self.output and not self.output.empty():
                        self.output.frames.get_nowait()
                        counts["output"] += 1
                    callback(bytes(640), 320, None, None, None)
                    due += .02
                    await asyncio.sleep(max(0, due - loop.time()))
            self.running.set()
            timer = asyncio.create_task(clock())
            try:
                yield SimpleNamespace(latency=(.01, .01))
            finally:
                self.running.clear()
                timer.cancel()

    async def record(self, user, answer):
        expected = str(counts["record"] + 1)
        assert user == "q" + expected and answer == "a" + expected
        counts["record"] += 1
        if counts["record"] == rounds:
            complete.set()

    async def reader(origin, query):
        return query

    async def server(ws):
        counts["sessions"] += 1
        assert json.loads(await ws.recv())["type"] == "session.create"
        await ws.send('{"type":"session.created"}')
        async for raw in ws:
            msg = json.loads(raw)
            if msg["type"] == "input_audio_buffer.append":
                assert len(base64.b64decode(msg["audio"])) == 640
                counts["input"] += 1
                if counts["input"] % 50 or counts["input"] > rounds * 50:
                    continue
                rid = str(counts["input"] // 50)
                await ws.send('{"type":"conversation.item.input_audio_transcription.started"}')
                await ws.send(json.dumps({"type": "conversation.item.input_audio_transcription.completed",
                                          "transcript": "q" + rid}))
                if int(rid) % 10 == 0:
                    call = {"name": "read_echo", "call_id": rid, "arguments": {"query": rid}}
                    for _ in range(2):
                        await ws.send(json.dumps({"type": "response.function_call_arguments.done", "items": [call]}))
                for suffix, fields in [
                    ("audio.started", {}), ("text.done", {"text": "a" + rid}),
                    ("audio.delta", {"delta": base64.b64encode(bytes(4800)).decode()}), ("audio.done", {}),
                ]:
                    await ws.send(json.dumps(dict(type="response.output_" + suffix, response_id=rid, **fields)))
            elif msg["type"] == "conversation.item.create":
                counts["tool"] += 1
                assert msg["items"][0]["call_id"] == str(counts["tool"] * 10)
            elif msg["type"] == "session.close":
                return

    async def run():
        plugin = SimpleNamespace(context=SimpleNamespace(), duplex_readers={}, plugin_config={"duplex_port": 0})
        add_reader(plugin.duplex_readers, "read_echo", "echo", reader)
        monkeypatch.setattr(Host, "record", record)
        async with serve(server, "127.0.0.1", 0) as srv:
            monkeypatch.setattr(doubao, "URL", f"ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}")
            listener = await runtime.start(plugin)
            ex = Plugin(SimpleNamespace(config={"duplex_endpoint": listener.sock.last_endpoint.decode()}, topic_bus=Mock()))
            ex._device = lambda: AudioService(Backend())
            ex.on_runtime_start()
            ex.set_streaming(True)
            try:
                await asyncio.wait_for(complete.wait(), rounds + 10)
                assert len(ex.get_voice_status()["events"]) == min(80, rounds * 2)
            finally:
                await asyncio.to_thread(ex.on_runtime_stop)
                await listener.close()
                print("soak", counts)
        assert counts["sessions"] == 1 and counts["tool"] == rounds // 10
        assert counts["output"] == rounds * 5 and counts["record"] == rounds

    asyncio.run(run())
