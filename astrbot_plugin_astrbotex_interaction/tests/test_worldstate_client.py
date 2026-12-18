import hashlib
from types import SimpleNamespace as NS
import unittest

from astrbot_plugin_astrbotex_interaction.worldstate_client import METHOD, read


class Control:
    peer = b"known-ex"
    robot_id = "robot"
    request_timeout_sec = 1

    def __init__(self, raw, modify=None):
        self.channel, self.raw, self.modify, self.requests = self, raw, modify, []
        self.methods = [METHOD]

    def resolve_peer(self, peer):
        if peer != self.peer:
            raise ValueError("wrong_peer")
        return peer

    async def capabilities(self, peer, *, refresh=False):
        return dict(ex_session="ex-session", methods=self.methods)

    async def request(self, method, body, *, peer, timeout_sec):
        self.requests.append(dict(body))
        payload = dict(ok=True, **{k:body[k] for k in ("robot_id","ex_session","conversation","route_ref")})
        offset = body.get("offset", 0)
        chunk = self.raw[offset:offset + 128 * 1024] if body["op"]=="image" else None
        payload["result"] = dict(ref=body.get("ref"), offset=offset, size=len(self.raw))
        if self.modify:
            self.modify(payload)
        return NS(payload=payload,binary=chunk)


class ReadTests(unittest.IsolatedAsyncioTestCase):
    async def test_chunks_use_original_identity_and_hash(self):
        raw = b"abc" * 100000
        ref = {"sha256":hashlib.sha256(raw).hexdigest()}
        ctrl = Control(raw)
        _, image = await read(ctrl, "route", "conversation", "image", view_id="view", ref=ref)
        self.assertEqual(raw, image)
        self.assertEqual([r["offset"] for r in ctrl.requests], [0,131072,262144])
        self.assertTrue(all(r["conversation"]=="conversation" and r["ref"]==ref for r in ctrl.requests))

    async def test_original_event_and_model_gate(self):
        try:
            from astrbot_plugin_astrbotex_interaction.main import ReadWorldstateTool
        except ModuleNotFoundError as exc:
            self.skipTest(str(exc))
        ctrl = Control(b"")
        event = NS(unified_msg_origin="origin",get_sender_id=lambda:"user",
                   get_extra=lambda key, default=None: "text-only" if key=="selected_provider" else default)
        # Full event identity also fences a new conversation in the same chat.
        tool = ReadWorldstateTool(plugin=NS(worldstate_route=lambda e:(ctrl,"route"),
            context=NS(get_provider_by_id=lambda name:NS(provider_config={"modalities":["text"]}))),
            origin="origin",sender="user",original_event=event,control=ctrl,route="route")
        other_event=NS(**vars(event))
        for candidate,error in [(other_event,"worldstate_session_changed"),(event,"session_model_no_image")]:
            with self.subTest(error):
                reply = await tool.call(NS(context=NS(event=candidate)),op="image")
                self.assertIn(error,reply)
        self.assertFalse(ctrl.requests)

    async def test_route_change_hash_and_ex_errors(self):
        for modify, error in [(lambda p:p.update(route_ref="other"), "route_changed"),
                              (lambda p:p["result"].update(offset=3), "invalid_image_chunk"),
                              (lambda p:p.update(ok=False,error="stale"), "stale"),
                              (None, "hash_mismatch")]:
            with self.subTest(error), self.assertRaisesRegex(ValueError,error):
                await read(Control(b"frame", modify), "route", "conversation", "image",
                           view_id="cam", ref={"sha256":"invalid"})
        ctrl = Control(b"")
        ctrl.methods = []
        with self.assertRaisesRegex(ValueError, "unsupported"):
            await read(ctrl, "route", "conversation", "list")
        self.assertFalse(ctrl.requests)
