"""Optional cross-repository test with real control sockets and EX ingress."""
import asyncio
import base64
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace as NS
import unittest

from astrbot_plugin_astrbotex_interaction.control_channel import ControlChannel
from astrbot_plugin_astrbotex_interaction.worldstate_client import read
from astrbot_plugin_astrbotex_interaction.zmq_transport import ZmqRemoteError
from astrbot_plugin_astrbotex_interaction.tests.test_control_channel import LoopbackExPeer, envelope, free_port


class IngressPeer(LoopbackExPeer):
    async def _loop(self):
        while True:
            header, *rest = await self.socket.recv_multipart()
            message = json.loads(header)
            if message["kind"] != "request":
                continue
            self.requests.append(message)
            data, binary = self.ingress.handle("local", message["method"], message["payload"],
                                               rest[0] if rest else None)
            frames = [json.dumps(envelope(message["method"], data, kind="response",
                                           reply_to=message["id"])).encode()]
            if binary is not None:
                frames.append(binary)
            await self.socket.send_multipart(frames)


class LiveReadTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_ingress_list_narrow_image_and_revoke(self):
        try:
            from astrbot_ex.core.event_bus import EventBus
            from astrbot_ex.core.step_input import StepInputIngress, TrustedControlContext
            from astrbot_ex.core.topic_bus import TopicBus
            from astrbot_ex.worldstate.service import Worldstate
        except ModuleNotFoundError as exc:
            if exc.name == "astrbot_ex":
                self.skipTest("Put AstrbotEX on PYTHONPATH to exercise EX ingress")
            raise
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        bus = TopicBus()
        service = Worldstate(Path(temp.name) / "views.json", NS(registry={}, event_bus=EventBus()), None, bus)
        self.addCleanup(service.close)
        key = "ex:cam:cam.marked"
        view = dict(id="cam", name="cam", consumers=["astrbot"],
                    sources=[dict(key=key, fields=["image", "frame_id"])])
        service.change(0, view)
        port = free_port()
        ctrl = ControlChannel(peer_id="ex-control", robot_id="robot", port=port, request_timeout_sec=2)
        await ctrl.start()
        self.addAsyncCleanup(ctrl.close)
        peer = IngressPeer(port)
        peer.ingress = StepInputIngress(log=None, adapter=NS(supports=lambda: (False, "disabled"),
            backend_name="none"), trusted_context=lambda _: TrustedControlContext("robot", ("route",), "s"),
            worldstate=service)
        await peer.connect()
        self.addAsyncCleanup(peer.close)
        for _ in range(100):
            if ctrl.peer in ctrl.online_peers():
                break
            await asyncio.sleep(.01)
        args = ctrl, "route", "chat"
        listing, _ = await read(*args, "list")
        self.assertEqual(listing["views"][0]["id"], "cam")
        raw = b"\xff\xd8" + b"x" * 300000 + b"\xff\xd9"
        bus.publish_payload("cam.marked", timestamp=time.time(), source="cam",
                            payload=dict(frame_id=1, jpeg_base64=base64.b64encode(raw).decode()))
        result, _ = await read(*args, "read", view_id="cam", fields={key: ["image"]})
        values = result["sources"][0]["values"]
        self.assertEqual(list(values), ["image"])
        _, frame = await read(*args, "image", view_id="cam", ref=values["image"])
        self.assertEqual(frame, raw)
        self.assertEqual([req["payload"]["offset"] for req in peer.requests if "offset" in req["payload"]],
                         [0, 131072, 262144])
        with self.assertRaises(ZmqRemoteError):
            await read(ctrl, "wrong", "chat", "list")
        service.change(1, dict(view, consumers=["ex"]))
        with self.assertRaises(ZmqRemoteError):
            await read(*args, "image", view_id="cam", ref=values["image"])
