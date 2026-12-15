"""Low-overhead runtime diagnostics; no message contents, credentials or network calls."""
from __future__ import annotations

import asyncio
import logging
import math
import sys
import threading
import time
import traceback
from collections import Counter


class RawUpdateStats:
    """Loop-owned bounded counts; drain once per reporting interval."""
    def __init__(self):
        self._counts = Counter()
        self._start = time.monotonic()

    def observe(self, update):
        name = type(update).__name__
        if name not in self._counts and len(self._counts) >= 63:
            name = "other"
        self._counts[name] += 1

    def drain(self):
        now = time.monotonic()
        counts, self._counts = self._counts, Counter()
        elapsed = max(0.001, now - self._start)
        self._start = now
        return sum(counts.values()), elapsed, dict(counts.most_common())


def lag_summary(samples):
    if not samples:
        return 0.0, 0.0, 0
    ordered = sorted(samples)
    return ordered[math.ceil(len(ordered) * 0.95) - 1], ordered[-1], sum(x >= 1000 for x in ordered)


class LoopDiagnostics:
    """Probe scheduling latency; separate watchdog detects missed ticks.

    CPU is process-wide and main-thread CPU, not proof of a particular cause.
    The optional psutil sample is taken off-loop; no Telethon objects cross threads.
    """
    def __init__(self, logger: logging.Logger, state, raw: RawUpdateStats, *,
                 interval=0.25, report_interval=60.0, stall_threshold=2.5):
        self.log = logger
        self.state = state
        self.raw = raw
        self.interval = interval
        self.report_interval = report_interval
        self.stall_threshold = stall_threshold
        self._stop = threading.Event()
        self._tick = time.monotonic()
        self._thread = None
        self._ident = None

    def _resources(self):
        try:
            import psutil
            proc = psutil.Process()
            mem = psutil.virtual_memory()
            return (f"rss_mb={proc.memory_info().rss / 1048576:.0f} "
                    f"available_mb={mem.available / 1048576:.0f} "
                    f"threads={proc.num_threads()} logical_cpus={psutil.cpu_count()}")
        except Exception:
            return "resource_sample=unavailable"

    def _watch(self):
        reported = None
        while not self._stop.wait(0.25):
            tick = self._tick
            stalled = time.monotonic() - tick
            if stalled >= self.stall_threshold and tick != reported:
                reported = tick
                try:
                    frame = sys._current_frames().get(self._ident)
                    stack = ''.join(traceback.format_stack(frame, limit=18)) if frame else '(no frame)'
                    self.log.warning('[EventLoop-Stack] tick_gap=%.1fs %s\n%s', stalled, self._resources(), stack)
                except Exception:
                    pass

    async def run(self):
        self._ident = threading.get_ident()
        self._tick = time.monotonic()
        self._thread = threading.Thread(target=self._watch, name='rx5-loop-watchdog', daemon=True)
        self._thread.start()
        start = self._tick
        process_start, thread_start = time.process_time(), time.thread_time()
        samples = []
        try:
            while self.state.is_running:
                expected = time.monotonic() + self.interval
                await asyncio.sleep(self.interval)
                now = time.monotonic()
                self._tick = now
                lag = max(0., (now - expected) * 1000.)
                self.state.event_loop_lag_ms = lag
                samples.append(lag)
                if lag >= 1000:
                    self.log.warning('[EventLoop] lag=%.0fms raw_updates=%s', lag, self.state.raw_update_count)
                if now - start >= self.report_interval:
                    elapsed = now - start
                    pc, tc = time.process_time(), time.thread_time()
                    p95, maximum, stalls = lag_summary(samples)
                    self.log.info('[LoopProfile] window=%.1fs samples=%s p95_ms=%.1f max_ms=%.1f stalls_1s=%s process_cpu_one_core_pct=%.1f loop_thread_cpu_one_core_pct=%.1f',
                                  elapsed, len(samples), p95, maximum, stalls,
                                  100*(pc-process_start)/elapsed, 100*(tc-thread_start)/elapsed)
                    total, seconds, counts = self.raw.drain()
                    self.log.info('[RawProfile] window=%.1fs count=%s rate=%.2f/s types=%s', seconds, total, total/seconds, counts)
                    samples.clear()
                    start, process_start, thread_start = now, pc, tc
        finally:
            self._stop.set()
            # Do not block loop waiting on a diagnostic thread (e.g. file logger).


# PATCH_MARKER_2026-12-15-rx-age-diag-p0
def _percentile(values, pct):
    data = sorted(values)
    if not data:
        return 0.0
    rank = (len(data) - 1) * pct / 100.0
    lo, hi = math.floor(rank), math.ceil(rank)
    return data[lo] if lo == hi else data[lo] * (hi - rank) + data[hi] * (rank - lo)


class RxAgeTracker:
    """Đo tuổi tin Raw và tỷ lệ update ngoài config; không ghi nội dung tin."""

    def __init__(self, configured_chat_ids, *, log_interval=60.0, log=None):
        self.configured = {int(c) for c in configured_chat_ids}
        self.interval = max(10.0, float(log_interval))
        self.log = log or logging.getLogger("rx_age")
        self._start = time.monotonic()
        self._reset()
        self.clock_offset_s = None  # local - Telegram server

    def _reset(self):
        self.in_count = 0
        self.out_count = 0
        self.out_channels = Counter()
        self.ages = []
        self.by_channel = {}
        self.edited = 0
        self.buckets = Counter()

    @staticmethod
    def _chat_id(item):
        msg = getattr(item, "message", None)
        peer = getattr(msg, "peer_id", None)
        cid = getattr(peer, "channel_id", None) or getattr(item, "channel_id", None)
        if cid is None:
            chat_id = getattr(peer, "chat_id", None)
            return -int(chat_id) if chat_id else None
        cid = int(cid)
        return cid if cid < -1000000000000 else -1000000000000 - cid

    def observe(self, update, message_time_fn, *, now=None):
        now = time.time() if now is None else float(now)
        nested = getattr(update, "updates", None)
        items = nested if isinstance(nested, (list, tuple)) else (update,)
        for item in items:
            if type(item).__name__ not in ("UpdateNewChannelMessage", "UpdateEditChannelMessage"):
                continue
            cid = self._chat_id(item)
            if cid is None:
                continue
            if cid not in self.configured:
                self.out_count += 1
                if len(self.out_channels) < 2000 or cid in self.out_channels:
                    self.out_channels[cid] += 1
                continue
            self.in_count += 1
            if type(item).__name__ == "UpdateEditChannelMessage":
                self.edited += 1
            msg = getattr(item, "message", None)
            mdate = message_time_fn(msg) if msg is not None else None
            if mdate is None:
                continue
            age = now - mdate.timestamp()
            if -60 <= age <= 3600:
                self.ages.append(age)
                self.by_channel.setdefault(cid, []).append(age)
                bucket = "<=1s" if age <= 1 else "1-2s" if age <= 2 else "2-5s" if age <= 5 else "5-10s" if age <= 10 else ">10s"
                self.buckets[bucket] += 1
        if time.monotonic() - self._start >= self.interval:
            lines = self.summary_lines()
            self._start = time.monotonic()
            self._reset()
            for line in lines:
                self.log.info(line)

    def summary_lines(self):
        total = self.in_count + self.out_count
        if not total:
            return []
        offset = "unknown" if self.clock_offset_s is None else f"{self.clock_offset_s:+.2f}s"
        lines = [
            "[RxAge] window=%.0fs in_config=%d outside=%d outside_ratio=%.1f%% outside_channels=%d edited=%d "
            "age_p50=%.2fs age_p95=%.2fs age_max=%.2fs buckets=%s clock_offset_local_minus_server=%s"
            % (
                self.interval, self.in_count, self.out_count,
                (100.0 * self.out_count / total if total else 0.0),
                len(self.out_channels), self.edited,
                _percentile(self.ages, 50), _percentile(self.ages, 95),
                max(self.ages) if self.ages else 0.0,
                dict(self.buckets), offset,
            )
        ]
        ranked = sorted(
            ((cid, vals) for cid, vals in self.by_channel.items() if len(vals) >= 2),
            key=lambda kv: _percentile(kv[1], 95), reverse=True,
        )[:10]
        for cid, vals in ranked:
            lines.append(
                "[RxAgeChannel] chat=%s n=%d age_p50=%.2fs age_p95=%.2fs age_max=%.2fs"
                % (cid, len(vals), _percentile(vals, 50), _percentile(vals, 95), max(vals))
            )
        return lines
