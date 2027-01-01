"""One bounded Doubao probe using the production provider, no mic, history or robot."""
import argparse
import array
import asyncio
import json
import os
import re
import sys
import wave
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_astrbotex_interaction.duplex.doubao import Doubao
from astrbot_plugin_astrbotex_interaction.duplex.host import tool

FRAME = 640
PROMPTS = {
    "basic": "这是中文音频联调，请按照用户的指令回答，只说四个字：测试成功。",
    "tool": "必须调用 read_phrase 一次，得到口令后只说口令。不要猜测口令。",
    "interrupt": "请按照用户要求用普通话慢慢从一数到二十，不要跳过数字。",
}


def load_audio(path):
    with wave.open(str(path), "rb") as f:
        if (f.getnchannels(), f.getsampwidth(), f.getframerate()) != (1, 2, 16000):
            raise ValueError("requires mono 16-bit 16 kHz WAV")
        if not 1600 <= f.getnframes() <= 128000:
            raise ValueError("expected 0.1 to 8 seconds")
        pcm = f.readframes(f.getnframes())
        if len(pcm) != f.getnframes() * 2 or not any(pcm):
            raise ValueError("empty or truncated audio")
    return pcm + bytes(-len(pcm) % FRAME)


def error_code(body):
    error = body.get("error") if isinstance(body, dict) else None
    code = str(error.get("code", "")) if isinstance(error, dict) else ""
    return code if re.fullmatch("[0-9]{4,12}", code) else None


class Probe(Doubao):
    """Collect aggregate counters only. Never print headers, audio, or free-form errors."""
    def __init__(self, config):
        super().__init__(config)
        self.reply = bytearray()
        self.stats = {"connected": False, "frames": 0, "audio_bytes": 0, "tools": 0,
                      "cancel_sent": False, "cancel_ack": False, "end": False,
                      "transcribed": False, "answer_matched": False, "voiced": False}

    async def _read(self):
        # Doubao._read handles errors and normally ignores usage/ack in next().
        body = await super()._read()
        if body["type"] == "response.canceled" and self.stats["cancel_sent"]:
            self.stats["cancel_ack"] = True
        if body["type"] == "response.done":
            info = body.get("usage") or (body.get("response") or {}).get("usage")
            if isinstance(info, dict):
                self.stats["usage"] = {k: v for k, v in info.items()
                                       if k in ("input_tokens", "output_tokens", "total_tokens")
                                       and type(v) is int}
        return body

    async def exchange(self, pcm, mode):
        tools = [tool("read_phrase", "查询本次测试口令", {}, [])] if mode == "tool" else []
        loop = asyncio.get_running_loop()
        before = loop.time()
        await asyncio.wait_for(self.open(PROMPTS[mode], tools), 10)
        started = loop.time()
        s = self.stats
        s.update(connected=True, open_ms=round(1000 * (started - before)))
        done = asyncio.Event()
        accepted = set()

        async def receive():
            while True:
                event = await self.next()
                elapsed = round(1000 * (loop.time() - started))
                if event.kind == "user":
                    s["transcribed"] = bool(event.value.strip())
                    s["asr_ms"] = elapsed
                elif event.kind == "calls":
                    if mode != "tool":
                        raise ValueError("unexpected tool")
                    for item in event.value:
                        if item["call_id"] in accepted:
                            continue
                        if accepted or item["name"] != "read_phrase" or not item["call_id"]:
                            raise ValueError("invalid call")
                        accepted.add(item["call_id"])
                        await self.results([(item["call_id"], {"phrase": "蓝色风筝"})])
                        s["tools"] += 1
                elif event.kind == "answer":
                    expected = "蓝色风筝" if mode == "tool" else "测试成功"
                    s["answer_matched"] = expected in re.sub(r"\W", "", event.value)
                elif event.kind == "audio":
                    s.setdefault("first_audio_ms", elapsed)
                    s["audio_bytes"] += len(event.value)
                    if s["audio_bytes"] > 48_000 * 30:
                        raise ValueError("reply too long")
                    self.reply.extend(event.value)
                    s["voiced"] |= any(abs(x) > 64 for x in array.array("h", event.value))
                    if mode == "interrupt" and s["voiced"] and not s["cancel_sent"]:
                        s["cancel_sent"] = True
                        await self.cancel()
                elif event.kind == "end":
                    s["end"] = True
                if s["end"] and s["answer_matched"] and s["transcribed"] and mode != "interrupt":
                    done.set()

        receiver = asyncio.create_task(receive())
        try:
            for index in range(800):
                due = started + index * .02
                await asyncio.sleep(max(0, due - loop.time()))
                if receiver.done():
                    await receiver
                if done.is_set() or s["cancel_ack"] or loop.time() >= started + 16:
                    break
                if loop.time() - due > .2:
                    raise TimeoutError("audio pacing stalled")
                frame = pcm[index * FRAME:(index + 1) * FRAME] or bytes(FRAME)
                await asyncio.wait_for(self.audio(frame), .5)
                s["frames"] += 1
            if receiver.done():
                await receiver
        finally:
            receiver.cancel()
            await asyncio.gather(receiver, return_exceptions=True)
        s["output_ms"] = s["audio_bytes"] // 48
        if "asr_ms" in s and "first_audio_ms" in s:
            s["asr_to_first_audio_ms"] = s["first_audio_ms"] - s["asr_ms"]
        return (s["transcribed"] and s["voiced"] and
                (s["cancel_ack"] if mode == "interrupt" else
                 s["end"] and s["answer_matched"] and s["tools"] == int(mode == "tool")))


async def run(mode, pcm, config, output=None):
    provider = Probe(config)
    result = provider.stats
    result.update(stage=mode, passed=False)
    try:
        result["passed"] = await provider.exchange(pcm, mode)
    except Exception as exc:
        result["error"] = type(exc).__name__
        response = getattr(exc, "response", None)
        if response is not None:
            result["http"] = response.status_code
            try:
                body = json.loads(response.body)
                result["code"] = error_code(body)
                # Classify confirmed gateway messages only. Unknown messages
                # may contain request headers or account information.
                error = body.get("error") if isinstance(body, dict) else None
                message = error.get("message") if isinstance(error, dict) else None
                if response.status_code == 401 and message == "Invalid X-Api-Key":
                    result["reason"] = "invalid_api_key"
                elif response.status_code == 400 and message == "app key not found in header or query":
                    result["reason"] = "missing_api_key"
            except (ValueError, TypeError):
                pass
        elif getattr(exc, "code", None):
            result["code"] = error_code({"error": {"code": exc.code}})
    finally:
        try:
            await asyncio.wait_for(provider.close(), 5)
        except Exception as exc:
            result.update(passed=False, close_error=type(exc).__name__)
    if output and result["passed"]:
        with output.open("xb") as raw, wave.open(raw, "wb") as wav:
            wav.setparams((1, 2, 24000, 0, "NONE", ""))
            wav.writeframes(provider.reply)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=PROMPTS)
    parser.add_argument("wav", type=Path)
    parser.add_argument("--live", action="store_true", help="Send one clip to the billable service")
    parser.add_argument("--voice")
    parser.add_argument("--output", type=Path, help="Save a successful reply as a new 24 kHz WAV")
    args = parser.parse_args()
    pcm = load_audio(args.wav)
    if not args.live:
        print(json.dumps({"stage": args.stage, "pcm_ms": len(pcm) // 32, "live": False}))
        return 0
    if not os.environ.get("DOUBAO_DUPLEX_API_KEY", "").strip():
        parser.error("DOUBAO_DUPLEX_API_KEY is missing")
    if args.output and (args.output.exists() or not args.output.parent.is_dir()):
        parser.error("choose a new output file in an existing directory")
    config = {"duplex_voice": args.voice} if args.voice else {}
    result = asyncio.run(run(args.stage, pcm, config, args.output))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
