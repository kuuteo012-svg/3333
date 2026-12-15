"""Offline test message flow P0 15/12/2026."""
from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent
logger_setup = types.ModuleType("logger_setup")
import logging
logger_setup.logger = logging.getLogger("test")
sys.modules["logger_setup"] = logger_setup


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


qm = load("queue_manager_flow", "queue_manager.py")
env_tool = load("cap_nhat_env_flow", "cap_nhat_env_p0.py")


def main():
    async def check_no_drop():
        manager = qm.QueueManager(soft_pct=0.75, hard_pct=0.95, cleanup_on_soft_limit=True)
        queue = asyncio.Queue(maxsize=10)
        for i in range(10):
            queue.put_nowait(i)
        manager.register("domain:test", queue)
        await manager._check_all()
        assert queue.qsize() == 10
        assert manager.snapshot()["domain:test"]["dropped"] == 0

    asyncio.run(check_no_drop())

    new, _ = env_tool.update_env_text("MESSAGE_WORKERS=6\nDOMAIN_QUEUE_MAXSIZE=500\n")
    assert "MESSAGE_WORKERS=12" in new
    assert "DOMAIN_QUEUE_MAXSIZE=100" in new
    assert "TELEGRAM_INBOX_LEASE_SECONDS=60" in new
    assert "CODE_MAX_AGE_SECONDS=60" in new

    marker = "PATCH_MARKER_2026-12-15-message-flow-p0"
    for name in ("queue_manager.py", "tg_ingest.py", "config.py", "main_script.py", "cap_nhat_env_p0.py"):
        assert marker in (ROOT / name).read_text(encoding="utf-8"), name
    main_src = (ROOT / "main_script.py").read_text(encoding="utf-8")
    assert "receiver_ref.mark_fast_handled" not in main_src
    assert "max_batch=128" in main_src
    print("MESSAGE_FLOW_P0_TEST_PASS")


if __name__ == "__main__":
    main()
