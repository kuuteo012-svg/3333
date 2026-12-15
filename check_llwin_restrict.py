"""Kiem tra toan bo truong to_dict() cua kenh & tin LLwin + mo khoa sensitive_enabled neu dang tat."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime
from pathlib import Path

CHAT_ID = -1003873843218  # LLwin PHAT CODE MIEN PHI


def _safe(obj):
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    if isinstance(obj, bytes):
        return f"<bytes len={len(obj)}>"
    if isinstance(obj, dict):
        return {str(k): _safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_safe(x) for x in obj]
    return str(obj)


_SESSION_LOCK_HANDLE = None


def _acquire_bot_session_lock(session_name: str) -> bool:
    """FIX4: cùng cơ chế khoá với main_script._telegram_session_lock.

    Script này trước đây mở TelegramClient thứ hai trên cùng auth key mà không khoá,
    nên khi chạy song song với bot Telegram ngắt kết nối/báo 'Too many messages'.
    """
    global _SESSION_LOCK_HANDLE
    filename = session_name or "telegram_memory"
    if not filename.endswith(".session"):
        filename += ".session"
    path = Path(filename).resolve()
    handle = path.with_name(path.name + ".bot.lock").open("a+b")
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return False
    _SESSION_LOCK_HANDLE = handle  # giữ khoá đến khi script kết thúc
    return True


def _release_bot_session_lock() -> None:
    global _SESSION_LOCK_HANDLE
    handle = _SESSION_LOCK_HANDLE
    _SESSION_LOCK_HANDLE = None
    if handle is None:
        return
    try:
        handle.close()
    except Exception:
        pass


async def run_check(bot_dir: Path, out_file: Path) -> int:
    os.chdir(str(bot_dir))
    sys.path.insert(0, str(bot_dir))

    import telethon
    from telethon import TelegramClient
    from telethon.tl.alltlobjects import LAYER
    from telethon.tl.functions.account import (
        GetContentSettingsRequest,
        SetContentSettingsRequest,
    )
    from dotenv import load_dotenv

    load_dotenv(bot_dir / ".env")
    raw_api_id = (os.getenv("API_ID") or "").strip()
    try:
        api_id = int(raw_api_id) if raw_api_id else 0
    except ValueError:
        api_id = 0
    api_hash = (os.getenv("API_HASH") or "").strip()
    session_name = (os.getenv("SESSION_NAME") or "session_bot").strip()

    lines: list[str] = [
        f"TIME: {datetime.now().isoformat(timespec='seconds')}",
        f"TELETHON: {telethon.__version__} | LAYER: {LAYER} | API_ID: {api_id}",
    ]

    if not api_id or not api_hash:
        lines.append("ERROR: Thieu API_ID hoac API_HASH hop le trong .env")
        out_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print("[LOI] Thieu API_ID hoac API_HASH hop le trong .env")
        return 2

    if not _acquire_bot_session_lock(session_name):
        lines.append("ERROR: Bot dang chay va dang dung phien nay. Dung bot roi chay lai script.")
        out_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return 3

    client = TelegramClient(session_name, api_id, api_hash)
    try:
        await asyncio.wait_for(client.connect(), timeout=30.0)
        if not await client.is_user_authorized():
            lines.append("ERROR: Session chua dang nhap")
            out_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return 1

        me = await client.get_me()
        lines.append(
            f"ACCOUNT: @{getattr(me, 'username', None) or getattr(me, 'id', '?')} "
            f"| phone_prefix={str(getattr(me, 'phone', '') or '')[:4]} | DC{client.session.dc_id}"
        )

        # 1. Kiem tra cai dat noi dung nhay cam / gioi han cua tai khoan
        try:
            cs = await client(GetContentSettingsRequest())
            lines.append("CONTENT_SETTINGS_BEFORE: " + json.dumps(_safe(cs.to_dict()), ensure_ascii=False))
            if getattr(cs, "sensitive_can_change", False) and not getattr(cs, "sensitive_enabled", False):
                await client(SetContentSettingsRequest(sensitive_enabled=True))
                cs2 = await client(GetContentSettingsRequest())
                lines.append("CONTENT_SETTINGS_AFTER_ENABLE: " + json.dumps(_safe(cs2.to_dict()), ensure_ascii=False))
        except Exception as exc:
            lines.append(f"CONTENT_SETTINGS_ERR: {type(exc).__name__}: {exc}")

        # 2. Kiem tra entity kenh (title, username, restricted, restriction_reason)
        ent = await client.get_entity(CHAT_ID)
        ent_dict = {
            "id": getattr(ent, "id", None),
            "title": getattr(ent, "title", None),
            "username": getattr(ent, "username", None),
            "restricted": getattr(ent, "restricted", None),
            "restriction_reason": _safe([r.to_dict() for r in (getattr(ent, "restriction_reason", None) or ())]),
            "noforwards": getattr(ent, "noforwards", None),
            "left": getattr(ent, "left", None),
            "participants_count": getattr(ent, "participants_count", None),
        }
        lines.append("CHANNEL_INFO: " + json.dumps(ent_dict, ensure_ascii=False))

        # 3. In toan bo to_dict() cua 2 tin moi nhat (khong bo sot bat ky truong nao)
        msgs = await client.get_messages(ent, limit=2)
        for m in msgs:
            lines.append("")
            lines.append(f"--- FULL DICT MSG id={getattr(m, 'id', '?')} ---")
            lines.append(json.dumps(_safe(m.to_dict()), ensure_ascii=False, indent=2))

        out_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"[OK] Da xuat ket qua chi tiet vao: {out_file}")
        return 0
    except Exception as exc:
        lines.append(f"FATAL: {type(exc).__name__}: {exc}")
        out_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"[LOI] {type(exc).__name__}: {exc}")
        return 1
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
        _release_bot_session_lock()


def main() -> int:
    bot_dir = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else Path(__file__).resolve().parent
    if not bot_dir.exists():
        print(f"[LOI] Khong tim thay thu muc bot: {bot_dir}")
        return 2
    out_file = bot_dir / "llwin_full_dict.txt"
    return asyncio.run(run_check(bot_dir, out_file))


if __name__ == "__main__":
    raise SystemExit(main())
