"""Volcengine full duplex JSON API. Credentials never travel to EX."""
import asyncio
import base64
import json
import os
import uuid

from .provider import Event, register

URL = "wss://openspeech.bytedance.com/api/v3/duplex/realtime/dialogue"


class DoubaoError(ConnectionError):
    """Retain the numeric service error only, never its arbitrary message."""
    def __init__(self, body):
        error = body.get("error")
        code = str(error.get("code", "")) if isinstance(error, dict) else ""
        self.code = code if code.isascii() and code.isdigit() and 4 <= len(code) <= 12 else None
        super().__init__("doubao session unavailable")


class Doubao:
    def __init__(self, config):
        self.model = config.get("duplex_model", "1.2.6.1")
        self.voice = config.get("duplex_voice", "zh_female_xiaohe_jupiter_bigtts")
        self.api_key = config.get("duplex_api_key") or os.getenv("DOUBAO_DUPLEX_API_KEY")
        self.on_usage = None
        self.socket = None
        self.lock = asyncio.Lock()
        self.text = ""
        self.notice_id = None

    async def _send(self, kind, **fields):
        async with self.lock:
            body = dict(type=kind, event_id=str(uuid.uuid4()), **fields)
            await self.socket.send(json.dumps(body, ensure_ascii=False))

    async def _read(self):
        body = json.loads(await self.socket.recv())
        if body.get("type") in ("error", "session.closed"):
            raise DoubaoError(body)
        if self.on_usage:
            response = body["response"] if isinstance(body.get("response"), dict) else {}
            usage = body.get("usage") or response.get("usage")
            if isinstance(usage, dict):
                self.on_usage(usage, body.get("response_id") or response.get("id"))
        return body

    async def open(self, instructions, tools):
        from websockets.asyncio.client import connect
        if not self.api_key:
            raise KeyError("DOUBAO_DUPLEX_API_KEY")
        self.socket = await connect(URL, additional_headers={"X-Api-Key": self.api_key},
                                    open_timeout=6, close_timeout=2, max_size=1048576, max_queue=16)
        session = {
            "id": str(uuid.uuid4()), "model": self.model, "instructions": instructions, "tools": tools,
            "audio": {
                "input": {"format": {"type": "pcm", "rate": 16000}},
                "output": {"format": {"type": "pcm_s16le", "rate": 24000}, "voice": self.voice},
            },
        }
        await self._send("session.create", session=session, extension={
            "asr": {"extra": {}}, "tts": {"extra": {}}, "dialog": {"extra": {"enable_music": False}}})
        if (await self._read()).get("type") != "session.created":
            raise ConnectionError("session creation rejected")

    async def audio(self, pcm):
        await self._send("input_audio_buffer.append", audio=base64.b64encode(pcm).decode("ascii"))

    async def cancel(self):
        await self._send("response.cancel")

    async def announce(self, text):
        # Unsolicited speech on the existing session. No user or tool item.
        await self._send("speech_text_buffer.commit", text=text)

    async def results(self, items):
        await self._send("conversation.item.create", items=[
            {"type": "message", "role": "tool", "call_id": key,
             "content": [{"type": "input_text", "text": json.dumps(value, ensure_ascii=False)}]}
            for key, value in items])

    async def next(self):
        while True:
            body = await self._read()
            kind, rid = body["type"], body.get("response_id", "")
            if kind == "conversation.item.input_audio_transcription.started":
                self.text = ""
                return Event("speech")
            if kind == "conversation.item.input_audio_transcription.failed":
                self.text = ""
                return Event("user", "")
            if kind == "conversation.item.input_audio_transcription.completed":
                return Event("user", body.get("transcript") or body.get("text", ""))
            if kind == "response.output_text.delta":
                self.text = (self.text + body["delta"])[:8192]
            if kind == "response.output_text.done":
                text, self.text = body.get("text") or self.text, ""
                return Event("answer", text, rid)
            if kind == "response.output_audio.started":
                # On this endpoint PCM deltas carry no response_id. Latch
                # the lane at start, even after a local interruption.
                self.notice_id = rid if body.get("tts_type") == "chat_tts_text" else None
                if self.notice_id is not None:
                    return Event("notice_start", response=rid)
                return Event("start", response=rid)
            if kind == "response.output_audio.delta":
                pcm = base64.b64decode(body["delta"], validate=True)
                if pcm and len(pcm) % 2 == 0:
                    if self.notice_id is not None:
                        return Event("notice_audio", pcm, rid or self.notice_id)
                    return Event("audio", pcm, rid)
                raise ValueError("invalid PCM")
            if kind == "response.output_audio.done":
                if self.notice_id is not None and (not rid or rid == self.notice_id):
                    current, self.notice_id = self.notice_id, None
                    return Event("notice_end", response=current)
                return Event("end", response=rid)
            if kind == "response.function_call_arguments.done":
                return Event("calls", body["items"], rid)
            # response.canceled only acknowledges our local flush. It can arrive
            # after a new user turn and must not cancel that turn a second time.

    async def close(self):
        if self.socket is not None:
            from websockets.exceptions import ConnectionClosed
            try:
                await asyncio.wait_for(self._send("session.close"), 1)
            except (ConnectionClosed, OSError, asyncio.TimeoutError):
                pass
            finally:
                await self.socket.close()


register("doubao", Doubao)
