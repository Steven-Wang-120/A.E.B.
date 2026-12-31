"""Bounded, synthetic-only addressing probe with no real tools, storage, EX or devices."""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from astrbot_plugin_astrbotex_interaction.duplex.doubao import Doubao
from astrbot_plugin_astrbotex_interaction.duplex.host import Host
from astrbot_plugin_astrbotex_interaction.duplex.session import Session
from astrbot_plugin_astrbotex_interaction.scripts.verify_doubao_live import FRAME, load_audio


async def run(pcm, expect, config):
    stats = dict(frames=0, asr=0, generated_bytes=0, output_bytes=0, forwarded=0,
                 matched=False, tool_calls=0, records=0, finished=0, passed=False)
    clock = asyncio.get_running_loop().time
    final_at = None

    class Measured(Doubao):
        async def next(self):
            nonlocal final_at
            event = await super().next()
            if event.kind == "user" and event.value.strip():
                stats["asr"] += 1
                final_at = clock()
            if event.kind == "audio":
                stats["generated_bytes"] += len(event.value)
            return event

    class NoStorage(Host):
        async def record(self, user, answer):
            stats["records"] += 1
            stats["matched"] = answer.strip(" ！!。,.，\n") == "没问题"

        async def invoke(self, call):
            stats["tool_calls"] += 1
            return {"error": "unavailable"}

    async def send(kind, *data, **fields):
        if kind == "output":
            stats["output_bytes"] += len(data[0])
        elif kind == "transcript":
            stats["forwarded"] += 1
        elif kind == "finish":
            stats["finished"] += 1
            await session.receive(dict(type="played", stream=fields["stream"]), None)

    plugin = SimpleNamespace(context=SimpleNamespace(), plugin_config=config, duplex_readers={})
    session = Session(Measured(config), NoStorage(plugin, send), send,
                      wake_words=config.get("duplex_wake_words", ""))
    try:
        await asyncio.wait_for(session.start(), 10)
        start = clock()
        for i in range(600):
            due = start + i * .02
            await asyncio.sleep(max(0, due - clock()))
            if clock() - due > .2 or clock() - start >= 12:
                break
            if i * FRAME >= len(pcm) and final_at and clock() - final_at >= 3:
                break
            frame = pcm[i * FRAME:(i + 1) * FRAME] or bytes(FRAME)
            await asyncio.wait_for(session.receive({"type": "input"}, frame), .5)
            stats["frames"] += 1
        stats["observation_ms"] = round((clock() - final_at) * 1000) if final_at else 0
        stats["decision"] = session.decision
        valid = (not session.failed and stats["asr"] == 1 and stats["observation_ms"] >= 2950
                 and stats["frames"] * FRAME >= len(pcm) and not stats["tool_calls"])
        if expect == "silent":
            stats["passed"] = valid and not any(stats[k] for k in ("output_bytes", "finished", "records"))
        else:
            stats["passed"] = (valid and stats["records"] == stats["finished"] == 1
                               and stats["matched"] and stats["output_bytes"] > 0)
    finally:
        await asyncio.wait_for(session.close(), 6)
    return stats


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("expect", choices=["silent", "reply"])
    cli.add_argument("wav", type=Path)
    cli.add_argument("--live", action="store_true", help="Send a synthetic clip to the billable service")
    cli.add_argument("--wake-words", default="")
    args = cli.parse_args()
    pcm = load_audio(args.wav)
    if not args.live:
        print(json.dumps({"live": False, "pcm_ms": len(pcm) // 32}))
        return 0
    if not os.getenv("DOUBAO_DUPLEX_API_KEY", "").strip():
        cli.error("missing DOUBAO_DUPLEX_API_KEY")
    try:
        result = asyncio.run(run(pcm, args.expect, {"duplex_wake_words": args.wake_words}))
    except Exception as exc:
        result = dict(passed=False, error=type(exc).__name__)
    print(json.dumps(result))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
