"""Offline test spoiler latency P0."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("spoiler_latency_test", ROOT / "spoiler_latency.py")
mod = importlib.util.module_from_spec(spec)
sys.modules["spoiler_latency_test"] = mod
spec.loader.exec_module(mod)


def main():
    assert mod.percentile([100], 95) == 100
    assert abs(mod.percentile(list(range(101)), 50) - 50) < 0.001
    assert abs(mod.percentile(list(range(101)), 95) - 95) < 0.001
    tracker = mod.SpoilerLatencyTracker(log_interval=3600)
    for i in range(20):
        tracker.record(
            "example.com", "spoiler", outcome="success" if i < 2 else "wrong_code",
            telegram_age_ms=1000 + i * 100, parse_ms=2, schedule_ms=0,
            rx_to_fire_ms=5, submit_ms=200 + i, rx_to_result_ms=205 + i,
        )
    tracker.record("example.com", "spoiler", outcome="token_not_ready")
    lines = tracker.summary_lines()
    assert len(lines) == 1
    line = lines[0]
    for expected in ("[SpoilerLatency]", "telegram_age_ms:p50=", "parse_ms:p50=2",
                     "rx_to_fire_ms:p50=5", "submit_ms:p50=", "token_not_ready=1"):
        assert expected in line, line
    assert "ABC123" not in line
    marker = "PATCH_MARKER_2026-12-15-spoiler-latency-p0"
    for name in ("spoiler_latency.py", "main_script.py"):
        assert marker in (ROOT / name).read_text(encoding="utf-8")
    print("SPOILER_LATENCY_TEST_PASS")


if __name__ == "__main__":
    main()
