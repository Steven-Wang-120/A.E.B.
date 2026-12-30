"""Session-scoped event pump. Only confirmed playback can write chat history."""
import asyncio
from collections import deque


class Session:
    def __init__(self, provider, host, send):
        self.provider, self.host, self.send = provider, host, send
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

    async def _cut(self):
        self.turn += 1
        self.host.invalidate()
        if self.playout:
            self.playout.cancel()
            self.playout = None
        if self.response:
            self.blocked.append(self.response)
        self.user = self.answer = self.response = ""
        self.playing = self.finished = self.played = False
        await self.send("flush", stream=self.stream)

    async def _tools(self, calls, turn):
        results = []
        for call in calls:
            if turn != self.turn:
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
        while True:
            event = await self.provider.next()
            kind, value, rid = event.kind, event.value, event.response
            if rid and rid in self.blocked:
                continue
            if kind in ("speech", "cancelled"):
                await self._cut()
            elif kind == "user":
                self.user = value[:8192]
                await self.send("transcript", role="user", text=self.user)
                self._commit()
            elif kind == "start":
                if self.playing and not self.played:
                    await self._cut()
                self.stream += 1
                self.response = rid
                self.playing, self.finished, self.played = True, False, False
                self.frames = asyncio.Queue(750)
                self.playout = self._spawn(self._play(self.stream, self.frames))
            elif kind in ("audio", "end", "answer") and rid and self.response and rid != self.response:
                continue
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
