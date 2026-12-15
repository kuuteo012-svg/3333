"""Đo độ trễ spoiler theo từng chặng, không ghi mã/tài khoản.

PATCH_MARKER_2026-12-15-spoiler-latency-p0
"""
from __future__ import annotations

import logging
import math
import threading
import time
from collections import Counter, defaultdict, deque
from typing import Optional

STAGES = (
    "telegram_age_ms",
    "parse_ms",
    "schedule_ms",
    "rx_to_fire_ms",
    "submit_ms",
    "rx_to_result_ms",
)


def percentile(values, pct: float) -> float:
    data = sorted(float(v) for v in values if v is not None and math.isfinite(float(v)))
    if not data:
        return 0.0
    if len(data) == 1:
        return data[0]
    rank = (len(data) - 1) * max(0.0, min(100.0, pct)) / 100.0
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return data[int(rank)]
    return data[lo] * (hi - rank) + data[hi] * (rank - lo)


class SpoilerLatencyTracker:
    def __init__(self, *, max_samples: int = 500, log_interval: float = 60.0, log=None):
        self._max = max(20, int(max_samples))
        self._interval = max(10.0, float(log_interval))
        self._log = log or logging.getLogger("spoiler_latency")
        self._lock = threading.Lock()
        self._samples: dict[tuple[str, str], dict[str, deque]] = defaultdict(
            lambda: {stage: deque(maxlen=self._max) for stage in STAGES}
        )
        self._outcomes: dict[tuple[str, str], Counter] = defaultdict(Counter)
        self._last_log = time.monotonic()

    def record(
        self,
        domain: str,
        source: str,
        *,
        outcome: str = "",
        telegram_age_ms: Optional[float] = None,
        parse_ms: Optional[float] = None,
        schedule_ms: Optional[float] = None,
        rx_to_fire_ms: Optional[float] = None,
        submit_ms: Optional[float] = None,
        rx_to_result_ms: Optional[float] = None,
    ) -> None:
        key = (str(domain or "unknown"), str(source or "spoiler"))
        values = {
            "telegram_age_ms": telegram_age_ms,
            "parse_ms": parse_ms,
            "schedule_ms": schedule_ms,
            "rx_to_fire_ms": rx_to_fire_ms,
            "submit_ms": submit_ms,
            "rx_to_result_ms": rx_to_result_ms,
        }
        with self._lock:
            for stage, value in values.items():
                if value is not None and math.isfinite(float(value)) and float(value) >= 0:
                    self._samples[key][stage].append(float(value))
            if outcome:
                self._outcomes[key][str(outcome)] += 1
            now = time.monotonic()
            if now - self._last_log >= self._interval:
                self._last_log = now
                lines = self._summary_lines_locked()
            else:
                lines = []
        for line in lines:
            self._log.info(line)

    def _summary_lines_locked(self) -> list[str]:
        lines = []
        for (domain, source), stages in sorted(self._samples.items()):
            n = max((len(v) for v in stages.values()), default=0)
            if not n:
                continue
            parts = []
            for stage in STAGES:
                vals = stages[stage]
                if vals:
                    parts.append(
                        f"{stage}:p50={percentile(vals, 50):.0f}/p95={percentile(vals, 95):.0f}/n={len(vals)}"
                    )
            outcomes = ",".join(
                f"{k}={v}" for k, v in sorted(self._outcomes.get((domain, source), {}).items())
            )
            lines.append(
                f"[SpoilerLatency] domain={domain} source={source} samples={n} "
                + " ".join(parts)
                + (f" outcomes={outcomes}" if outcomes else "")
            )
        return lines

    def summary_lines(self) -> list[str]:
        with self._lock:
            return self._summary_lines_locked()
