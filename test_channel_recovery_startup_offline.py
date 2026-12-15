"""Offline test P0-2: luồng khởi động trích trực tiếp từ main_script.py (15/12/2026).

Không import main_script (cần telethon/playwright...). Thay vào đó trích bằng AST
các hàm đã vá rồi chạy với client/Config giả, nên test luôn bám đúng code thật.
"""
from __future__ import annotations

import ast
import asyncio
import logging
import os
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from channel_recovery import DeferredChannelRecovery  # noqa: E402

SRC = (ROOT / "main_script.py").read_text(encoding="utf-8")
TREE = ast.parse(SRC)


def grab(name: str) -> str:
    for node in ast.walk(TREE):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return textwrap.dedent(ast.get_source_segment(SRC, node))
    raise AssertionError(f"không thấy hàm {name} trong main_script.py")


class AuthKeyDuplicatedError(Exception):
    pass


class FakeClient:
    """Entity chỉ resolve được khi: đã nằm trong `known`, hoặc sau get_dialogs() nếu thuộc `unlock`."""

    def __init__(self, known, unlock):
        self.known, self.unlock, self.dialog_calls = set(known), set(unlock), 0

    async def get_dialogs(self, limit=None):
        self.dialog_calls += 1
        self.known |= self.unlock
        return [object()] * len(self.known)

    async def get_entity(self, cid):
        if cid in self.known:
            return SimpleNamespace(id=abs(cid), title=str(cid))
        raise ValueError(f"Could not find the input entity for {cid}")


def build_ns(client, channel_ids):
    cfg = {cid: {"name": f"CH{cid}", "enabled": True} for cid in channel_ids}
    config = SimpleNamespace(
        CHANNEL_CONFIG=cfg, TELEGRAM_CHANNEL_TIMEOUT=2.0, TELEGRAM_DIALOG_SYNC_TIMEOUT=5.0
    )
    log = logging.getLogger("sim")
    ns = {
        "asyncio": asyncio, "os": os, "client": client, "Config": config, "logger": log,
        "AuthKeyDuplicatedError": AuthKeyDuplicatedError,
        "DeferredChannelRecovery": DeferredChannelRecovery,
        "bot_state": SimpleNamespace(bg_tasks=set()),
        "_shutdown_event": asyncio.Event(),
        "_channel_recovery": None, "_channel_recovery_task": None,
    }

    async def sync_telegram_dialogs():
        return True  # TELEGRAM_SYNC_DIALOGS=false như .env thật

    async def verify_telegram_session():
        return True

    ns["sync_telegram_dialogs"] = sync_telegram_dialogs
    ns["verify_telegram_session"] = verify_telegram_session
    for fn in (
        "_recovery_env_flag", "_recovery_env_float", "_warm_telegram_entity_cache",
        "_resolve_channel_for_recovery", "_on_channel_recovered",
        "verify_channels_and_get_ids", "_init_telegram_phase",
    ):
        exec(grab(fn), ns)
    return ns, config


async def t_cold_cache_recovered_by_warmup():
    """Session mới: 6 kênh, 4 kênh mở sau get_dialogs, 2 kênh thật sự không vào được."""
    ids = [-1001, -1002, -1003, -1004, -1005, -1006]
    cl = FakeClient(known={-1001, -1002}, unlock={-1003, -1004})
    ns, config = build_ns(cl, ids)
    await ns["_init_telegram_phase"]()
    assert cl.dialog_calls == 1, cl.dialog_calls
    assert sorted(config.CHANNEL_CONFIG) == [-1004, -1003, -1002, -1001] or \
        set(config.CHANNEL_CONFIG) == {-1001, -1002, -1003, -1004}, config.CHANNEL_CONFIG
    rec = ns["_channel_recovery"]
    assert rec is not None and rec.pending == [-1006, -1005], rec.pending
    task = ns["_channel_recovery_task"]
    assert task is not None and task in ns["bot_state"].bg_tasks
    # kênh -1005 sau đó vào được -> được trả lại CHANNEL_CONFIG
    cl.known.add(-1005)
    got = await rec.attempt_once()
    assert got == [-1005] and -1005 in config.CHANNEL_CONFIG
    assert rec.pending == [-1006]
    ns["_shutdown_event"].set()
    await asyncio.wait_for(task, timeout=2.0)


async def t_all_missing_no_longer_fatal():
    """Cache rỗng 100%: code cũ ném RuntimeError, code mới làm nóng rồi chạy tiếp."""
    ids = [-2001, -2002, -2003]
    cl = FakeClient(known=set(), unlock=set(ids))
    ns, config = build_ns(cl, ids)
    await ns["_init_telegram_phase"]()
    assert set(config.CHANNEL_CONFIG) == set(ids)
    assert ns["_channel_recovery"] is None  # không có gì phải khôi phục nền


async def t_healthy_start_does_not_call_get_dialogs():
    ids = [-3001, -3002]
    cl = FakeClient(known=set(ids), unlock=set())
    ns, config = build_ns(cl, ids)
    await ns["_init_telegram_phase"]()
    assert cl.dialog_calls == 0, "khởi động bình thường không được gọi get_dialogs"
    assert set(config.CHANNEL_CONFIG) == set(ids)


async def t_flag_off_keeps_old_behaviour():
    ids = [-4001, -4002]
    cl = FakeClient(known={-4001}, unlock={-4002})
    os.environ["TELEGRAM_CHANNEL_RECOVERY"] = "false"
    try:
        ns, config = build_ns(cl, ids)
        await ns["_init_telegram_phase"]()
    finally:
        os.environ.pop("TELEGRAM_CHANNEL_RECOVERY", None)
    assert cl.dialog_calls == 0
    assert set(config.CHANNEL_CONFIG) == {-4001}, "tắt cờ => pop như cũ"
    assert ns["_channel_recovery"] is None


async def t_verify_only_subset():
    ids = [-5001, -5002, -5003]
    cl = FakeClient(known=set(ids), unlock=set())
    ns, _ = build_ns(cl, ids)
    got = await ns["verify_channels_and_get_ids"](only=[-5002])
    assert set(got) == {-5002}


async def run_all():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("t_")]
    for fn in tests:
        await fn()
        print(f"PASS {fn.__name__}")
    print(f"OK {len(tests)}/{len(tests)}")


if __name__ == "__main__":
    asyncio.run(run_all())
