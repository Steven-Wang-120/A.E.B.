"""One authenticated EX per listener. Audio never enters the task transport."""
import asyncio
import hmac
import json
import logging
import os
import re

import zmq.asyncio
from zmq.auth.thread import ThreadAuthenticator

log = logging.getLogger(__name__)


class Listener:
    def __init__(self, factory, monitor=None):
        self.monitor = monitor
        self.model = "unknown"
        self.factory = factory
        self.worker = self.reader = self.auth = self.sock = self.ctx = None
        self.active = None

    def callback(self, domain, key):
        return hmac.compare_digest(self.allowed, key)

    async def start(self, endpoint):
        secret = os.environ["AEB_DUPLEX_SECRET"].encode()
        self.allowed = os.environ["ASTREX_DUPLEX_PUBLIC"].encode()
        if len(self.allowed) != 40 or len(secret) != 40:
            raise ValueError("invalid EX key")
        self.ctx = zmq.asyncio.Context()
        try:
            self.auth = ThreadAuthenticator(zmq.Context.shadow(self.ctx.underlying))
            self.auth.start()
            self.auth.configure_curve_callback(domain="*", credentials_provider=self)
            sock = self.sock = self.ctx.socket(zmq.ROUTER)
            sock.linger = 0
            sock.hwm = 64
            sock.maxmsgsize = 4096
            sock.router_mandatory = 1
            sock.curve_publickey = zmq.curve_public(secret)
            sock.curve_secretkey = secret
            sock.curve_server = True
            sock.bind(endpoint)
            self.reader = asyncio.create_task(self._read())
            self.endpoint = sock.last_endpoint.decode()
            return self.endpoint
        except BaseException:
            await self.close()
            raise

    async def close(self):
        for task in (self.reader, self.worker):
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        if self.auth:
            self.auth.stop()
        if self.sock is not None:
            self.sock.close(0)
        if self.ctx:
            self.ctx.destroy(linger=0)

    async def _send(self, key, kind, *data, **fields):
        peer, sid = key
        header = json.dumps(dict(v=1, type=kind, sid=sid, **fields)).encode()
        await asyncio.wait_for(self.sock.send_multipart([peer, header, *data]), .25)

    async def _read(self):
        while True:
            parts = await self.sock.recv_multipart()
            if len(parts) not in (2, 3):
                continue
            peer, raw, *data = parts
            try:
                msg = json.loads(raw)
                if msg["v"] != 1 or not re.fullmatch("[0-9a-f]{32}", msg["sid"]):
                    continue
                key = peer, msg["sid"]
                kind = msg["type"]
                if kind == "probe" and not data:
                    # Stateless, authenticated liveness only. Never reserve the
                    # session slot, enqueue an input or build a provider.
                    await self._send(key, "probe_ack", model_state=self.model)
                elif kind == "open":
                    if self.worker and not self.worker.done():
                        if key != self.active:
                            await self._send(key, "busy")
                        continue
                    self.active = key
                    self.queue = asyncio.Queue(32)
                    self.worker = asyncio.create_task(self._serve(key, self.queue))
                elif key == self.active:
                    if kind == "close" or self.queue.full():
                        self.worker.cancel()
                    elif kind == "input" and len(data) == 1 and len(data[0]) == 640:
                        self.queue.put_nowait((msg, data[0]))
                    elif kind in ("played", "ping", "confirm", "interrupt") and not data:
                        self.queue.put_nowait((msg, None))
            except (ValueError, KeyError, TypeError, zmq.ZMQError, asyncio.TimeoutError, TimeoutError):
                continue

    async def _serve(self, key, queue):
        ready = asyncio.Event()

        async def send(kind, *data, **fields):
            # A resumed task can produce a snapshot as soon as its watcher
            # starts. The DEALER expects the handshake before any event.
            await ready.wait()
            if key != self.active:
                raise ConnectionError("expired session")
            await self._send(key, kind, *data, **fields)
            if self.monitor:
                self.monitor.sent(kind, data, fields)

        session = None
        reason = "会话已结束"
        self.model = "connecting"
        try:
            session = self.factory(send)
            await asyncio.wait_for(session.start(), 18)
            self.model = "online"
            if self.monitor:
                self.monitor.phase = "connected"
                self.monitor.persona = getattr(session.host, "persona", "")
                self.monitor.event("连接", "模型会话已就绪")
            await self._send(key, "ready", model_state=self.model)
            ready.set()
            while True:
                msg, data = await asyncio.wait_for(queue.get(), 4)
                if msg["type"] == "ping":
                    if getattr(session, "failed", False):
                        raise ConnectionError("provider stopped")
                    await send("pong", model_state=self.model)
                else:
                    await asyncio.wait_for(session.receive(msg, data), 1)
                    if self.monitor:
                        if msg["type"] == "input":
                            self.monitor.input_ms += 20
                        elif msg["type"] in ("confirm", "interrupt", "played"):
                            self.monitor.event("EX", {"confirm": "确认请求", "interrupt": "打断播报",
                                                      "played": "播放完成"}[msg["type"]])
        except (asyncio.TimeoutError, TimeoutError):
            reason = "模型会话建立超时" if self.model == "connecting" else "会话通信超时"
            log.warning("Duplex disconnected (%s)", reason)
        except Exception as exc:
            reason = type(exc).__name__
            log.warning("Duplex disconnected (%s)", type(exc).__name__)
        finally:
            self.model = "unknown"
            if self.monitor and self.monitor.phase in ("connecting", "connected"):
                self.monitor.end(reason)
            self.active = None
            ready.set()
            try:
                await self._send(key, "closed")
            except (zmq.ZMQError, asyncio.TimeoutError, TimeoutError):
                pass
            if session:
                try:
                    await asyncio.wait_for(session.close(), 5)
                except Exception as exc:
                    log.warning("Duplex close failed (%s)", type(exc).__name__)
