"""Cập nhật an toàn các thông số tối ưu cho AutoBot v4.7.6 FIX5 MM88 (giữ nguyên API_ID/API_HASH/SESSION_NAME)."""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

# Các thông số tối ưu đã khớp với bản v4.7.6 FIX5 MM88
UPDATES: dict[str, str] = {
    "CHANNEL_POLL_INTERVAL": "7.5",
    "TG_HOT_DIFF_STEP_SEC": "2.5",
    "TG_COLD_POLL_EVERY": "1",
    "TG_POLL_STARTUP_DELAY_SEC": "3.0",
    "LIVE_START_GRACE_SECONDS": "10.0",
    "SPOILER_FAST_PATH": "true",
    "SPOILER_PRIORITY_HOT": "true",
    "SPOILER_ONLY_MODE": "false",
    "TURNSTILE_PROACTIVE_REFRESH_SECONDS": "300",
    "OCR_REMOTE_CHUNK_KB": "512",
    "MAX_OCR_VIDEO_MB": "50.0",
    "LLWIN_MAX_OCR_VIDEO_MB": "50.0",
    "XX88_MAX_BURST": "4",
    "LOG_MAX_LINES": "0",
    "TELEGRAM_INBOX_DRAIN_INTERVAL": "0.5",
}

# Chỉ bổ sung nếu khóa chưa có trong .env (không ghi đè cấu hình riêng của người dùng)
DEFAULTS_IF_MISSING: dict[str, str] = {
    "MM88_FALLBACK_URLS": "https://mm88live.live/nhap-code",
    "FALLBACK_URL_RECHECK_SECONDS": "600",
    "OCR_MEDIA_BREAKER_SECONDS": "20",
    "OCR_MEDIA_BREAKER_THRESHOLD": "2",
    "LLWIN_MIN_CODE_LENGTH": "6",
    "LLWIN_MAX_CODE_LENGTH": "6",
    "TELEGRAM_STRICT_CHANNEL_VERIFY": "false",
    "TAMPERMONKEY_BRIDGE_ENABLED": "true",
    "TAMPERMONKEY_BRIDGE_HOST": "127.0.0.1",
    "TAMPERMONKEY_BRIDGE_PORT": "1942",
    "TAMPERMONKEY_BRIDGE_DOMAINS": "tangquaqq88.com",
    "TAMPERMONKEY_BRIDGE_KEY": "",
    "TAMPERMONKEY_BRIDGE_PICKUP_TIMEOUT_SECONDS": "5.0",
    "TAMPERMONKEY_BRIDGE_JOB_TIMEOUT_SECONDS": "110.0",
}


def main() -> int:
    env_path = (
        Path(sys.argv[1]).resolve()
        if len(sys.argv) > 1
        else (Path(__file__).resolve().parent / ".env")
    )
    if not env_path.exists():
        print(f"[SKIP] Khong tim thay {env_path}")
        return 1

    backup_path = env_path.with_name(env_path.name + ".bak")
    shutil.copy2(env_path, backup_path)

    lines = env_path.read_text(encoding="utf-8").splitlines()
    seen_updates: set[str] = set()
    existing_keys: set[str] = set()
    out: list[str] = []

    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            existing_keys.add(k)
            if k in UPDATES:
                if k not in seen_updates:
                    out.append(f"{k}={UPDATES[k]}")
                    seen_updates.add(k)
                continue
        out.append(line)

    missing_updates = [k for k in UPDATES if k not in seen_updates]
    missing_defaults = [k for k in DEFAULTS_IF_MISSING if k not in existing_keys]

    if missing_updates:
        out.append("")
        out.append("# ====== TOI UU SPOILER & DONG BO NHAN TIN (FIX5) ======")
        for k in missing_updates:
            out.append(f"{k}={UPDATES[k]}")

    if missing_defaults:
        out.append("")
        out.append("# ====== CAU HINH BO SUNG v4.7.6 FIX5 MM88 ======")
        for k in missing_defaults:
            out.append(f"{k}={DEFAULTS_IF_MISSING[k]}")

    tmp_path = env_path.with_name(env_path.name + ".tmp")
    tmp_path.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.replace(tmp_path, env_path)

    print(
        f"[OK] Da sao luu -> {backup_path.name} | "
        f"cap nhat {len(UPDATES)} thong so + bo sung {len(missing_defaults)} khoa moi vao {env_path} "
        f"(giu nguyen API_ID/API_HASH/SESSION_NAME)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
