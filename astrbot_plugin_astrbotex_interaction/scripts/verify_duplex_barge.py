"""One bounded two-turn test through EX, CURVE and A.E.B using WAVs, no microphone."""
import argparse
import asyncio
import json
import os
import queue
import sys
import wave
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import zmq

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_astrbotex_interaction.duplex.doubao import Doubao
from astrbot_plugin_astrbotex_interaction.duplex.host import Host
from astrbot_plugin_astrbotex_interaction.duplex.session import Session
from astrbot_plugin_astrbotex_interaction.duplex.transport import Listener
from astrbot_plugin_astrbotex_interaction.scripts.verify_doubao_live import FRAME, load_audio

SILENCE = bytes(FRAME)


async def run(first, second, output=None, *, keep_failed=False, local_duck=False, echo=False):
    import numpy as np
    from astrbot_ex.core.audio.service import AudioService
    from astrbot_ex.core.audio.transport import stream
    from plugins.special.astrbotex_voice_duplex.lib.acoustic_echo import DuplexAec

    stopped = asyncio.Event()
    now = asyncio.get_running_loop().time
    stats = dict(passed=False, local_duck=local_duck, echo=echo, frames=0, users=0, speech_events=0, cuts=0, played=[], records=0,
                 timeline=[], stale_frames=0)
    samples = []
    started = spoken_at = detected_at = None

    def note(kind):
        if started is not None:
            stats["timeline"].append([kind, round((now() - started) * 1000)])

    class Observed(Doubao):
        async def audio(self, pcm):
            if spoken_at is not None and "forward_ms" not in stats and voiced(pcm):
                stats["forward_ms"] = round((now() - spoken_at) * 1000)
            await super().audio(pcm)

        async def next(self):
            nonlocal detected_at
            event = await super().next()
            if event.kind in ("speech", "user", "start", "end"):
                note(event.kind)
            if event.kind == "user":
                stats.setdefault("asr_contains_expected", []).append("收到" in event.value)
            if event.kind == "answer":
                stats.setdefault("answer_contains_expected", []).append("收到" in event.value)
            if event.kind == "speech":
                stats["speech_events"] += 1
                if spoken_at is not None and detected_at is None:
                    detected_at = now()
                    stats["speech_ms"] = round((detected_at - spoken_at) * 1000)
            return event

    class MeasuredSession(Session):
        async def _release(self):
            if self.decision == "accept" and self.early:
                note("released")
            await super()._release()

        async def _cut(self, **kwargs):
            if self.decision == "accept" and self.early:
                stats["superseded"] = stats.get("superseded", 0) + 1
            await super()._cut(**kwargs)

    class History(Host):
        async def record(self, user, answer):
            stats["records"] += 1
            stats["matched"] = "收到" in user and answer.strip(" 。！!，,\n") == "收到"

    class VirtualDevice(DuplexAec):
        def __init__(self):
            super().__init__(None, None, aec=local_duck, ducking=local_duck)

        @contextmanager
        def capture_stream(self, callback, finished):
            self.running.set()
            timer = asyncio.create_task(self.tick(callback))
            try:
                yield SimpleNamespace(latency=(.01, .01))
            finally:
                self.running.clear()
                if timer.done():
                    timer.result()
                else:
                    timer.cancel()

        async def tick(self, callback):
            nonlocal started, spoken_at
            started = now()
            index = None
            played_frames = 0
            room = deque([SILENCE] * 3)
            try:
                for i in range(800):
                    due = started + .020 * i
                    await asyncio.sleep(max(0, due - now()))
                    if now() - due > .2 or now() - started >= 16:
                        break
                    if index is not None and index >= len(second) and stats["records"] and not self.output:
                        break
                    queued = self.output and not self.output.empty()
                    played = self.playback_frame()
                    if spoken_at is not None and self.duck and self.duck.gain < 1 and "duck_ms" not in stats:
                        stats["duck_ms"] = round((now() - spoken_at) * 1000)
                        note("duck_frame")
                    if queued:
                        if device.stream_id == 1:
                            if stats.get("cleared"):
                                stats["stale_frames"] += 1
                            if played_frames or voiced(played):
                                played_frames += 1
                            if index is None and played_frames >= 30 and i * FRAME >= len(first):
                                index = 0
                        elif voiced(played):
                            stats["second_voiced"] = True
                    if index is None:
                        frame = first[i * FRAME:(i + 1) * FRAME] or SILENCE
                    else:
                        frame = second[index:index + FRAME] or SILENCE
                        index += FRAME
                        if spoken_at is None and voiced(frame):
                            spoken_at = now()
                            note("barge")
                    mic = frame
                    if echo:
                        reflected = .35 * np.frombuffer(room.popleft(), dtype="<i2")
                        room.append(played)
                        mic = np.clip(np.frombuffer(frame, dtype="<i2") + reflected,
                                      -32768, 32767).astype("<i2").tobytes()
                    callback(mic, 320, None, None, (played, 60))
                    stats["frames"] += 1
                    if output:
                        samples.append((frame, played))
                stats["second_sent"] = index is not None and index >= len(second)
            finally:
                stopped.set()

    def voiced(pcm):
        return max(abs(int(x)) for x in np.frombuffer(pcm, dtype="<i2")) >= 256

    class MeasuredAudio(AudioService):
        def interrupt(self, through):
            if self.stream_id == 1 and self.output and through >= 1 and detected_at is not None:
                stats["discarded_ms"] = 20 * self.output.frames.qsize()
                super().interrupt(through)
                stats["cut_ms"] = round((now() - spoken_at) * 1000)
                stats["cleared"] = self.backend.output is None
                note("cut")
                return
            super().interrupt(through)

        def played(self):
            stream_id = super().played()
            if stream_id:
                stats["played"].append(stream_id)
                note("played")
            return stream_id

    def report(kind, msg):
        if kind == "transcript" and msg.get("role") == "user" and msg.get("text"):
            stats["users"] += 1
        if kind == "proposal" and msg.get("token") == "" and "cut_ms" in stats:
            stats["cuts"] += 1

    async def persona(origin):
        return {"prompt": "按用户要求慢慢数数。如果用户打断，按最新要求回答。"}

    device = MeasuredAudio(VirtualDevice())
    context = SimpleNamespace(persona_manager=SimpleNamespace(get_default_persona_v3=persona))
    plugin = SimpleNamespace(plugin_config={}, context=context, duplex_readers={})
    def factory(send):
        session = MeasuredSession(Observed({}), History(plugin, send), send)
        stats["ignored"] = session.ignored
        return session
    listener = Listener(factory)
    keys = {}
    for prefix in ("ASTREX", "AEB"):
        public, secret = zmq.curve_keypair()
        keys[prefix + "_DUPLEX_PUBLIC"] = public.decode()
        keys[prefix + "_DUPLEX_SECRET"] = secret.decode()
    with patch.dict(os.environ, keys):
        endpoint = await listener.start("tcp://127.0.0.1:0")
        try:
            # Empty control queue. Only the second audio clip can trigger the interruption.
            await asyncio.wait_for(stream(endpoint, lambda: device, stopped, queue.Queue(), report), 27)
        finally:
            await listener.close()
    stats["natural_two_turns"] = (stats["speech_events"] == 2 and stats["cuts"] == 1
                                  and stats["users"] == 2 and not any(stats["ignored"].values()))
    stats["no_intermediate_audio"] = bool(stats.get("second_sent") and stats["users"] >= 2
                           and stats.get("cleared") and not stats["stale_frames"]
                           and stats["played"] == [2] and stats["records"] == 1
                           and stats.get("second_voiced"))
    stats["clean_playback"] = bool(stats["no_intermediate_audio"] and stats.get("matched"))
    stats["passed"] = stats["natural_two_turns"] and stats["clean_playback"]
    if output and (stats["passed"] or keep_failed):
        with output.open("xb") as raw, wave.open(raw, "wb") as wav:
            wav.setparams((2, 2, 16000, 0, "NONE", ""))
            for left, right in samples:
                wav.writeframesraw(np.column_stack([np.frombuffer(x, dtype="<i2")
                                                     for x in (left, right)]).tobytes())
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("first", type=Path)
    parser.add_argument("second", type=Path)
    parser.add_argument("--live", action="store_true", help="Send both WAVs to the billable service")
    parser.add_argument("--output", type=Path, help="New stereo WAV, left input and right simulated playback")
    parser.add_argument("--keep-failed", action="store_true", help="Also save audio for a failed check")
    parser.add_argument("--local-duck", action="store_true", help="Enable EX software AEC and fast ducking on virtual audio")
    parser.add_argument("--echo", action="store_true", help="Add 60 ms synthetic echo at gain 0.35 before AEC")
    args = parser.parse_args()
    if args.echo and not args.local_duck:
        parser.error("--echo requires --local-duck")
    first, second = load_audio(args.first), load_audio(args.second)
    if not args.live:
        print(json.dumps(dict(live=False, input_ms=[len(x) // 32 for x in (first, second)])))
        return 0
    if not os.environ.get("DOUBAO_DUPLEX_API_KEY", "").strip() or not os.environ.get("ASTREX_ROOT"):
        parser.error("set DOUBAO_DUPLEX_API_KEY and ASTREX_ROOT")
    if args.output and (args.output.exists() or not args.output.parent.is_dir()):
        parser.error("choose a new output file in an existing directory")
    sys.path.insert(0, os.environ["ASTREX_ROOT"])
    try:
        result = asyncio.run(run(first, second, args.output, keep_failed=args.keep_failed,
                                 local_duck=args.local_duck, echo=args.echo))
    except Exception as exc:
        result = dict(passed=False, error=type(exc).__name__)
    print(json.dumps(result))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
