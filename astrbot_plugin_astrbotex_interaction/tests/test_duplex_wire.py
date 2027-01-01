"""Set ASTREX_ROOT to include the independent EX checkout in this cross-repo test."""
import asyncio
import os
import queue
import sys
from contextlib import nullcontext

import pytest
import zmq

from astrbot_plugin_astrbotex_interaction.duplex.transport import Listener


def run_selector(scenario):
    if hasattr(asyncio, "Runner"):
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            runner.run(scenario())
        return
    loop = asyncio.SelectorEventLoop()
    try:
        loop.run_until_complete(scenario())
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.run_until_complete(loop.shutdown_default_executor())
    finally:
        loop.close()


@pytest.mark.skipif(not os.getenv("ASTREX_ROOT"), reason="requires EX checkout")
def test_encrypted_audio(monkeypatch):
    sys.path.insert(0, os.environ["ASTREX_ROOT"])
    from astrbot_ex.core.audio.transport import stream
    for prefix in ("ASTREX", "AEB"):
        public, secret = zmq.curve_keypair()
        monkeypatch.setenv(prefix + "_DUPLEX_PUBLIC", public.decode())
        monkeypatch.setenv(prefix + "_DUPLEX_SECRET", secret.decode())
    events = []
    activity = []

    class Session:
        def __init__(self, send):
            self.send = send

        async def start(self):
            events.append("start")
            self.snapshot = asyncio.create_task(self.send("task", status="resume_review"))
            await asyncio.sleep(.01)

        async def receive(self, msg, data):
            if data:
                activity.append(msg.get("near_speech", "missing"))
                await self.send("output", data, stream=1)
                await self.send("finish", stream=1)
            elif msg["type"] == "played":
                events.append("played")
                controls.put({"type": "interrupt"})
            elif msg["type"] == "interrupt":
                await self.send("flush", stream=1)

        async def close(self):
            await self.snapshot
            events.append("closed")

    controls = queue.Queue()
    reports = []

    class Device:
        stream_id = 1
        frames = [bytes(640)]
        done = None

        def open(self):
            self.frames = [bytes(640)]
            return nullcontext(self)

        def read(self):
            return self.frames.pop() if self.frames else None

        def write(self, number, data):
            assert data == bytes(640)
            events.append("pcm")

        def finish(self, number):
            self.done = number

        def played(self):
            result, self.done = self.done, None
            return result

        def interrupt(self, number):
            events.append("cut")
            if events[-2] == "cut":
                stop.set()

    async def scenario():
        server = Listener(Session)
        endpoint = await server.start("tcp://127.0.0.1:*")
        try:
            legit = os.environ["ASTREX_DUPLEX_SECRET"]
            monkeypatch.setenv("ASTREX_DUPLEX_SECRET", zmq.curve_keypair()[1].decode())
            with pytest.raises((asyncio.TimeoutError, TimeoutError, ConnectionError, zmq.ZMQError)):
                await asyncio.wait_for(stream(endpoint, Device, stop, controls, lambda *_: None), .3)
            assert events == []
            monkeypatch.setenv("ASTREX_DUPLEX_SECRET", legit)
            for index in range(2):
                if index:
                    Device.near_speech = True
                stop.clear()
                await asyncio.wait_for(stream(endpoint, Device, stop, controls,
                    lambda kind, msg: reports.append(kind)), 4)
                await asyncio.wait_for(asyncio.gather(server.worker, return_exceptions=True), 1)
        finally:
            await server.close()

    stop = asyncio.Event()
    run_selector(scenario)
    assert events == ["start", "pcm", "played", "cut", "cut", "closed"] * 2
    assert activity == ["missing", True]
    assert [k for k in reports if k in ("ready", "task")] == ["ready", "task"] * 2


@pytest.mark.skipif(not os.getenv("ASTREX_ROOT"), reason="requires EX checkout")
def test_probe_is_passive_during_idle_and_real_session(monkeypatch):
    sys.path.insert(0, os.environ["ASTREX_ROOT"])
    from astrbot_ex.core.audio.transport import probe
    from astrbot_plugin_astrbotex_interaction.duplex import runtime
    from astrbot_plugin_astrbotex_interaction.duplex.management import Management
    from types import SimpleNamespace
    from unittest.mock import Mock
    import json

    for prefix in ("ASTREX", "AEB"):
        public, secret = zmq.curve_keypair()
        monkeypatch.setenv(prefix + "_DUPLEX_PUBLIC", public.decode())
        monkeypatch.setenv(prefix + "_DUPLEX_SECRET", secret.decode())

    class Provider:
        async def open(self, *args):
            pass

        async def next(self):
            await asyncio.Future()

        async def close(self):
            pass

    factory = Mock(side_effect=lambda config: Provider())
    monkeypatch.setattr(runtime, "create", factory)

    async def scenario():
        plugin = SimpleNamespace(plugin_config={"duplex_port": 0}, duplex_readers={}, context=SimpleNamespace())
        admin = plugin.duplex_management = Management(plugin)
        admin.credential = lambda: "local-placeholder"
        server = plugin.duplex = await runtime.start(plugin)
        endpoint = server.endpoint
        try:
            for _ in range(4):
                assert admin.read()["runtime"]["phase"] == "idle"
                result = await probe(endpoint)
                assert result["model_state"] == "unknown" and result["rtt_ms"] >= 0
            assert server.worker is None and server.active is None
            factory.assert_not_called()
            key = os.environ["ASTREX_DUPLEX_SECRET"]
            monkeypatch.setenv("ASTREX_DUPLEX_SECRET", zmq.curve_keypair()[1].decode())
            with pytest.raises((asyncio.TimeoutError, TimeoutError, ConnectionError, zmq.ZMQError)):
                await asyncio.wait_for(probe(endpoint), .3)
            monkeypatch.setenv("ASTREX_DUPLEX_SECRET", key)
            factory.assert_not_called()
            with zmq.asyncio.Context() as ctx, ctx.socket(zmq.DEALER) as sock:
                sock.linger = 0
                sock.curve_secretkey = key.encode()
                sock.curve_publickey = zmq.curve_public(key.encode())
                sock.curve_serverkey = os.environ["AEB_DUPLEX_PUBLIC"].encode()
                sock.connect(endpoint)

                async def send(kind):
                    await sock.send_json({"type": kind, "sid": "a"*32, "v": 1})
                    return json.loads(await asyncio.wait_for(sock.recv(), 2))

                assert (await send("open"))["type"] == "ready"
                worker, active = server.worker, server.active
                for _ in range(4):
                    assert (await probe(endpoint))["model_state"] == "online"
                    assert admin.read()["runtime"]["phase"] == "connected"
                    assert active == server.active and worker is server.worker and not worker.done()
                assert (await send("ping"))["model_state"] == "online"
                assert (await send("close"))["type"] == "closed"
                await asyncio.gather(worker, return_exceptions=True)
            assert (await probe(endpoint))["model_state"] == "unknown"
            assert factory.call_count == 1
        finally:
            await server.close()

    run_selector(scenario)
