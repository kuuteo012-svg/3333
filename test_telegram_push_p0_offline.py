"""Offline test Telegram Push P0 15/12/2026.

Chạy: python test_telegram_push_p0_offline.py
Kỳ vọng dòng cuối: TELEGRAM_PUSH_P0_TEST_PASS
"""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent


def load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


push = load("push_notifications_p0", "push_notifications.py")
env_tool = load("cap_nhat_env_push_p0", "cap_nhat_env_p0.py")


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def main() -> None:
    # 1) Mặc định tắt, không đăng ký token giả.
    cfg = push.PushDeviceConfig.from_config(SimpleNamespace())
    assert cfg.enabled is False
    calls = []

    async def fake_client(request):
        calls.append(request)
        return True

    registrar = push.PushDeviceRegistrar(fake_client, cfg)
    assert asyncio.run(registrar.register_once()) is False
    assert calls == []

    # 2) Validate token types.
    push.validate_push_token(2, "fcm-token", b"secret")
    push.validate_push_token(4, "https://push.example/endpoint")
    web_token = json.dumps({
        "endpoint": "https://push.example/sub",
        "keys": {
            "p256dh": b64url(b"\x04" + b"\x01" * 64),
            "auth": b64url(b"\x02" * 16),
        },
    })
    push.validate_push_token(10, web_token)
    for bad_type, bad_token, bad_secret in [
        (7, "anything", b""),
        (99, "anything", b""),
        (2, "", b""),
        (4, "http://push.example/endpoint", b""),
        (10, '{"endpoint":"https://x","keys":{}}', b""),
        (1, "apns-token", b"secret-not-allowed"),
    ]:
        try:
            push.validate_push_token(bad_type, bad_token, bad_secret)
        except ValueError:
            pass
        else:
            raise AssertionError((bad_type, bad_token))

    # 3) Payload classification.
    action = push.classify_push_payload(
        {"data": {"loc_key": "CHANNEL_MESSAGE_TEXT", "user_id": 42,
                  "custom": {"channel_id": 123, "msg_id": 9}}},
        self_user_id=42,
    )
    assert action.kind == "wakeup"
    action = push.classify_push_payload(
        {"data": {"loc_key": "MESSAGE_DELETED", "user_id": 42,
                  "custom": {"channel_id": 123, "messages": "1,2,2,3"}}},
        self_user_id=42,
    )
    assert action.kind == "cleanup" and action.message_ids == (1, 2, 3)
    action = push.classify_push_payload(
        {"data": {"loc_key": "DC_UPDATE", "custom": {"dc": 1, "addr": "1.2.3.4:443"}}}
    )
    assert action.kind == "refresh_config"
    action = push.classify_push_payload(
        {"data": {"loc_key": "SESSION_REVOKE", "user_id": 42}}, self_user_id=42,
        encrypted=False,
    )
    assert action.kind == "ignore_unencrypted_session_revoke"
    action = push.classify_push_payload(
        {"data": {"loc_key": "SESSION_REVOKE", "user_id": 42}}, self_user_id=42,
        encrypted=True,
    )
    assert action.kind == "session_revoke"
    action = push.classify_push_payload(
        {"data": {"loc_key": "MESSAGE_TEXT", "user_id": 99}}, self_user_id=42
    )
    assert action.kind == "ignore_other_account"

    # 4) Announcement dedup 7 ngày qua restart.
    with tempfile.TemporaryDirectory() as td:
        dedup = push.AnnouncementDedup(Path(td) / "ann.json")
        assert dedup.seen_or_add(123, now=1000) is False
        assert dedup.seen_or_add(123, now=1001) is True
        assert dedup.seen_or_add(123, now=1000 + 8 * 24 * 3600) is False

    # 5) Env updater thêm mặc định tắt nhưng không ghi đè cấu hình push thật.
    new, _ = env_tool.update_env_text("API_HASH=secret\n")
    assert "TELEGRAM_PUSH_TOKEN_TYPE=0" in new
    assert "TELEGRAM_PUSH_TOKEN_FILE=\n" in new
    old = "TELEGRAM_PUSH_TOKEN_TYPE=2\nTELEGRAM_PUSH_TOKEN_FILE=C:\\secret\\fcm.txt\n"
    new, _ = env_tool.update_env_text(old)
    assert "TELEGRAM_PUSH_TOKEN_TYPE=2" in new
    assert "TELEGRAM_PUSH_TOKEN_FILE=C:\\secret\\fcm.txt" in new

    # 6) Marker + tích hợp main/config.
    marker = "PATCH_MARKER_2026-12-15-telegram-push-p0"
    for name in ("push_notifications.py", "main_script.py", "config.py", "cap_nhat_env_p0.py"):
        assert marker in (ROOT / name).read_text(encoding="utf-8"), name
    main_src = (ROOT / "main_script.py").read_text(encoding="utf-8")
    assert "PushDeviceRegistrar" in main_src
    assert "UpdateServiceNotification" in main_src
    assert "registerDevice OK" in (ROOT / "push_notifications.py").read_text(encoding="utf-8")

    print("TELEGRAM_PUSH_P0_TEST_PASS")


if __name__ == "__main__":
    main()
