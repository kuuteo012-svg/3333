"""Offline test Telegram Updates P0 15/12/2026.

Chạy: python test_telegram_updates_p0_offline.py
Kỳ vọng dòng cuối: TELEGRAM_P0_TEST_PASS
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import types
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent

# Stub tối thiểu để test không cần Telethon/session thật.
telethon = types.ModuleType("telethon")
tl = types.ModuleType("telethon.tl")
functions = types.ModuleType("telethon.tl.functions")
functions.PingRequest = object
sys.modules.setdefault("telethon", telethon)
sys.modules.setdefault("telethon.tl", tl)
sys.modules.setdefault("telethon.tl.functions", functions)

freshness = types.ModuleType("freshness")
freshness.age_seconds = lambda value: 0.0
freshness.telegram_message_time = lambda msg: getattr(msg, "date", None)
sys.modules["freshness"] = freshness


def load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


tg = load("tg_ingest_p0", "tg_ingest.py")
env_tool = load("cap_nhat_env_p0_test", "cap_nhat_env_p0.py")


def msg(mid: int, text: str = "ABC123"):
    return SimpleNamespace(
        id=mid,
        date=datetime.now(timezone.utc),
        edit_date=None,
        text=text,
        message=text,
        entities=(),
        media=None,
        peer_id=SimpleNamespace(channel_id=1),
    )


def main() -> None:
    # 1) Guardrail cấu hình: poll cold >=60, batch >=50, hot <=10, step <=1.
    os.environ.update({
        "CHANNEL_POLL_INTERVAL": "25",
        "TG_POLL_BATCH_SIZE": "8",
        "TG_MAX_HOT_CHANNELS": "22",
        "TG_HOT_DIFF_STEP_SEC": "2.5",
        "TG_CHANNEL_DIFF_LIMIT": "5",
    })
    cfg = tg.ReceiverConfig.from_config(SimpleNamespace())
    assert cfg.poll_interval == 60.0, cfg
    assert cfg.poll_batch_size == 50, cfg
    assert cfg.max_hot_channels == 10, cfg
    assert cfg.push_keepwarm_step_seconds == 1.0, cfg
    assert cfg.channel_diff_limit == 10, cfg

    chats = [-1000000000000 - i for i in range(1, 23)]
    now = [1000.0]
    receiver = tg.TelegramReceiver(
        SimpleNamespace(is_connected=lambda: True),
        chats,
        lambda env: None,
        hot_chats_provider=lambda: chats,
        cfg=cfg,
        clock=lambda: now[0],
    )
    first = receiver._get_hot_chats()
    assert len(first) == 10, first
    now[0] += 31.0
    second = receiver._get_hot_chats()
    assert len(second) == 10 and second != first, (first, second)

    # 2) Raw push không nâng manual pts qua gap.
    cid = chats[0]
    receiver._channel_pts[cid] = 100
    update_cls = type("UpdateNewChannelMessage", (), {})
    item = update_cls()
    item.message = msg(10)
    item.pts = 150
    item.pts_count = 1
    update = SimpleNamespace(updates=[item], users=[], chats=[])
    receiver.on_raw_update(update)
    assert receiver._channel_pts[cid] == 100, receiver._channel_pts

    # 3) Diff final=false phân trang tiếp và tôn trọng timeout server.
    receiver._channel_pts[cid] = 100
    resp = SimpleNamespace(
        pts=105,
        timeout=7,
        final=False,
        new_messages=[msg(11)],
        other_updates=[],
        users=[],
        chats=[],
    )
    receiver._handle_channel_diff_response(cid, 100, resp)
    assert receiver._channel_pts[cid] == 105
    assert cid in receiver._urgent_diff_set
    assert abs(receiver._channel_next_diff_at[cid] - (now[0] + 7)) < 0.001

    # 4) Sink lỗi thì không tiến pts.
    def bad_sink(env):
        raise RuntimeError("disk full")

    receiver2 = tg.TelegramReceiver(
        SimpleNamespace(is_connected=lambda: True),
        [cid],
        bad_sink,
        cfg=cfg,
        clock=lambda: now[0],
    )
    receiver2._channel_pts[cid] = 200
    receiver2._handle_channel_diff_response(
        cid,
        200,
        SimpleNamespace(
            pts=210,
            timeout=None,
            final=True,
            new_messages=[msg(12)],
            other_updates=[],
            users=[],
            chats=[],
        ),
    )
    assert receiver2._channel_pts[cid] == 200
    assert abs(receiver2._channel_next_diff_at[cid] - (now[0] + 1)) < 0.001

    # 5) Adapter không gọi session.process_entities đồng bộ.
    calls = {"process_entities": 0}

    class FakeSender:
        async def send(self, request):
            return SimpleNamespace(messages=[], chats=[], users=[])

    class FakeSession:
        def process_entities(self, result):
            calls["process_entities"] += 1

    class FakeRequest:
        async def resolve(self, client, utils):
            return None

    fake_client = SimpleNamespace(_sender=FakeSender(), session=FakeSession())
    adapter = tg.TelethonAdapter(fake_client)
    # telethon.utils chỉ cần tồn tại cho import trong adapter.call.
    utils = types.ModuleType("telethon.utils")
    sys.modules["telethon.utils"] = utils
    telethon.utils = utils
    asyncio.run(adapter.call(FakeRequest()))
    assert calls["process_entities"] == 0

    # 6) Env updater giữ bí mật/khóa khác, bỏ dòng trùng.
    old = "API_HASH=secret\nTELEGRAM_CATCH_UP=false\nTELEGRAM_CATCH_UP=false\nCHANNEL_POLL_INTERVAL=25\n"
    new, changed = env_tool.update_env_text(old)
    assert "API_HASH=secret" in new
    assert new.count("TELEGRAM_CATCH_UP=true") == 1
    assert "CHANNEL_POLL_INTERVAL=60" in new
    assert "TG_MAX_HOT_CHANNELS=10" in new
    assert "TELEGRAM_CATCH_UP" in changed

    # 7) Marker + thứ tự handler trước client.start trong main_script.
    main_src = (ROOT / "main_script.py").read_text(encoding="utf-8")
    tg_src = (ROOT / "tg_ingest.py").read_text(encoding="utf-8")
    config_src = (ROOT / "config.py").read_text(encoding="utf-8")
    marker = "PATCH_MARKER_2026-12-15-telegram-updates-p0"
    for src in (main_src, tg_src, config_src):
        assert marker in src
    assert main_src.index("await setup_telegram_handler()") < main_src.index('logger.warning("🔥 client.start()...")')
    assert "catch_up=bool(getattr(Config, \"TELEGRAM_CATCH_UP\", True))" in main_src
    assert main_src.count("GetStateRequest") == 1  # chỉ đo lệch đồng hồ RxAge, không bỏ kết quả
    assert "reconnect catch-up enqueued" in main_src

    print("TELEGRAM_P0_TEST_PASS")


if __name__ == "__main__":
    main()
