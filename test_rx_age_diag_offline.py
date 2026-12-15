"""Offline test RxAge diag P0."""
from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("rx_diag_test", ROOT / "rx_diagnostics.py")
mod = importlib.util.module_from_spec(spec)
sys.modules["rx_diag_test"] = mod
spec.loader.exec_module(mod)


class UpdateNewChannelMessage:
    def __init__(self, channel_id, ts):
        self.message = SimpleNamespace(peer_id=SimpleNamespace(channel_id=channel_id), date=ts)


class UpdateEditChannelMessage(UpdateNewChannelMessage):
    pass


def main():
    now = 1_700_000_000.0
    tracker = mod.RxAgeTracker([-1000000001001], log_interval=3600)
    tracker.clock_offset_s = 0.25
    for age in (0.5, 1.5, 3.0, 7.0):
        tracker.observe(UpdateNewChannelMessage(1001, now - age), lambda m: datetime.fromtimestamp(m.date, timezone.utc), now=now)
    tracker.observe(UpdateEditChannelMessage(1001, now - 12), lambda m: datetime.fromtimestamp(m.date, timezone.utc), now=now)
    for cid in (2002, 2002, 3003):
        tracker.observe(UpdateNewChannelMessage(cid, now), lambda m: datetime.fromtimestamp(m.date, timezone.utc), now=now)
    lines = tracker.summary_lines()
    assert "in_config=5" in lines[0] and "outside=3" in lines[0]
    assert "outside_channels=2" in lines[0] and "edited=1" in lines[0]
    assert "clock_offset_local_minus_server=+0.25s" in lines[0]
    assert any("[RxAgeChannel] chat=-1000000001001 n=5" in x for x in lines)
    marker = "PATCH_MARKER_2026-12-15-rx-age-diag-p0"
    for name in ("rx_diagnostics.py", "main_script.py"):
        assert marker in (ROOT / name).read_text(encoding="utf-8")
    print("RX_AGE_DIAG_TEST_PASS")


if __name__ == "__main__":
    main()
