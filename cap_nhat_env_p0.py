"""Cập nhật .env cho bản Telegram Updates P0 15/12/2026.

Chỉ sửa các khóa nhận tin dưới đây, giữ nguyên mọi khóa khác và không in
giá trị bí mật. Nếu có thay đổi, tạo bản sao lưu .env.p0.bak-<timestamp>.
Chạy trong thư mục bot: python cap_nhat_env_p0.py
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

UPDATES = {
    "TELEGRAM_CATCH_UP": "true",
    "CHANNEL_POLL_INTERVAL": "60",
    "TG_MAX_HOT_CHANNELS": "10",
    "TG_HOT_DIFF_STEP_SEC": "1.0",
    "TG_POLL_BATCH_SIZE": "50",
    "TG_COLD_POLL_EVERY": "1",
    "TG_CHANNEL_DIFF_LIMIT": "10",
    # PATCH_MARKER_2026-12-15-telegram-push-p0: mặc định tắt device push.
    # Chỉ đổi khi có token thật trong file riêng, không đặt token vào .env.
    "TELEGRAM_PUSH_TOKEN_TYPE": "0",
    "TELEGRAM_PUSH_TOKEN_FILE": "",
    "TELEGRAM_PUSH_SECRET_FILE": "",
    "TELEGRAM_PUSH_NO_MUTED": "false",
    "TELEGRAM_PUSH_APP_SANDBOX": "false",
    "TELEGRAM_PUSH_REREGISTER_HOURS": "24",
    "TELEGRAM_PUSH_UNREGISTER_ON_SHUTDOWN": "false",
    # PATCH_MARKER_2026-12-15-message-flow-p0
    "MESSAGE_WORKERS": "12",
    "MAX_CONCURRENT_PROCESSING": "16",
    "MESSAGE_QUEUE_MAXSIZE": "500",
    "DOMAIN_QUEUE_MAXSIZE": "100",
    "TELEGRAM_INBOX_DRAIN_BATCH": "100",
    "TELEGRAM_INBOX_DRAIN_INTERVAL": "0.05",
    "TELEGRAM_INBOX_LEASE_SECONDS": "60",
    "INBOX_RETRY_BASE_DELAY": "0.5",
    "INBOX_RETRY_MAX_DELAY": "15",
    "CODE_MAX_AGE_SECONDS": "60",
    "SPOILER_LATENCY_LOG_INTERVAL": "60",  # PATCH_MARKER_2026-12-15-spoiler-latency-p0
    "RX_AGE_LOG_INTERVAL": "60",  # PATCH_MARKER_2026-12-15-rx-age-diag-p0
    # PATCH_MARKER_2026-12-15-url-auto-learn
    "AUTO_URL_LEARN_ENABLED": "true",
    "AUTO_URL_LEARN_DOMAINS": "rr88live02.com,livemm88.net",
    "AUTO_URL_STATE_FILE": "data/site_active_urls.json",
    "AUTO_URL_CANDIDATE_COOLDOWN_SECONDS": "900",
    "AUTO_URL_FINGERPRINT_TIMEOUT_SECONDS": "4",
    "RR88_FALLBACK_URLS": "https://rr88live.live/nhap-code,https://liverr88.net/nhap-code,https://rr88live01.com/nhap-code",
    "MM88_FALLBACK_URLS": "https://mm88live.live/nhap-code",
}


PRESERVE_IF_PRESENT = {
    "TELEGRAM_PUSH_TOKEN_TYPE",
    "TELEGRAM_PUSH_TOKEN_FILE",
    "TELEGRAM_PUSH_SECRET_FILE",
    "TELEGRAM_PUSH_NO_MUTED",
    "TELEGRAM_PUSH_APP_SANDBOX",
    "TELEGRAM_PUSH_REREGISTER_HOURS",
    "TELEGRAM_PUSH_UNREGISTER_ON_SHUTDOWN",
    "AUTO_URL_LEARN_ENABLED",
    "AUTO_URL_LEARN_DOMAINS",
    "AUTO_URL_STATE_FILE",
    "AUTO_URL_CANDIDATE_COOLDOWN_SECONDS",
    "AUTO_URL_FINGERPRINT_TIMEOUT_SECONDS",
    "RR88_FALLBACK_URLS",
    "MM88_FALLBACK_URLS",
}


def update_env_text(text: str) -> tuple[str, list[str]]:
    lines = text.splitlines()
    seen: set[str] = set()
    changed: list[str] = []
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        key = None
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
        if key in UPDATES:
            if key in seen:
                # Bỏ dòng trùng phía sau để tránh giá trị cũ ghi đè.
                changed.append(key)
                continue
            seen.add(key)
            if key in PRESERVE_IF_PRESENT:
                out.append(line)
                continue
            new_line = f"{key}={UPDATES[key]}"
            if line != new_line:
                changed.append(key)
            out.append(new_line)
        else:
            out.append(line)
    missing = [key for key in UPDATES if key not in seen]
    if missing:
        if out and out[-1].strip():
            out.append("")
        out.append("# Telegram Updates P0 2026-12-15")
        for key in missing:
            out.append(f"{key}={UPDATES[key]}")
            changed.append(key)
    return "\n".join(out) + "\n", sorted(set(changed))


def main() -> int:
    env_path = Path(__file__).resolve().parent / ".env"
    if not env_path.exists():
        print("ENV_P0_FAIL: không thấy .env cạnh cap_nhat_env_p0.py")
        return 1
    old = env_path.read_text(encoding="utf-8")
    new, changed = update_env_text(old)
    if not changed:
        print("ENV_P0_OK: .env đã đúng, không thay đổi")
        return 0
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = env_path.with_name(f".env.p0.bak-{stamp}")
    backup.write_text(old, encoding="utf-8")
    env_path.write_text(new, encoding="utf-8")
    print("ENV_P0_OK: đã cập nhật khóa " + ", ".join(changed))
    print(f"ENV_P0_BACKUP: {backup.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
