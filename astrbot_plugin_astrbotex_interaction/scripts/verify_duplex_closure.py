"""Opt-in voice integration check. Only synthetic fixtures and a local mock executor."""
import argparse
import asyncio
import json
import os
import queue
import sys
import tempfile
import wave
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_astrbotex_interaction.duplex import provider, runtime
from astrbot_plugin_astrbotex_interaction.duplex.doubao import Doubao
from astrbot_plugin_astrbotex_interaction.duplex.host import ORIGIN
from astrbot_plugin_astrbotex_interaction.scripts.verify_doubao_live import FRAME, load_audio

NOTICES = ("notify", "notify_unverified", "notify_busy", "notify_playing", "notify_barge")
TASKS = ("tasks", "unverified", *NOTICES)


def check(condition, reason):
    if not condition:
        raise AssertionError(reason)


def isolated_keys():
    import zmq
    for prefix in ("ASTREX", "AEB"):
        public, secret = zmq.curve_keypair()
        os.environ[prefix + "_DUPLEX_PUBLIC"] = public.decode()
        os.environ[prefix + "_DUPLEX_SECRET"] = secret.decode()


class Trace:
    """Instrument the provider boundary without retaining arbitrary API payloads."""
    def __init__(self, inner, stage):
        self.inner = inner
        self.calls = {}
        self.answers = []
        self.inputs = []
        self.status_requested = asyncio.Event()
        self.first_played = asyncio.Event()
        self.reply_started = asyncio.Event()
        self.start = None
        self.notice = None
        self.stats = dict(stage=stage, passed=False, frames=0, played=0, voiced_frames=0,
                          calls=[], returns=[], task_events=[], confirmed=0)

    async def open(self, instructions, tools):
        self.stats["persona"] = "白云" in instructions and "黑石" not in instructions
        self.stats["recall"] = "红苹果" in instructions
        self.stats["tools"] = [item["name"] for item in tools]
        check(self.stats["persona"], "wrong_persona")
        check("PRIVATE_TEST" not in instructions, "private_context")
        await self.inner.open(instructions, tools)

    async def next(self):
        event = await self.inner.next()
        if event.kind == "notice_start":
            self.stats["notice_start_ms"] = self.ms()
        if event.kind == "start" and self.first_played.is_set():
            self.stats["second_reply_ms"] = self.ms()
            self.reply_started.set()
        if event.kind == "calls":
            for item in event.value:
                self.calls[item["call_id"]] = item["name"]
                self.stats["calls"].append(item["name"])
                if item["name"] == "task_status":
                    raw = item.get("arguments", {})
                    try:
                        args = json.loads(raw) if isinstance(raw, str) else raw
                    except ValueError:
                        args = None
                    if isinstance(args, dict):
                        wait = args.get("wait")
                        literal = str(wait).strip().lower()
                        shape = dict(wait_type=type(wait).__name__,
                                     literal=literal if literal in ("true", "false", "1", "0", "是", "否") else "other",
                                     has_id="task_id" in args, extras=len(set(args) - {"wait", "task_id"}))
                    else:
                        shape = dict(invalid=True)
                    self.stats.setdefault("status_args", []).append(shape)
                    self.status_requested.set()
        elif event.kind == "user":
            self.inputs.append(event.value)
            if len(self.inputs) == 2 and self.stats["stage"] in NOTICES:
                self.stats["weather_input"] = "天气" in event.value or "晴朗" in event.value
        elif event.kind == "answer":
            self.answers.append(event.value)
            if len(self.answers) == 2 and self.stats["stage"] in NOTICES:
                self.stats["weather_answer"] = "天气晴朗" in event.value and "任务" not in event.value
        return event

    async def results(self, items):
        for key, value in items:
            check(key in self.calls, "unpaired_result")
            entry = dict(name=self.calls.pop(key))
            if isinstance(value, dict):
                for field in ("status", "verified", "completed", "total", "error"):
                    if field in value:
                        entry[field] = value[field]
            self.stats["returns"].append(entry)
        await self.inner.results(items)

    async def audio(self, frame):
        await self.inner.audio(frame)
        self.stats["frames"] += 1

    def ms(self):
        return round((asyncio.get_running_loop().time() - self.start) * 1000)

    async def announce(self, text):
        self.stats["notices"] = self.stats.get("notices", 0) + 1
        self.stats["notice_ms"] = self.ms()
        self.notice = text
        await self.inner.announce(text)

    async def cancel(self):
        await self.inner.cancel()

    async def close(self):
        await self.inner.close()


async def history(manager):
    cid = await manager.get_curr_conversation_id(ORIGIN)
    conv = await manager.get_conversation(ORIGIN, cid)
    check(conv.user_id == ORIGIN, "history_owner")
    return json.loads(conv.history)


def save_audio(path, samples):
    with path.open("xb") as raw, wave.open(raw, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(b"".join(samples))


async def exchange(plugin, stage, clips, output, trace, simulator=None):
    from astrbot_ex.core.audio.service import AudioService
    from astrbot_ex.core.audio.transport import stream
    from plugins.special.astrbotex_voice_duplex.lib.acoustic_echo import DuplexAec

    now = asyncio.get_running_loop().time
    stop = asyncio.Event()
    controls = queue.Queue()
    stats = trace.stats
    manager = plugin.context.conversation_manager
    before = await history(manager)
    samples = []
    auto = stage in NOTICES
    extra = int(auto and stage != "notify_barge")
    max_frames = 800 if len(clips) == 1 and not auto else 1500
    clock_errors = []

    class Virtual(DuplexAec):
        @contextmanager
        def capture_stream(self, callback, finished):
            self.running.set()
            timer = asyncio.create_task(self.tick(callback))
            try:
                yield SimpleNamespace(latency=(.01, .01))
            finally:
                self.running.clear()
                timer.cancel()

        async def tick(self, callback):
            start = trace.start = now()
            part = offset = 0
            done = None
            try:
                for i in range(max_frames):
                    if simulator:
                        simulator.check_worker()
                    due = start + i * .020
                    await asyncio.sleep(max(0, due - now()))
                    check(now() - due < .2, "pacing")
                    if now() - start >= max_frames * .02:
                        break
                    if stats["played"] > part and (part + 1 < len(clips) or stats["played"] >= len(clips) + extra):
                        after = await history(manager)
                        if len(after) >= len(before) + (part + 1) * 2 + (extra if part + 1 == len(clips) else 0):
                            if part + 1 == len(clips):
                                done = done or now()
                                if not auto or now() - done > .5:
                                    break
                            elif simulator is None or simulator.ready_for_query():
                                part += 1
                                offset = 0
                                stats["second_input_ms"] = trace.ms()
                    played = self.playback_frame()
                    if output:
                        samples.append(played)
                    if max(abs(int(v)) for v in self.np.frombuffer(played, dtype="<i2")) >= 256:
                        stats["voiced_frames"] += 1
                    frame = clips[part][offset:offset + FRAME] or bytes(FRAME)
                    offset += FRAME
                    callback(frame, 320, None, None, (played, 60))
            except Exception as exc:
                clock_errors.append(exc)
            finally:
                stop.set()

    class Measured(AudioService):
        def played(self):
            stream_id = super().played()
            if stream_id:
                stats["played"] += 1
                stats.setdefault("play_ms", []).append(trace.ms())
                trace.first_played.set()
            return stream_id

        def write(self, stream_id, data):
            ok = super().write(stream_id, data)
            if ok and auto and trace.notice and not stats.get("notice_pcm_ms"):
                stats["notice_pcm_ms"] = trace.ms()
            return ok

        def interrupt(self, through):
            if auto and self.output and trace.notice and through >= self.stream_id:
                stats.setdefault("cut_ms", trace.ms())
            return super().interrupt(through)

    def report(kind, msg):
        if kind == "proposal" and msg.get("token"):
            check(simulator is not None, "unexpected_proposal")
            simulator.proposal(msg, controls)
        if kind == "task":
            if msg.get("verified") or msg.get("status") == "unverified":
                stats["result_ms"] = trace.ms()
            stats["task_events"].append([msg["status"], msg.get("completed"), msg.get("verified")])
            if simulator:
                simulator.observe(msg)
        if kind == "transcript" and msg.get("source") == "task":
            check(msg["role"] == "assistant" and msg["text"] == trace.notice, "notice_transcript")
            stats["notice_transcripts"] = stats.get("notice_transcripts", 0) + 1

    plugin.plugin_config["duplex_provider"] = "integration_probe"
    provider.register("integration_probe", lambda config: trace)
    listener = None
    try:
        listener = await runtime.start(plugin)
        device = Measured(Virtual(None, None, aec=False))
        await asyncio.wait_for(stream(listener.sock.last_endpoint.decode(), lambda: device,
                                      stop, controls, report), max_frames / 50 + 15)
        if clock_errors:
            raise clock_errors[0]
    finally:
        if listener:
            await listener.close()
        provider._factories.pop("integration_probe", None)
        if output and samples:
            output.mkdir(exist_ok=True)
            save_audio(output / (stage + "-reply.wav"), samples)
    after = await history(manager)
    entries = after[len(before):]
    stats.update(history_added=len(entries), asr=len(trace.inputs), replies=len(trace.answers))
    check(len(entries) == len(clips) * 2 + extra and stats["played"] == len(clips) + extra, "playback_history")
    if auto:
        check(stats.get("notice_transcripts", 0) == extra, "notice_acks")
        if extra:
            check(entries.pop() == {"role": "assistant", "content": trace.notice}, "notice_history")
    check(stats["voiced_frames"] > 0 and len(trace.inputs) == len(trace.answers) == len(clips), "dialogue")
    for idx, entry in enumerate(entries):
        role = "assistant" if idx % 2 else "user"
        text = (trace.answers if idx % 2 else trace.inputs)[idx // 2]
        check(text and entry["role"] == role and entry["content"] == text, "mismatched_history")
    check(not trace.calls, "missing_tool_result")


async def verify(args, audio, report):
    import astrbot.api.star
    from astrbot.api.star import Star
    from astrbot.core import db_helper
    from astrbot.core.conversation_mgr import ConversationManager
    from astrbot.core.persona_mgr import PersonaManager
    from astrbot_plugin_astrbotex_interaction.main import AstrBotEXInteractionPlugin
    from astrbot_plugin_astrbotex_interaction.tests.test_plugin_channels import FakeContext
    from astrbot_plugin_astrbotex_interaction.scripts.duplex_simulator import Simulator, ScriptedVoice

    await db_helper.initialize()
    try:
        settings = {"provider_settings": {"default_personality": "fallback"}}
        context = FakeContext()
        context.get_config = lambda origin=None: settings
        manager = context.conversation_manager = ConversationManager(db_helper)
        personas = context.persona_manager = PersonaManager(db_helper, SimpleNamespace(default_conf=settings))
        personas.personas_v3 = [{"name": "fallback", "prompt": "你的代号是黑石。"},
                               {"name": "selected", "prompt": "你的代号是白云。按用户要求只说答案，不复述问题。"}]
        if args.stage in NOTICES:
            personas.personas_v3[1]["prompt"] += "创建模拟任务必须调用 robot_task，受理后只说已受理。"
        elif args.stage in TASKS:
            personas.personas_v3[1]["prompt"] += (
                "创建模拟任务必须调用 robot_task，受理后只说已受理。用户查询进度必须调用 task_status 并传 wait=true。"
                "只有 verified=true 时才回答巡检完成，否则只说未核实。")
        await manager.new_conversation(ORIGIN, persona_id="selected", content=[
            {"role": "tool", "content": "PRIVATE_TEST", "tool_call_id": "private"}])
        await manager.new_conversation(ORIGIN + "_other", content=[
            {"role": "user", "content": "PRIVATE_TEST_OTHER"}])
        plugin = AstrBotEXInteractionPlugin(context, {"duplex_history": True, "duplex_port": 0})
        plugin.plugin_config = {"duplex_history": True, "duplex_port": 0}
        readers = []

        class Exhibit(Star):
            async def initialize(self):
                self.remove = plugin.register_duplex_reader("read_exhibit", "查询今天的展品名称，仅返回名称", self.read)

            async def read(self, origin, query):
                check(origin == ORIGIN and query.strip(), "reader_binding")
                readers.append(True)
                return "水晶海豚"

            async def terminate(self):
                self.remove()

        if args.stage == "reader":
            reader = Exhibit(context)
            await reader.initialize()
        try:
            for stage, clips in audio.items():
                trace = Trace(ScriptedVoice(stage) if args.offline else Doubao({}), stage)
                report.append(trace.stats)
                simulator = (Simulator(plugin, trace, unverified=stage.endswith("unverified"))
                             if stage in TASKS else None)
                try:
                    await exchange(plugin, stage, clips, args.output, trace, simulator)
                    if simulator:
                        await simulator.verify()
                finally:
                    if simulator:
                        await simulator.close()
                answer = trace.answers[-1].strip(" ！!，,。.")
                if stage == "persona":
                    check(not trace.stats["recall"] and "红苹果" in trace.inputs[0], "input_phrase")
                    check(answer == "白云", "persona_answer")
                elif stage == "memory":
                    check(trace.stats["recall"] and "红苹果" not in trace.inputs[0], "history_missing")
                    check(answer == "红苹果", "recall_answer")
                elif stage == "reader":
                    check(trace.stats["calls"] == ["read_exhibit"] and len(readers) == 1, "reader_count")
                    check("水晶海豚" in answer, "reader_answer")
                trace.stats["passed"] = True
        finally:
            if args.stage == "reader":
                await reader.terminate()
                check(not plugin.duplex_readers, "reader_not_removed")
    finally:
        await db_helper.engine.dispose()


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("stage", choices=["history", "reader", *TASKS])
    cli.add_argument("fixtures", type=Path)
    cli.add_argument("--output", type=Path, help="Existing folder for new virtual playback recordings")
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument("--live", action="store_true", help="Send the named synthetic clips to Doubao")
    mode.add_argument("--offline", action="store_true", help="Script the duplex provider for task tests")
    args = cli.parse_args()
    stages = ("persona", "memory") if args.stage == "history" else (args.stage,)
    if args.stage in NOTICES:
        clips = ["create"] if args.stage in ("notify", "notify_unverified") else ["create", "other"]
        audio = {args.stage: [load_audio(args.fixtures / (s + ".wav")) for s in clips]}
    elif args.stage in ("tasks", "unverified"):
        audio = {args.stage: [load_audio(args.fixtures / (s + ".wav")) for s in ("create", "status")]}
    elif args.offline:
        cli.error("offline mode is only for task stages")
    else:
        audio = {s: [load_audio(args.fixtures / (s + ".wav"))] for s in stages}
    if args.output:
        args.output = args.output.resolve()
        if not args.output.is_dir() or any((args.output / (s + "-reply.wav")).exists() for s in stages):
            cli.error("choose a directory with unused output names")
    if not args.live and not args.offline:
        print(json.dumps(dict(live=False, stages=stages)))
        return 0
    if not os.getenv("ASTREX_ROOT"):
        cli.error("set ASTREX_ROOT")
    if args.live and not os.getenv("DOUBAO_DUPLEX_API_KEY", "").strip():
        cli.error("set DOUBAO_DUPLEX_API_KEY")
    sys.path.insert(0, os.environ["ASTREX_ROOT"])
    isolated_keys()
    report = []
    previous = Path.cwd()
    try:
        with tempfile.TemporaryDirectory(prefix="duplex-closure-") as root:
            os.environ["ASTRBOT_ROOT"] = root
            os.chdir(root)
            try:
                asyncio.run(verify(args, audio, report))
            finally:
                os.chdir(previous)
    except Exception as exc:
        if args.offline:
            import traceback
            traceback.print_exc()
        reason = str(exc) if isinstance(exc, AssertionError) and str(exc).isidentifier() else type(exc).__name__
        print(json.dumps(dict(passed=False, error=reason, stages=report)))
        return 1
    print(json.dumps(dict(passed=True, stages=report)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
