"""Session-scoped event pump. Only confirmed playback can write chat history."""
import asyncio
from collections import deque
from time import monotonic

from .turns import TurnPolicy


# Seconds. Only an interruption or a voice still active at final ASR is held.
SHORT_PAUSE = .52
RESUMED_QUIET = .68
MAX_HOLD = 1.6


class Session:
    def __init__(self, provider, host, send, *, wake_words=""):
        self.provider, self.host, self.send = provider, host, send
        self.policy = TurnPolicy(wake_words)
        self.decision = None
        self.interrupted = False
        self.ignored = {"unaddressed": 0, "empty": 0, "voice_stop": 0}
        self.early = []
        self.early_bytes = 0
        self.near_at = None
        self.release_at = self.hold_limit = 0.
        self.stream = 0
        self.user = self.answer = self.response = ""
        self.blocked = deque(maxlen=64)
        self.playing = self.finished = self.played = False
        self.calls = set()
        self.jobs = set()
        self.failed = self.closing = False
        self.turn = 0
        self.playout = None

    def _spawn(self, coro):
        task = asyncio.create_task(coro)
        self.jobs.add(task)

        def finished(job):
            self.jobs.discard(job)
            if not job.cancelled() and job.exception() and not self.closing:
                self.failed = True
        task.add_done_callback(finished)
        return task

    async def start(self):
        instructions, tools = await self.host.prepare()
        await self.provider.open(instructions, tools)
        self._spawn(self._pump())
        self._spawn(self.host.watch())

    async def close(self):
        self.closing = True
        jobs = tuple(self.jobs)
        for task in jobs:
            task.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        await self.provider.close()

    async def receive(self, msg, data):
        if self.failed:
            raise ConnectionError("provider stopped")
        kind = msg["type"]
        if kind == "input":
            if msg.get("near_speech") is True:
                self.near_at = monotonic()
                if self.near_at < self.release_at:
                    self.release_at = min(self.hold_limit, max(self.release_at, self.near_at + RESUMED_QUIET))
            await self.provider.audio(data)
        elif kind == "interrupt":
            await self._cut()
            await self.provider.cancel()
        elif kind == "played" and msg.get("stream") == self.stream and self.finished:
            self.played = True
            self._commit()
        elif kind == "confirm":
            self.host.confirm(msg.get("token"))

    def _commit(self):
        if self.played and self.user and self.answer:
            self._spawn(self.host.record(self.user, self.answer))
            self.user = self.answer = ""

    async def _cut(self, *, retain_turn=False):
        self.turn += 1
        if not retain_turn:
            self.decision = None
        self.interrupted = False
        self.release_at = self.hold_limit = 0.
        for event in self.early:
            if event.kind == "calls":
                self._discard_calls(event.value)
            if event.response and event.response not in self.blocked:
                self.blocked.append(event.response)
        self.early.clear()
        self.early_bytes = 0
        self.host.invalidate()
        if self.playout:
            self.playout.cancel()
            self.playout = None
        if self.response:
            self.blocked.append(self.response)
        if not retain_turn:
            self.user = ""
        self.answer = self.response = ""
        self.playing = self.finished = self.played = False
        await self.send("flush", stream=self.stream)

    async def _tools(self, calls, turn):
        results = []
        for call in calls:
            if turn != self.turn or self.decision != "accept":
                break
            try:
                value = await asyncio.wait_for(self.host.invoke(call), 75)
            except Exception:
                value = {"error": "tool_unavailable"}
            results.append((call["call_id"], value))
        if results and turn == self.turn:
            await self.provider.results(results)

    async def _play(self, stream, frames):
        # A cloud burst must not fill the hardware queue or delay speech events.
        loop = asyncio.get_running_loop()
        due = loop.time()
        while True:
            pcm = await frames.get()
            if pcm is None:
                await self.send("finish", stream=stream)
                return
            await asyncio.sleep(max(0, due - loop.time() - .10))
            if stream != self.stream or not self.playing:
                return
            await self.send("output", pcm, stream=stream)
            due = max(due, loop.time()) + len(pcm) / 48000

    async def _pump(self):
        # Keep the WebSocket reader alive across local timeouts. A new cloud
        # speech event supersedes a pending reply before tools or audio escape.
        pending = None
        try:
            while True:
                if self.decision == "accept" and self.early:
                    remaining = self.release_at - monotonic()
                    if remaining <= 0:
                        await self._release()
                        continue
                    if pending is None:
                        pending = asyncio.create_task(self.provider.next())
                    done, _ = await asyncio.wait([pending], timeout=remaining)
                    if not done:
                        continue
                event = await pending if pending is not None else await self.provider.next()
                pending = None
                await self._event(event)
        finally:
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    async def _release(self):
        self.release_at = 0.
        early, self.early = self.early, []
        self.early_bytes = 0
        turn = self.turn
        for event in early:
            if turn != self.turn:
                break
            await self._response(event)

    async def _event(self, event):
        kind, value, rid = event.kind, event.value, event.response
        if rid and rid in self.blocked:
            if kind == "calls":
                self._discard_calls(value)
            return
        if kind in ("speech", "cancelled"):
            interrupted = kind == "speech" and self.playing and not self.played
            await self._cut()
            self.interrupted = interrupted
        elif kind == "user":
            if self.decision is not None:
                await self._cut()
            self.decision = self.policy.decide(value, self.interrupted)
            if self.decision == "accept":
                now = monotonic()
                if self.near_at is not None:
                    # No blanket delay on ordinary turns. Allow a brief
                    # interruption to continue or a resumed voice to settle.
                    grace = SHORT_PAUSE if self.interrupted and len(value.strip()) <= 10 else 0.
                    if now - self.near_at < .18:
                        grace = max(grace, self.near_at + RESUMED_QUIET - now)
                    if grace:
                        self.release_at, self.hold_limit = now + grace, now + MAX_HOLD
                self.user = value[:8192]
                await self.send("transcript", role="user", text=self.user)
                self._commit()
            else:
                self.ignored[self.decision] += 1
                await self._release()
        elif self.decision is None or self.release_at > monotonic() or self.early:
            # Some providers start audio or issue tools before final ASR.
            self.early_bytes += len(value) if isinstance(value, (bytes, str)) else 0
            if len(self.early) >= 256 or self.early_bytes > 240000:
                raise RuntimeError("transcript timeout")
            self.early.append(event)
        else:
            await self._response(event)

    def _discard_calls(self, items):
        self.calls.update(item["call_id"] for item in items)
        if len(self.calls) > 512:
            raise RuntimeError("tool limit")

    async def _response(self, event):
        kind, value, rid = event.kind, event.value, event.response
        if kind == "calls" and self.decision != "accept":
            self._discard_calls(value)
        if rid and rid in self.blocked:
            return
        if self.decision != "accept":
            if rid:
                self.blocked.append(rid)
            return
        if kind == "start":
            if self.playing and not self.played:
                await self._cut(retain_turn=True)
            self.stream += 1
            self.response = rid
            self.playing, self.finished, self.played = True, False, False
            self.frames = asyncio.Queue(750)
            self.playout = self._spawn(self._play(self.stream, self.frames))
        elif kind in ("audio", "end", "answer") and rid and self.response and rid != self.response:
            return
        elif kind == "audio" and self.playing and not self.finished:
            for offset in range(0, len(value), 960):
                self.frames.put_nowait(value[offset:offset + 960])
        elif kind == "end" and self.playing and not self.finished:
            self.finished = True
            self.frames.put_nowait(None)
        elif kind == "answer":
            self.answer = value[:8192]
            await self.send("transcript", role="assistant", text=self.answer)
            self._commit()
        elif kind == "calls":
            fresh = []
            for item in value:
                key = item["call_id"]
                if key and key not in self.calls:
                    self.calls.add(key)
                    if len(self.calls) > 512 or len(self.jobs) > 12:
                        raise RuntimeError("tool limit")
                    fresh.append(item)
            if fresh:
                self._spawn(self._tools(fresh, self.turn))
