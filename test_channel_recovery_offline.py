"""Offline test P0-2 channel recovery (15/12/2026)."""
from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from channel_recovery import DeferredChannelRecovery  # noqa: E402

LOG = logging.getLogger("test-channel-recovery")


class FatalError(Exception):
    pass


def make(cfg_map, accessible, warmed, **kw):
    """accessible: set cid truy cập được ngay; kênh trong `warm_unlocks` mở sau warm-up."""
    state = {"warm_calls": 0, "resolve_calls": 0}

    async def warm():
        state["warm_calls"] += 1
        accessible.update(warmed)

    async def resolve(cid):
        state["resolve_calls"] += 1
        if cid in accessible:
            return True
        raise ValueError("Could not find the input entity")

    rec = DeferredChannelRecovery(
        config_map=cfg_map,
        resolve=resolve,
        warm_cache=warm,
        fatal=(FatalError,),
        log=LOG,
        resolve_timeout=1.0,
        **kw,
    )
    return rec, state


async def t_recover_after_warmup():
    cfg_map = {-1001: {"name": "A"}}
    rec, st = make(cfg_map, accessible=set(), warmed={-1002, -1003})
    rec.defer(-1002, {"name": "B"})
    rec.defer(-1003, {"name": "C"})
    rec.defer(-1004, {"name": "D"})  # không bao giờ truy cập được
    got = await rec.attempt_once()
    assert sorted(got) == [-1003, -1002], got
    assert cfg_map[-1002] == {"name": "B"} and cfg_map[-1003] == {"name": "C"}
    assert -1004 not in cfg_map
    assert rec.pending == [-1004], rec.pending
    assert st["warm_calls"] == 1
    assert rec.recovered_total == 2


async def t_does_not_overwrite_existing_cfg():
    cfg_map = {-1002: {"name": "NEW"}}
    rec, _ = make(cfg_map, accessible={-1002}, warmed=set())
    rec.defer(-1002, {"name": "OLD"})
    await rec.attempt_once()
    assert cfg_map[-1002] == {"name": "NEW"}
    assert rec.pending == []


async def t_warm_every_n():
    cfg_map = {}
    rec, st = make(cfg_map, accessible=set(), warmed=set(), warm_every=3)
    rec.defer(-1, {})
    for _ in range(7):
        await rec.attempt_once()
    # lần thử 1, 4, 7 làm nóng cache
    assert st["warm_calls"] == 3, st


async def t_backoff_delays():
    rec, _ = make({}, accessible=set(), warmed=set(), delays=(1, 2, 5))
    assert [rec.delay_for(i) for i in (1, 2, 3, 4, 99)] == [1, 2, 5, 5, 5]


async def t_fatal_propagates_from_attempt():
    cfg_map = {}

    async def resolve(cid):
        raise FatalError("auth key duplicated")

    rec = DeferredChannelRecovery(
        config_map=cfg_map, resolve=resolve, fatal=(FatalError,), log=LOG
    )
    rec.defer(-1, {})
    try:
        await rec.attempt_once()
    except FatalError:
        pass
    else:
        raise AssertionError("FatalError phải được ném ra")
    assert rec.pending == [-1]


async def t_run_background_recovers_and_stops():
    cfg_map = {}
    accessible = set()
    seen = []
    rec, _ = make(
        cfg_map, accessible, warmed={-7},
        delays=(0.01,), on_recovered=lambda cid, cfg: seen.append(cid),
    )
    rec.defer(-7, {"name": "X"})
    stop = asyncio.Event()
    await asyncio.wait_for(rec.run(stop), timeout=3.0)
    assert cfg_map == {-7: {"name": "X"}} and seen == [-7]


async def t_run_stops_on_event():
    rec, _ = make({}, accessible=set(), warmed=set(), delays=(30.0,))
    rec.defer(-1, {})
    stop = asyncio.Event()
    task = asyncio.create_task(rec.run(stop))
    await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, timeout=2.0)
    assert rec.pending == [-1]


async def t_run_fatal_stops_quietly():
    async def resolve(cid):
        raise FatalError("x")

    rec = DeferredChannelRecovery(
        config_map={}, resolve=resolve, fatal=(FatalError,), log=LOG, delays=(0.01,)
    )
    rec.defer(-1, {})
    await asyncio.wait_for(rec.run(asyncio.Event()), timeout=2.0)
    assert rec.pending == [-1]


async def t_run_max_attempts():
    rec, st = make({}, accessible=set(), warmed=set(), delays=(0.01,), max_attempts=3)
    rec.defer(-1, {})
    await asyncio.wait_for(rec.run(asyncio.Event()), timeout=3.0)
    assert rec.attempts == 3 and rec.pending == [-1]


async def t_resolve_timeout_counts_as_failure():
    async def slow(cid):
        await asyncio.sleep(5)
        return True

    rec = DeferredChannelRecovery(
        config_map={}, resolve=slow, log=LOG, resolve_timeout=0.05
    )
    rec.defer(-1, {})
    assert await rec.attempt_once() == []
    assert rec.pending == [-1]


async def run_all():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("t_")]
    for fn in tests:
        await fn()
        print(f"PASS {fn.__name__}")
    print(f"OK {len(tests)}/{len(tests)}")


if __name__ == "__main__":
    asyncio.run(run_all())
