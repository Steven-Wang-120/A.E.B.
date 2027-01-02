"""Opt into the cross-repository, no-network (except loopback) voice task check."""
import importlib.util
import json
import os
import subprocess
import sys
import wave
from pathlib import Path

import pytest


@pytest.mark.skipif(not os.getenv("ASTREX_ROOT") or not importlib.util.find_spec("astrbot"),
                    reason="requires EX checkout and AstrBot")
@pytest.mark.parametrize("stage, verified", [
    ("tasks", True), ("unverified", False), ("notify", True), ("notify_unverified", False),
    ("notify_busy", True), ("notify_playing", True), ("notify_barge", True),
])
def test_voice_task_closure(tmp_path, stage, verified):
    for name in ("create", "status", "other"):
        with wave.open(str(tmp_path / (name + ".wav")), "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", ""))
            wav.writeframes(b"\x00\x10" * 3200)
    script = Path(__file__).resolve().parents[1] / "scripts" / "verify_duplex_closure.py"
    env = os.environ.copy()
    env.pop("DOUBAO_DUPLEX_API_KEY", None)
    env["ASTREX_ROOT"] = str(Path(env["ASTREX_ROOT"]).resolve())
    # AstrBot binds db_helper at import, so isolate each run in its own interpreter.
    result = subprocess.run([sys.executable, str(script), stage, str(tmp_path), "--offline"],
                            cwd=tmp_path, env=env, capture_output=True, timeout=55)
    reports = [json.loads(line) for line in result.stdout.splitlines() if line.startswith(b'{"passed"')]
    assert result.returncode == 0 and reports and reports[-1]["passed"], reports
    row, = reports[-1]["stages"]
    assert row["rejected_peer"] and row["replayed"] and row["confirmed"] == 1
    assert row["goals"] == 2 and row["acks"] == 4
    if stage.startswith("notify"):
        assert row["notices"] == 1 and row["calls"] == ["robot_task"]
        assert row["task_events"][-1][-1] is verified
        assert row.get("notice_transcripts", 0) == int(stage != "notify_barge")
        return
    assert row["waiting_at_feedback"]
    assert row["returns"][-1]["verified"] is verified
    assert row["history_added"] == 4 and row["played"] == 2
