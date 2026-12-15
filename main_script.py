#!/usr/bin/env python3
"""Bot săn giftcode Telegram — BROWSER-ONLY.

Browser automation via Edge/CDP is the only submission route.

The bot never submits codes through HTTP APIs and does not use CAPTCHA-solving APIs.
Site-specific selectors and result handling live in browser_engine.py.
"""
from __future__ import annotations

# Entry-point guard must precede Telegram, logger, OCR and database imports.
if __name__ == "__main__":
    from instance_guard import acquire_process_guard

    acquire_process_guard()

import asyncio
import contextvars
import csv
import errno
import gc
import hashlib
import json
import os
import random
import re
import shutil
import socket
import sqlite3
import tempfile
import time
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import lru_cache
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

from telethon import TelegramClient, events
from telethon.utils import get_peer_id
from telethon.errors.rpcerrorlist import (
    AuthKeyDuplicatedError,
    AuthKeyUnregisteredError,
    SessionExpiredError,
    SessionRevokedError,
)
from telethon.network import ConnectionTcpAbridged
from telethon.tl.types import DocumentAttributeVideo, MessageEntitySpoiler

from config import Config, get_effective_domain_accounts, is_domain_enabled
from browser_site_profiles import get_site_profile
from logger_setup import logger, register_telethon_diag_client, reset_log_context, set_log_context
from push_notifications import AnnouncementDedup, PushDeviceConfig, PushDeviceRegistrar  # PATCH_MARKER_2026-12-15-telegram-push-p0
from spoiler_latency import SpoilerLatencyTracker  # PATCH_MARKER_2026-12-15-spoiler-latency-p0
from channel_recovery import DeferredChannelRecovery  # PATCH_MARKER_2026-12-15-channel-recovery-p0
from code_validator import CodeValidator
from cskh_code_parser import extract_cskh_codes
from image_code_extractor import (
    _OCR_EXECUTOR,
    VIDEO_FORMATS,
    extract_frames_from_video,
    get_image_extractor,
    warmup_image_extractor,
    shutdown_ocr_executor,
)
from database import init_database
from durable_inbox import DurableInbox
from tg_ingest import (
    IngressStage,
    ReceiverConfig,
    TelegramReceiver,
    extract_rich_message_media,
    extract_rich_message_text_and_spoilers,
    telegram_attachment_key,
    wait_for_telegram_connection,
)
from freshness import first_known_age, is_stale, telegram_message_time
from rx_diagnostics import LoopDiagnostics, RawUpdateStats, RxAgeTracker  # PATCH_MARKER_2026-12-15-rx-age-diag-p0
import url_fallback as _url_fb  # PATCH_MARKER_2026-12-15-url-auto-learn
from monitoring import init_monitoring, stop_monitoring
from features import (
    BOT_VERSION,
    command_registry,
    get_shutdown_handler,
    print_version_info,
    register_default_commands,
    setup_admin_commands,
)
from timing import RequestTimer, get_current_timer, reset_current_timer, set_current_timer
from account_cooldown import AccountCooldown
from media_download_manager import MediaDownloadManager, cleanup_stale_files
from ocr_pipeline import MediaOCRService, build_ocr_settings, mark_urgent_spoiler_active
from browser_adapter import BrowserEngineAdapter
from hybrid_token_harvester import (
    get_hybrid_harvester,
    is_hybrid_harvester_domain,
    notify_hybrid_batch_left,
    start_hybrid_harvester,
    stop_hybrid_harvester,
)
from tampermonkey_bridge import (
    get_tampermonkey_bridge,
    is_chrome_bridge_domain,
    is_tampermonkey_bridge_domain,
    start_tampermonkey_bridge,
    stop_tampermonkey_bridge,
    tampermonkey_bridge_domains,
)
from queue_manager import get_queue_manager, init_queue_manager
from dashboard import (
    disable_console_logging,
    report_download_finished,
    report_download_started,
    start_dashboard,
    stop_dashboard,
    update_dashboard,
)

# ═══ Browser engine ═══
# Browser engine is mandatory: submissions cannot use an HTTP/API fallback.
try:
    import browser_engine

    _BROWSER_ENGINE_OK = True
except Exception as _browser_import_err:  # pragma: no cover
    browser_engine = None
    _BROWSER_ENGINE_OK = False
    logger.error(
        f"❌ [Browser] Không load được browser_engine.py ({_browser_import_err}) — "
        f"Bot không thể submit khi browser_engine lỗi. "
        f"Kiểm tra: pip install playwright --break-system-packages"
    )

def _notify_browser_exhausted(domain: str, username: str) -> None:
    """Báo TabPool: account đã SUCCESS hôm nay → có thể nhường tab."""
    if browser_engine is not None:
        try:
            browser_engine.mark_account_exhausted(domain, username)
        except Exception:
            pass


def _prefilled_accounts_for(domain: str) -> list[str]:
    if is_tampermonkey_bridge_domain(domain):
        bridge = get_tampermonkey_bridge()
        if bridge is not None:
            try:
                return [str(x).lower() for x in bridge.connected_accounts(domain)]
            except Exception:
                return []
        return []
    if browser_engine is None:
        return []
    try:
        return [str(x).lower() for x in browser_engine.get_prefilled_accounts(domain)]
    except Exception:
        return []


# ✅ Executor riêng: tránh mặc định event loop share với OCR/DB/media.
# Nếu để None, nhiều task CPU-bound/IO-bound từ các domain cùng lúc sẽ chặn nhau.
_MEDIA_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="media-io")
_DB_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="db-io")
# ✅ Tách đường ghi ingress khỏi các thao tác state/maintenance của inbox.
# enqueue tin mới chỉ dùng pool 2 thread; claim/retry/complete/maintenance
# dùng pool state 4 thread nên retry-storm không làm chậm message mới.
_INBOX_INGRESS_EXECUTOR = ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="inbox-ingress",
)
_INBOX_STATE_EXECUTOR = ThreadPoolExecutor(
    max_workers=6,
    thread_name_prefix="inbox-state",
)
# Alias tạm thời để các call-site state hiện hữu giữ nguyên và dễ rà soát.
_INBOX_EXECUTOR = _INBOX_STATE_EXECUTOR

_SITE_LOG_LABELS = {
    "xx88code.com": "XX88",
    "rr88live02.com": "RR88",
    "gg88live.tv": "GG88",
    "livemm88.net": "MM88",
    "tangquaqq88.com": "QQ88",
    "hi88-freecode.pages.dev": "HI88",
    "llwincode.com": "LLWIN",
    "s8.codes": "S8",
    "getcodexx8bonus.pages.dev": "XX8",
    "v79code.com": "V79",
    "e39code.com": "E39",
    "b33code.net": "B33",
    "codecm88.com": "CM88",
    "code78k.online": "78WIN",
    "f168km.info": "F168",
    "fly88code.com": "FLY88",
    "f8bet9.co": "F8BET",
}
_PROMO_LABEL_INLINE_RE = re.compile(r"(?im)^\s*M(?:Ã|A|4){1,2}\s*[:\-]\s*[A-Za-z0-9_]{2,14}\s*$")
_PROMO_LABEL_ONLY_RE = re.compile(r"(?im)^\s*M(?:Ã|A|4){1,2}\s*[:\-]?\s*$")
_XX88_BIGWIN_RE = re.compile(r"^[A-Za-z0-9](\*[A-Za-z0-9]){4,}$")
_XX88_OCR_BANNER_TOKENS = frozenset(
    {
        "THUMAY", "TOPWIN", "MEGA", "LIVE", "MEGALIVE", "TANG", "QUA",
        "PHAT", "CODE", "FREE", "GIFTCODE", "GIFT", "BONUS", "PROMO",
        "PROMOTION", "KHUYENMAI", "VIP", "GAME", "WIN", "WINNER",
    }
)
_QQ88_OCR_NOISE_RE = re.compile(
    r"(?:SCAT{1,2}ER|SCARTER|EXTRABET|FREEGAME|FREESPIN|JACKPOT|"
    r"MEGAWIN|SUPERWIN|BIGWIN|AUTOSPIN|RETRIGGER|BUYFEATURE|"
    r"TOTALWIN|TOTALBET|MAXWIN|MINBET|MAXBET|PAYLINE|"
    r"OLYMPUS|ANUBIS|MAHJONG|AZTEC|OFAKIND|"
    r"DCHOIDPHTTI|DCHOI.*PHTTI|QUAY(?:MINPH|MIENPHI)|"
    r"WINMULTIPLIER|MULTIPLIER|BETVND|PROFITVND|BALANCEVND|"
    r"BET(?:SIZE|LEVEL)\d*|ROUND\d+|\d+WAYS)",
    re.IGNORECASE,
)
_QQ88_CAMEL_WORD_RE = re.compile(r"^[A-Z][a-z]{2,}(?:[A-Z][a-z]{1,})*$")
_QQ88_BANNER_NUM_RE = re.compile(r"^[A-Z]{5,}[0-9]{1,4}$")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_WWW_RE = re.compile(r"www\.\S+", re.IGNORECASE)
_TME_RE = re.compile(r"t\.me/\S+", re.IGNORECASE)
_DOMAIN_RE = re.compile(r"\b[a-zA-Z0-9.-]+\.(?:com|net|org|vn|app|info)\b", re.IGNORECASE)
_HASHTAG_RE = re.compile(r"#\S+")
_CURRENCY_RE = re.compile(r"\d[\d.,]{3,}\s*(?:VND|VNĐ)\b", re.IGNORECASE)
_CODE_MARKER_RE = re.compile(
    r"NHẬN\s+CODE(?:\s+NGAY)?|NHAN\s+CODE(?:\s+NGAY)?|"
    r"NHẬP\s+CODE|NHAP\s+CODE|PHÁT\s+CODE|PHAT\s+CODE|"
    r"CODE\s+FREE|FREE\s+CODE|GIFT\s*CODE|GIFTCODE|"
    r"TẶNG\s+CODE|TANG\s+CODE",
    re.IGNORECASE,
)
_NOISE_RE = re.compile(
    r"HTTP|WWW|\.COM|FACEBOOK|TELEGRAM|TIKTOK|ZALO|CSKH|BOT|CHECK\s+LINK|LINK",
    re.IGNORECASE,
)
_TOKEN_RE = re.compile(
    rf"[A-Za-z0-9{re.escape(getattr(Config, 'SPECIAL_CODE_CHARS_30', ''))}]"
    rf"{{{getattr(Config, 'CODE_MIN_LENGTH', 6)},{getattr(Config, 'CODE_MAX_LENGTH', 15) + 30}}}"
)
_ALNUM_TOKEN_RE = re.compile(r"[a-zA-Z0-9]{6,15}")
_KJC_LABEL_RE = re.compile(
    r"(?:NHẬN\s+CODE|NHAN\s+CODE|CODE)\s*(?:NGAY|NGÀY)?\s*[:\-–—]?\s*"
    r"(MM88|RR88|XX88|GG88)",
    re.IGNORECASE,
)
_KJC_SITE_RE = {
    key: re.compile(rf"\b{re.escape(key)}\b", re.IGNORECASE)
    for key in ("MM88", "RR88", "XX88", "GG88")
}


# ═══════════════════════════════════════════════════════════════
# BROWSER-ONLY SUBMISSION STATE
# ═══════════════════════════════════════════════════════════════
_browser_adapter = None
_durable_inbox = None
_inbox_drain_task = None
_channel_poll_task = None
_push_registrar = None  # PATCH_MARKER_2026-12-15-telegram-push-p0
_push_registrar_task = None
_channel_recovery = None  # PATCH_MARKER_2026-12-15-channel-recovery-p0
_channel_recovery_task = None
_announcement_dedup = AnnouncementDedup("data/push_announcements.json")
_spoiler_latency = SpoilerLatencyTracker(log_interval=float(os.getenv("SPOILER_LATENCY_LOG_INTERVAL", "60") or "60"), log=logger)  # PATCH_MARKER_2026-12-15-spoiler-latency-p0
_rx_age_tracker = None  # PATCH_MARKER_2026-12-15-rx-age-diag-p0
_inbox_wakeup = None
_receiver = None
_ingress_stage = None
_ingress_stage_task = None
_inbox_message_cache: dict[int, object] = {}
_recent_messages_by_key: dict[tuple[int, int], object] = {}
_INBOX_MSG_CACHE_MAX = 4000


def schedule_tracked_task(coro, task_set: set, name: str) -> asyncio.Task:
    """Create a tracked background task without an extra deployment module."""
    task = asyncio.create_task(coro, name=name)
    task_set.add(task)

    def _finish(done_task: asyncio.Task) -> None:
        task_set.discard(done_task)
        if done_task.cancelled():
            return
        try:
            error = done_task.exception()
        except asyncio.CancelledError:
            return
        if error is not None:
            logger.error("❌ Telegram ingress task lỗi: %s", error)

    task.add_done_callback(_finish)
    return task


def _get_browser_adapter():
    global _browser_adapter
    if _browser_adapter is None:
        if not _BROWSER_ENGINE_OK:
            raise RuntimeError("browser_engine không sẵn sàng")
        _browser_adapter = BrowserEngineAdapter(browser_engine)
    return _browser_adapter


# ═══════════════════════════════════════════════════════════════
# BOT STATE
# ═══════════════════════════════════════════════════════════════
class BotState:
    def __init__(self):
        self.is_running = True
        self._site_code_seen: dict = {}
        self.handler_registered = False
        self._last_cleanup_time = time.time()
        self.bg_tasks: set = set()
        self._channel_account_index: dict = {}
        self._domain_account_cursor: dict[str, int] = {}
        self._rotation_loaded_domains: set[str] = set()
        self._daily_used: set = set()
        self._daily_date: str = datetime.now().strftime("%Y-%m-%d")
        self._inflight_codes: set = set()
        self._inflight_accounts: set = set()
        self._parallel_account_reservations: dict[tuple[str, str], int] = {}
        # (domain, username_lower) -> thời điểm giao mã gần nhất, để xoay vòng tài khoản.
        self._account_last_dispatch: dict = {}
        # (domain, username_lower) -> monotonic deadline tạm né tài khoản chưa mở tab trên Edge CDP.
        self._account_no_tab_until: dict[tuple[str, str], float] = {}
        # (domain, CODE_UPPER) -> timestamp thấy gần nhất tại cửa vào để chặn trùng tức thời giữa các kênh mirror.
        self._recent_domain_codes: dict[tuple[str, str], float] = {}
        self._processed_message_hashes: dict = {}
        self._inbox_enqueued_ids: set[int] = set()
        self._work_item_enqueued_ids: set[int] = set()
        self.last_raw_update_at: float | None = None
        self.last_accepted_message_at: float | None = None
        self.raw_update_count: int = 0
        self.raw_update_stats = RawUpdateStats()
        self.accepted_message_count: int = 0
        self.event_loop_lag_ms: float = 0.0


bot_state = BotState()
BOT_START_TIME: datetime = datetime.now(timezone.utc)

_media_download_manager = MediaDownloadManager(
    max_concurrent=getattr(Config, "MAX_CONCURRENT_MEDIA_DOWNLOADS", 4),
    retries=getattr(Config, "MEDIA_DOWNLOAD_RETRIES", 1),
    retry_delay=getattr(Config, "MEDIA_DOWNLOAD_RETRY_DELAY", 0.5),
    max_size_bytes=(int(getattr(Config, "MEDIA_DOWNLOAD_MAX_SIZE_MB", 200)) * 1024 * 1024 if getattr(Config, "MEDIA_DOWNLOAD_MAX_SIZE_MB", 200) else None),
    fast_download=getattr(Config, "FAST_TELEGRAM_DOWNLOAD", False),
    fast_min_bytes=getattr(Config, "FAST_DOWNLOAD_MIN_BYTES", 4 * 1024 * 1024),
    fast_workers=getattr(Config, "FAST_DOWNLOAD_WORKERS", 6),
    fast_chunk_kb=getattr(Config, "FAST_DOWNLOAD_CHUNK_KB", 512),
)

client = None


def _create_telegram_client():
    return TelegramClient(
        Config.SESSION_NAME,
        Config.API_ID,
        Config.API_HASH,
        device_model="Desktop Bot",
        system_version="Windows 10",
        app_version="1.0",
        connection=ConnectionTcpAbridged,
        connection_retries=getattr(Config, "TELEGRAM_CONNECTION_RETRIES", 0),
        retry_delay=1,
        auto_reconnect=getattr(Config, "TELEGRAM_AUTO_RECONNECT", False),
        # Telethon 1.35.0's timeout parameter is the socket/connect timeout;
        # per-operation timeouts are applied explicitly with asyncio.wait_for().
        timeout=getattr(Config, "TELEGRAM_CONNECT_TIMEOUT", 15.0),
        use_ipv6=False,
        # PATCH_MARKER_2026-12-15-telegram-updates-p0: FloodWait phải nổi
        # lên cho receiver/watchdog pause đúng lane, không ngủ ngầm.
        flood_sleep_threshold=0,
        receive_updates=True,
        sequential_updates=False,
        catch_up=bool(getattr(Config, "TELEGRAM_CATCH_UP", True)),
    )


@contextmanager
def _telegram_session_lock(session_name):
    """Keep one bot process per on-disk session until cleanup finishes."""
    filename = session_name or "telegram_memory"
    if not filename.endswith(".session"):
        filename += ".session"
    path = Path(filename).resolve()
    with path.with_name(path.name + ".bot.lock").open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise
            yield False
        else:
            yield True


_submit_success_notify_lock = asyncio.Lock()
_submit_success_notify_keys: set[tuple[str, str, str]] = set()


async def send_submit_success_notification(
    *, domain: str, user: str, code: str, has_points: bool, result_message: str = ""
) -> bool:
    """Notify one Telegram chat after a successful HI88/QQ88 submit.

    This uses the independent Bot API alert channel and runs the HTTP request
    off the event loop. The in-memory key prevents duplicate notifications
    when a success result is observed again during recovery/retry. A failed
    delivery releases the key so a later successful retry can notify again.
    """
    allowed = {"hi88-freecode.pages.dev", "tangquaqq88.com"}
    if domain not in allowed or not getattr(Config, "SUBMIT_SUCCESS_NOTIFY", True):
        return False
    token = str(getattr(Config, "ALERT_BOT_TOKEN", "") or "").strip()
    chat_id = getattr(Config, "SUBMIT_SUCCESS_CHAT_ID", 0)
    if not token or not chat_id:
        logger.warning("⚠️ [SubmitNotify] Thiếu ALERT_BOT_TOKEN hoặc SUBMIT_SUCCESS_CHAT_ID")
        return False

    clean_code = str(code or "").strip().upper()
    key = (domain, str(user or "").strip(), clean_code)
    async with _submit_success_notify_lock:
        if key in _submit_success_notify_keys:
            return True
        if len(_submit_success_notify_keys) > 2000:
            _submit_success_notify_keys.clear()
        _submit_success_notify_keys.add(key)

    site_label = "HI88" if domain == "hi88-freecode.pages.dev" else "QQ88"
    detail = str(result_message or "").replace("\r", " ").replace("\n", " ").strip()
    if len(detail) > 180:
        detail = detail[:177] + "..."
    text = "\n".join(
        (
            f"✅ SUBMIT THÀNH CÔNG {site_label}",
            f"• Account: {user}",
            f"• Code: {clean_code}",
            f"• Điểm: {'Có' if has_points else 'Không/không xác định'}",
            f"• Domain: {domain}",
            *( [f"• Kết quả: {detail}"] if detail else [] ),
            f"• Thời gian: {datetime.now().astimezone().isoformat(timespec='seconds')}",
        )
    )
    endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
    body = urlencode({
        "chat_id": str(chat_id),
        "text": text,
        "disable_web_page_preview": "true",
    }).encode("utf-8")
    request = Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "giftcode-bot-submit-notify/1.0",
        },
        method="POST",
    )
    timeout = max(1.0, float(getattr(Config, "ALERT_HTTP_TIMEOUT", 10.0)))

    def _post() -> int:
        with urlopen(request, timeout=timeout) as response:
            response.read()
            return int(response.status)

    try:
        status = await asyncio.to_thread(_post)
        if 200 <= status < 300:
            logger.info("📣 [SubmitNotify] Đã gửi %s success tới chat_id=%s", site_label, chat_id)
            return True
    except Exception as exc:
        logger.warning("⚠️ [SubmitNotify] Gửi %s thất bại: %s", site_label, exc)
    async with _submit_success_notify_lock:
        _submit_success_notify_keys.discard(key)
    return False


async def send_auth_key_alert(exc: BaseException) -> bool:
    """Send a fatal Telegram-session alert through an independent Bot API bot.

    This deliberately does not use the Telethon ``client``: when
    AuthKeyDuplicatedError occurs, that client is the component that is no
    longer safe to reconnect.  The HTTP request runs in a worker thread so a
    slow/unreachable Telegram Bot API endpoint does not block the event loop.

    Returns:
        ``True`` when Telegram Bot API accepts the request (HTTP 2xx), else
        ``False``.  All failures are logged without exposing the bot token.
    """
    token = str(getattr(Config, "ALERT_BOT_TOKEN", "") or "").strip()
    chat_id = getattr(Config, "ALERT_CHAT_ID", 0)
    timeout = max(
        1.0,
        float(getattr(Config, "ALERT_HTTP_TIMEOUT", 10.0)),
    )

    if not token:
        logger.critical(
            "❌ [Alert] Thiếu ALERT_BOT_TOKEN — không thể gửi cảnh báo phiên Telegram (%s)",
            type(exc).__name__,
        )
        return False

    if not chat_id:
        logger.critical(
            "❌ [Alert] Thiếu ALERT_CHAT_ID — không thể gửi cảnh báo phiên Telegram (%s)",
            type(exc).__name__,
        )
        return False

    session_name = os.path.basename(str(getattr(Config, "SESSION_NAME", "")))
    error_text = str(exc).replace("\r", " ").replace("\n", " ").strip()
    if len(error_text) > 500:
        error_text = error_text[:497] + "..."

    text = "\n".join(
        (
            "🚨 BOT DỪNG KHẨN CẤP",
            f"Lỗi: Telegram {type(exc).__name__}",
            "",
            f"• Session: {session_name or '(unknown)' }",
            f"• Host: {socket.gethostname()}",
            f"• PID: {os.getpid()}",
            f"• Thời gian: {datetime.now().astimezone().isoformat()}",
            f"• Chi tiết: {error_text}",
            "",
            "Bot đã dừng retry tự động.",
            "Kiểm tra instance/IP đang dùng chung session, sau đó tạo "
            "session mới nếu cần.",
        )
    )

    endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
    body = urlencode(
        {
            "chat_id": str(chat_id),
            "text": text,
            "disable_web_page_preview": "true",
        }
    ).encode("utf-8")

    request = Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "giftcode-bot-alert/1.0",
        },
        method="POST",
    )

    def _post_alert() -> tuple[int, bytes]:
        with urlopen(request, timeout=timeout) as response:
            return int(response.status), response.read()

    try:
        status_code, response_body = await asyncio.to_thread(_post_alert)
        if 200 <= status_code < 300:
            logger.critical(
                "🚨 [Alert] Đã gửi cảnh báo AuthKeyDuplicated qua Bot API "
                "độc lập tới chat_id=%s",
                chat_id,
            )
            return True

        logger.critical(
            "❌ [Alert] Bot API trả HTTP %s: %s",
            status_code,
            response_body[:300].decode("utf-8", errors="replace"),
        )
        return False

    except Exception as alert_error:
        # Không log endpoint vì endpoint chứa bot token.
        logger.critical(
            "❌ [Alert] Gửi cảnh báo AuthKeyDuplicated thất bại: %s",
            alert_error,
        )
        return False


def backup_corrupt_telegram_session() -> dict[str, object]:
    """Backup the Telethon session and optionally remove the broken files.

    The session is never deleted before all existing session files have been
    copied successfully.  Besides the main SQLite file, SQLite sidecars are
    included when present (``-journal``, ``-wal`` and ``-shm``).

    Returns a small status dictionary for logging and alert text.  The
    operation is synchronous by design and should be called from the fatal
    error path before shutdown; it touches only local files.
    """
    enabled = bool(getattr(Config, "SESSION_AUTO_BACKUP", True))
    delete_after_backup = bool(
        getattr(Config, "SESSION_DELETE_AFTER_BACKUP", False)
    )
    session_value = str(getattr(Config, "SESSION_NAME", "") or "").strip()

    result: dict[str, object] = {
        "enabled": enabled,
        "deleted": False,
        "backup_dir": "",
        "files": [],
        "error": "",
    }

    if not enabled:
        logger.warning("⚠️ [Session] SESSION_AUTO_BACKUP=false — bỏ qua backup")
        return result

    if not session_value:
        result["error"] = "SESSION_NAME is empty"
        logger.error("❌ [Session] Không backup được: SESSION_NAME rỗng")
        return result

    session_path = Path(session_value)
    if session_path.suffix.lower() != ".session":
        session_path = session_path.with_name(session_path.name + ".session")

    source_files = [
        session_path,
        Path(str(session_path) + "-journal"),
        Path(str(session_path) + "-wal"),
        Path(str(session_path) + "-shm"),
    ]
    existing_files = [path for path in source_files if path.is_file()]

    if not existing_files:
        result["error"] = f"session files not found: {session_path}"
        logger.error(
            "❌ [Session] Không tìm thấy file session để backup: %s",
            session_path,
        )
        return result

    backup_root = Path(
        getattr(Config, "SESSION_BACKUP_DIR", "backups/sessions")
    )
    stamp = datetime.now().astimezone().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    backup_dir = backup_root / f"{session_path.stem}_{stamp}"
    result["backup_dir"] = str(backup_dir)

    copied_files: list[Path] = []
    try:
        backup_dir.mkdir(parents=True, exist_ok=False)

        for source in existing_files:
            destination = backup_dir / source.name
            shutil.copy2(source, destination)
            copied_files.append(source)

        result["files"] = [str(path) for path in copied_files]
        logger.warning(
            "📦 [Session] Đã backup %s file vào %s",
            len(copied_files),
            backup_dir,
        )

        # Xóa là opt-in. Chỉ xóa đúng các file đã copy thành công.
        if delete_after_backup:
            for source in copied_files:
                source.unlink()
            result["deleted"] = True
            logger.warning(
                "🗑️ [Session] Đã xóa %s file session sau khi backup thành công",
                len(copied_files),
            )
        else:
            logger.info(
                "ℹ️ [Session] Giữ nguyên session lỗi; bật "
                "SESSION_DELETE_AFTER_BACKUP=true nếu muốn xóa"
            )

        return result

    except Exception as backup_error:
        result["error"] = str(backup_error)
        logger.exception(
            "❌ [Session] Backup thất bại — không xóa session: %s",
            backup_error,
        )
        return result


_systems = None
message_queue: asyncio.Queue | None = None
message_workers: list = []
_history_queue: asyncio.Queue | None = None
_history_writer_task = None
_domain_semaphores: dict = {}
_submit_semaphore: asyncio.Semaphore | None = None
_active_submit_tasks: set = set()

_domain_queues: dict = {}
_domain_accounts: dict = {}
_domain_workers: dict = {}
_account_rotation_locks: dict[str, asyncio.Lock] = {}
_ocr_media_queues: dict[str, asyncio.Queue] = {}
_ocr_media_workers: list[asyncio.Task] = []
_streaming_ocr_service: MediaOCRService | None = None

_queue_full_counter: int = 0
_proc_semaphore: asyncio.Semaphore | None = None
_ocr_semaphore: asyncio.Semaphore | None = None
_domain_rate_limiters: dict = {}

# PATCH_MARKER_2026-12-15-xx8-account-cooldown
# Khoảng nghỉ tối thiểu giữa hai lượt của cùng một tài khoản (server XX8 chặn theo tài khoản).
_account_cooldown = AccountCooldown()


def _account_min_interval(domain: str) -> float:
    try:
        table = getattr(Config, "DOMAIN_ACCOUNT_MIN_INTERVAL_SECONDS", {}) or {}
        return max(0.0, float(table.get(domain, 0.0) or 0.0))
    except (TypeError, ValueError, AttributeError):
        return 0.0

# v4.7.7: mang thông tin "mã đã chờ bao lâu trước khi nộp" từ worker xuống dòng
# [METRIC] submit mà không phải đổi chữ ký hàm. Mỗi Task có context riêng nên các
# worker chạy song song không ghi đè nhau.
_submit_wait_ctx: contextvars.ContextVar = contextvars.ContextVar("submit_wait_ctx", default=None)


def _submit_wait_metrics() -> dict:
    """Các chỉ số chờ (ms) để ghép vào [METRIC] submit. Luôn an toàn: lỗi -> dict rỗng."""
    try:
        ctx = _submit_wait_ctx.get()
        if not ctx:
            return {}
        out = {}
        slot = float(ctx.get("slot_wait_ms", 0.0) or 0.0)
        rate = float(ctx.get("rate_wait_ms", 0.0) or 0.0)
        glob = float(ctx.get("global_slot_wait_ms", 0.0) or 0.0)
        acct = float(ctx.get("account_wait_ms", 0.0) or 0.0)  # chờ khoảng nghỉ theo tài khoản
        # Đây là tổng các khoảng chờ cổng trước khi gửi (domain slot + rate + global slot),
        # KHÔNG phải thời gian enqueue->dequeue. Tên đúng: submit_gate_wait_ms.
        # `queue_wait_ms` giữ lại như bí danh cùng giá trị để baseline_report/log cũ không gãy;
        # đừng cộng hai trường này với nhau hay với slot/rate/global (đã nằm trong tổng).
        out["submit_gate_wait_ms"] = round(slot + rate + glob + acct, 1)
        out["account_wait_ms"] = round(acct, 1)
        out["queue_wait_ms"] = out["submit_gate_wait_ms"]
        out["slot_wait_ms"] = round(slot, 1)
        out["rate_wait_ms"] = round(rate, 1)
        out["global_slot_wait_ms"] = round(glob, 1)
        pickup_mono = ctx.get("pickup_mono")
        if pickup_mono is not None:
            # Mốc kết thúc là lúc adapter trả kết quả (đã gồm submit + chờ result), không phải lúc
            # bắt đầu POST. Tên đúng: work_pickup_to_adapter_return_ms; tên cũ giữ làm bí danh.
            out["work_pickup_to_adapter_return_ms"] = round((time.monotonic() - float(pickup_mono)) * 1000.0, 1)
            out["pickup_to_submit_ms"] = out["work_pickup_to_adapter_return_ms"]
            enq_mono = ctx.get("enq_mono")
            if enq_mono is not None:
                # Chỉ có cho mã fast-lane LLWIN: tách "chờ worker rảnh" khỏi "độ trễ Telegram".
                out["enq_to_pickup_ms"] = round((float(pickup_mono) - float(enq_mono)) * 1000.0, 1)
            age = ctx.get("pickup_age_s")
            if age is not None:
                out["code_age_ms"] = round(float(age) * 1000.0 + out["pickup_to_submit_ms"], 1)
        return out
    except (TypeError, ValueError, AttributeError, OverflowError):
        return {}

def _log_submit_metric(domain: str, user: str, code: str, raw: dict, started: float, route: str) -> None:
    """PATCH_MARKER_2026-12-14-telethon-dc-diag-metric

    Luôn ghi một dòng [METRIC] submit cho mỗi lượt đã vào submit_code_safe
    hoặc fast lane, kể cả khi adapter không trả latency_ms. Trước đây điều
    kiện `if raw.get("latency_ms")` làm metric biến mất hoàn toàn ở các
    đường trả raw thiếu timings, nên log 13-14/12 không còn số gate.
    Chỉ ghi log; không đổi thứ tự, nhịp hay kết quả submit.
    """
    try:
        latency = raw.get("latency_ms") if isinstance(raw, dict) else None
        metric = dict(latency) if isinstance(latency, dict) else {}
        waits = _submit_wait_metrics()
        metric.update(waits)
        metric.setdefault("total_submit_ms", round((time.monotonic() - started) * 1000.0, 1))
        metric.setdefault("route", route)
        metric["gate_measured"] = "rate_wait_ms" in waits
        if isinstance(raw, dict):
            if raw.get("status") is not None:
                metric.setdefault("result_status", str(raw.get("status")))
            if raw.get("rate_limited"):
                metric.setdefault("api_status", 429)
        logger.info(
            "[METRIC] submit domain=%s account=%s code=%s latency=%s",
            domain,
            user,
            code,
            metric,
        )
    except Exception:
        try:
            logger.info(
                "[METRIC] submit domain=%s account=%s code=%s latency=%s",
                domain,
                user,
                code,
                {"total_submit_ms": round((time.monotonic() - started) * 1000.0, 1),
                 "route": route, "gate_measured": False},
            )
        except Exception:
            pass


# OCR can be requested more than once for the same Telegram media after a
# retry/re-delivery. Keep the cache small and bounded so it saves inference
# time without retaining media or growing for the lifetime of the process.
_ocr_result_cache: dict[str, tuple[float, dict]] = {}


def _ocr_file_cache_key(
    path: str,
    target_url: str,
    crop_config,
    is_video: bool,
    single_code: bool,
    telegram_media_id=None,
) -> str:
    # Telegram media IDs are stable across redelivery and avoid hashing the
    # entire file before OCR. Include the target/config so the same media can
    # still be interpreted independently by different site profiles.
    if telegram_media_id is not None:
        media_key = f"telegram-media:{telegram_media_id}"
    else:
        digest = hashlib.sha256()
        with open(path, "rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        media_key = digest.hexdigest()
    params = json.dumps(
        {
            "target_url": target_url,
            "crop": crop_config,
            "video": bool(is_video),
            "single": bool(single_code),
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    ).encode("utf-8")
    return f"{media_key}:{hashlib.sha256(params).hexdigest()}"


def _telegram_media_id(event):
    """Return the stable Telegram document/photo ID (standard media or RichMessage)."""
    try:
        doc, photo = extract_rich_message_media(getattr(event, "message", None))
        if doc is not None and getattr(doc, "id", None) is not None:
            return f"document:{doc.id}"
        if photo is not None and getattr(photo, "id", None) is not None:
            return f"photo:{photo.id}"
    except Exception:
        pass
    return None


def _ocr_cache_get(key: str):
    now = time.monotonic()
    item = _ocr_result_cache.get(key)
    if not item:
        return None
    created, result = item
    ttl = max(1.0, float(getattr(Config, "OCR_CACHE_TTL_SECONDS", 600.0)))
    if now - created > ttl:
        _ocr_result_cache.pop(key, None)
        return None
    return {
        **result,
        "codes": [dict(code) for code in result.get("codes", [])],
        "message": "ocr_cache_hit",
    }


def _ocr_cache_put(key: str, result: dict):
    max_entries = max(1, int(getattr(Config, "OCR_CACHE_MAX_ENTRIES", 128)))
    _ocr_result_cache[key] = (time.monotonic(), {
        **result,
        "codes": [dict(code) for code in result.get("codes", [])],
    })
    if len(_ocr_result_cache) > max_entries:
        oldest = sorted(_ocr_result_cache.items(), key=lambda item: item[1][0])
        for old_key, _ in oldest[: max(1, len(_ocr_result_cache) - max_entries)]:
            _ocr_result_cache.pop(old_key, None)

# ✅ FIX LỖI DELAY NHẬN TIN: dedup ingress


# ═══════════════════════════════════════════════════════════════
# KJC SPECIAL SPOILER MODE
# ═══════════════════════════════════════════════════════════════
# Nguồn cấu hình duy nhất: Config (config.py). Không hardcode lại ở đây.
_KJC_SPECIAL_CHANNEL_IDS = Config.KJC_SPECIAL_CHANNEL_IDS
_KJC_BROADCAST_DOMAINS = Config.KJC_BROADCAST_DOMAINS
_KJC_BROADCAST_URLS = Config.KJC_BROADCAST_URLS


def is_kjc_special_channel(chat_id) -> bool:
    try:
        return int(chat_id) in _KJC_SPECIAL_CHANNEL_IDS
    except Exception:
        return False


def _iter_spoiler_texts(text: str, entities):
    """Yield Telegram spoiler spans, encoding the UTF-16 text only once."""
    if not text or not entities:
        return
    try:
        raw = text.encode("utf-16-le")
    except Exception:
        return
    for entity in entities:
        if not isinstance(entity, MessageEntitySpoiler):
            continue
        try:
            start = max(0, int(entity.offset)) * 2
            end = start + max(0, int(entity.length)) * 2
            spoiler_text = raw[start:end].decode("utf-16-le", errors="ignore").strip()
        except (AttributeError, TypeError, ValueError):
            continue
        if spoiler_text:
            yield spoiler_text


def extract_kjc_spoiler_codes(event) -> list[str]:
    if not is_kjc_special_channel(getattr(event, "chat_id", None)):
        return []

    message = getattr(event, "message", None)
    if message is None:
        return []

    full_text = (
        getattr(message, "message", None)
        or getattr(message, "text", None)
        or ""
    )

    _, rich_spoilers = extract_rich_message_text_and_spoilers(message)
    if not full_text and not rich_spoilers:
        return []

    entities = getattr(message, "entities", None) or []
    codes = []
    seen_codes = set()
    seen_candidates = set()
    all_spoilers = list(_iter_spoiler_texts(full_text, entities)) + list(rich_spoilers)
    for spoiler_text in all_spoilers:
        for line in spoiler_text.splitlines():
            line = line.strip()
            if not line:
                continue

            candidates = extract_tokens_from_line(line)
            if not candidates:
                candidates = [line]

            for candidate in candidates:
                cleaned = CodeValidator.clean_code(candidate)
                normalized_candidate = cleaned.upper()
                if not cleaned or normalized_candidate in seen_candidates:
                    continue
                seen_candidates.add(normalized_candidate)

                try:
                    result = validate_candidate(
                        cleaned,
                        "https://xx88code.com",
                        source="kjc_spoiler",
                    )
                except Exception as exc:
                    logger.warning(
                        "⚠️ [KJC] Không validate được '%s': %s",
                        cleaned,
                        exc,
                    )
                    continue

                if not result.get("valid"):
                    logger.warning(
                        "🚫 [KJC] Bỏ code không hợp lệ: %r",
                        cleaned,
                    )
                    continue

                code = result.get("clean_code") or cleaned
                if code.upper() not in seen_codes:
                    seen_codes.add(code.upper())
                    codes.append(code)
                    logger.info("🎯 [KJC-SPOILER] phát hiện: %s", code)

    return codes


def detect_kjc_labeled_domains(event, raw_text: str = "") -> tuple[str, ...]:
    """Return a single site when KJC carries an unambiguous site label."""
    message = getattr(event, "message", None)
    text = " ".join(
        part for part in (
            raw_text,
            getattr(message, "message", None) if message else "",
            getattr(message, "text", None) if message else "",
        ) if part
    ).upper()

    aliases = {
        "MM88": "livemm88.net",
        "RR88": "rr88live02.com",
        "XX88": "xx88code.com",
        "GG88": "gg88live.tv",
    }
    # Ưu tiên mẫu nhãn ngay sau cụm nhận code; tránh nhầm hashtag/banner
    # liệt kê cả bốn thương hiệu ở cuối caption.
    label_match = _KJC_LABEL_RE.search(text)
    if label_match:
        return (aliases[label_match.group(1).upper()],)

    found = tuple(dict.fromkeys(aliases[k] for k in aliases if _KJC_SITE_RE[k].search(text)))
    return found if len(found) == 1 else ()


def _learn_auto_urls_from_message(event, raw_text: str = "", cfg: dict | None = None) -> list[str]:
    """Học candidate URL RR88/MM88 từ tin Telegram; không mở mạng ở bước này.

    PATCH_MARKER_2026-12-15-url-auto-learn: candidate chỉ được kích hoạt sau
    khi browser mở trang và fingerprint form/brand/API đạt.
    """
    try:
        chat_id = getattr(event, "chat_id", None)
        cfg = cfg or Config.CHANNEL_CONFIG.get(chat_id)
        if not cfg or not cfg.get("enabled", True):
            return []
        message = getattr(event, "message", None)
        text = raw_text or getattr(message, "message", "") or getattr(message, "text", "") or ""
        domains: set[str] = set()
        cfg_domain = normalize_domain(str(cfg.get("url") or ""))
        if _url_fb.auto_learn_enabled(cfg_domain):
            domains.add(cfg_domain)
        if chat_id is not None and is_kjc_special_channel(chat_id):
            domains.update(
                domain
                for domain in detect_kjc_labeled_domains(event, text)
                if _url_fb.auto_learn_enabled(domain)
            )
        if not domains:
            return []

        linked_values: list[tuple[str, str]] = []
        for entity in getattr(message, "entities", None) or ():
            value = str(getattr(entity, "url", "") or "").strip()
            if value:
                linked_values.append(("telegram-entity", value))
        for row in getattr(getattr(message, "reply_markup", None), "rows", None) or ():
            for button in getattr(row, "buttons", None) or ():
                value = str(getattr(button, "url", "") or "").strip()
                if value:
                    linked_values.append(("telegram-button", value))

        message_id = getattr(message, "id", None)
        learned: list[str] = []
        for domain in sorted(domains):
            domain_learned: list[tuple[str, str]] = []
            for source, value in linked_values:
                result = _url_fb.learn_candidate(
                    domain,
                    value,
                    source,
                    chat_id=int(chat_id) if chat_id is not None else None,
                    message_id=int(message_id) if message_id is not None else None,
                )
                if result:
                    domain_learned.append((source, result))
            for result in _url_fb.learn_from_text(
                domain,
                text,
                source="telegram-text",
                chat_id=int(chat_id) if chat_id is not None else None,
                message_id=int(message_id) if message_id is not None else None,
            ):
                domain_learned.append(("telegram-text", result))
            for source, result in domain_learned:
                logger.warning(
                    "🔗 [URL-AUTO|%s] candidate=%s source=%s chat=%s message=%s",
                    domain,
                    result,
                    source,
                    chat_id,
                    message_id,
                )
                learned.append(result)
        return learned
    except Exception as exc:
        logger.debug("⚠️ [URL-AUTO] học URL từ Telegram lỗi: %s", type(exc).__name__)
        return []


def build_kjc_broadcast_items(
    codes: list[str], channel_name: str, target_domains: tuple[str, ...] = ()
) -> list[dict]:
    items = []
    domains = target_domains or _KJC_BROADCAST_DOMAINS
    active_domains = set(getattr(Config, "ACTIVE_DOMAINS", ()) or ())
    if active_domains:
        domains = tuple(domain for domain in domains if domain in active_domains)
    domains = tuple(domain for domain in domains if is_domain_enabled(domain))
    for code in unique_keep_order(codes):
        for domain in domains:
            items.append(
                {
                    "code": code,
                    "channel_name": channel_name,
                    "target_url": _KJC_BROADCAST_URLS[domain],
                    "domain": domain,
                    "source": "kjc_spoiler",
                    "source_kind": "kjc_spoiler",
                }
            )
    return items


# ═══════════════════════════════════════════════════════════════
# HELPERS
# ═══════════════════════════════════════════════════════════════


@lru_cache(maxsize=128)
def normalize_domain(url: str) -> str:
    p = urlparse(url or "")
    return (p.netloc or p.path).lower().replace("www.", "").strip("/")


def _today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def get_site_log_tag(target_url: str) -> str:
    d = normalize_domain(target_url)
    return _SITE_LOG_LABELS.get(d, d or "SYSTEM")


def _refresh_daily_state():
    today = _today_str()
    if bot_state._daily_date != today:
        bot_state._daily_used.clear()
        bot_state._channel_account_index.clear()
        bot_state._domain_account_cursor.clear()
        bot_state._rotation_loaded_domains.clear()
        if browser_engine is not None:
            try:
                browser_engine.reset_exhausted_accounts()
            except Exception:
                pass
        bot_state._daily_date = today
        logger.info(f"🗓️ Ngày mới ({today})")


_SPLIT_QUOTA_DOMAINS = frozenset({"xx88code.com", "llwincode.com"})
# Các domain chỉ khóa hạn mức 1 lần/ngày cho mã OCR (khóa tới 00:00 khi xong hết tài khoản cấu hình),
# còn mã spoiler/giải đố KT vẫn tiếp tục nhập bình thường trong ngày.
_OCR_ONLY_DAILY_LOCK_DOMAINS = frozenset({"llwincode.com"})


def _quota_domain_key(channel_key: str, source_kind: str = "") -> str:
    dom = str(channel_key or "").strip().lower()
    if dom in _SPLIT_QUOTA_DOMAINS:
        src = str(source_kind or "").strip().lower()
        bucket = "ocr" if "ocr" in src else "spoiler"
        return f"{dom}:{bucket}"
    return dom


def _is_account_completely_done_today(channel_key: str, username: str) -> bool:
    """True chỉ khi account đã hết toàn bộ hạn mức trong ngày (cả OCR lẫn spoiler với site tách giỏ)."""
    dom = str(channel_key or "").strip().lower()
    if dom in _OCR_ONLY_DAILY_LOCK_DOMAINS:
        return False
    if dom in _SPLIT_QUOTA_DOMAINS:
        return (
            _is_account_done_today(dom, username, source_kind="ocr")
            and _is_account_done_today(dom, username, source_kind="spoiler")
        )
    return _is_account_done_today(dom, username, source_kind="")


async def _mark_account_done_today(channel_key: str, username: str, source_kind: str = ""):
    """Chỉ gọi sau SUCCESS thật sự; account sẽ nghỉ tới 00:00 ngày kế tiếp."""
    _refresh_daily_state()
    today = _today_str()
    dom = str(channel_key or "").strip().lower()
    src = str(source_kind or "").strip().lower()
    if dom in _OCR_ONLY_DAILY_LOCK_DOMAINS and "ocr" not in src:
        logger.info(
            "✅ [%s] %s SUCCESS (%s) — chỉ khóa theo ngày cho OCR, vẫn giữ nhận tiếp code spoiler/giải đố",
            dom, username, src or "spoiler",
        )
        return
    qkey = _quota_domain_key(channel_key, source_kind)
    bot_state._daily_used.add((today, qkey, username))
    if dom not in _SPLIT_QUOTA_DOMAINS or (
        dom not in _OCR_ONLY_DAILY_LOCK_DOMAINS
        and (today, f"{dom}:ocr", username) in bot_state._daily_used
        and (today, f"{dom}:spoiler", username) in bot_state._daily_used
    ):
        _notify_browser_exhausted(channel_key, username)
    db = _systems.get("db") if _systems else None
    if db is not None:
        marker = getattr(db, "mark_account_success_done", None)
        if marker is not None:
            try:
                asyncio.get_running_loop().run_in_executor(
                    _DB_EXECUTOR, marker, qkey, username, today
                )
            except Exception as exc:
                logger.debug("⚠️ mark_account_success_done bg lỗi: %s", exc)
    if dom in _OCR_ONLY_DAILY_LOCK_DOMAINS and "ocr" in src:
        cfg_accs = _domain_accounts.get(dom) or _configured_accounts_for_domain(dom)
        if cfg_accs and all(
            _is_account_done_today(dom, str(a.get("username") or ""), source_kind="ocr")
            for a in cfg_accs
            if a.get("username")
        ):
            logger.info(
                "🔒 [%s] Đã nhập xong mã OCR cho toàn bộ %s tài khoản cấu hình hôm nay → khóa OCR đến 00:00 (vẫn nhập spoiler & giải đố KT bình thường)",
                dom, len(cfg_accs),
            )


def _is_account_done_today(channel_key: str, username: str, source_kind: str = "") -> bool:
    _refresh_daily_state()
    today = _today_str()
    dom = str(channel_key or "").strip().lower()
    src = str(source_kind or "").strip().lower()
    if dom in _OCR_ONLY_DAILY_LOCK_DOMAINS and "ocr" not in src:
        return False
    qkey = _quota_domain_key(channel_key, source_kind)
    if dom in _OCR_ONLY_DAILY_LOCK_DOMAINS:
        return (today, qkey, username) in bot_state._daily_used
    return (today, qkey, username) in bot_state._daily_used or (
        today, channel_key, username
    ) in bot_state._daily_used


def _result_indicates_account_limit(message: str) -> bool:
    from submission_outcomes import is_account_limit_text
    return is_account_limit_text(message)


# Ước lượng thời gian Turnstile sinh lại token sau khi tiêu (log 5/12: p50 ~5.5s, p90 chạm trần 6.5s).
_TOKEN_REGEN_SECONDS = float(os.getenv("TURNSTILE_REGEN_ESTIMATE_SECONDS", "8.0"))


def _same_account_parallel_enabled() -> bool:
    return str(os.getenv("SAME_ACCOUNT_PARALLEL_TABS", "true")).strip().lower() not in {
        "0", "false", "no", "off",
    }


def _parallel_panel_domain(domain: str) -> bool:
    profile = get_site_profile(domain)
    return bool(_same_account_parallel_enabled() and profile is not None and int(profile.tab_slots) > 2)


def _configured_accounts_for_domain(domain: str) -> list[dict]:
    """Giữ đầy đủ danh sách tài khoản duy nhất theo priority để tự động xoay sang acc #3, #4 khi 1 acc SUCCESS."""
    rows = get_effective_domain_accounts(domain)
    selected = {}
    for row in sorted(rows, key=lambda a: a.get("priority", 999)):
        name = str(row.get("username") or "").strip().casefold()
        if name and name not in selected:
            selected[name] = row
    return list(selected.values())


def _account_panel_capacity(domain: str, username: str) -> int:
    if not _parallel_panel_domain(domain):
        return 1
    if browser_engine is not None:
        try:
            return max(1, min(2, browser_engine.get_account_panel_count(domain, username)))
        except Exception:
            pass
    return 1


def _is_hybrid_parallel_domain(domain: str) -> bool:
    fn = globals().get("is_hybrid_harvester_domain")
    return bool(callable(fn) and fn(domain))


def _message_wave_sync_expected(domain: str, total_codes_in_msg: int, index_in_msg: int) -> int:
    """Tính số mã cần đồng bộ trong CÙNG 1 tin nhắn (chia theo đợt tối đa = slot của site).

    Ví dụ site có 8 slot:
      - Tin có 1 mã  -> sync_expected = 1 (bắn ngay 0ms)
      - Tin có 5 mã  -> cả 5 mã đều có sync_expected = 5 (đồng bộ bắn 5 mã của tin đó cùng lúc)
      - Tin có 10 mã -> 8 mã đầu có sync_expected = 8 (đợt 1), 2 mã sau có sync_expected = 2 (đợt 2)
    Tin nhắn khác / kênh khác có batch_id khác nên KHÔNG bao giờ chờ nhau.
    """
    if not _is_hybrid_parallel_domain(domain) or total_codes_in_msg <= 1:
        return 1
    wave_cap = max(1, _domain_slot_limit(domain))
    wave_start = (index_in_msg // wave_cap) * wave_cap
    return max(1, min(wave_cap, total_codes_in_msg - wave_start))


def _is_token_pool_burst_domain(domain: str) -> bool:
    if _is_hybrid_parallel_domain(domain):
        return True
    raw = str(
        os.getenv(
            "TOKEN_POOL_DOMAINS",
            "rr88live02.com,xx88code.com,gg88live.tv,livemm88.net,b33code.net,e39code.com,v79code.com",
        ) or ""
    )
    domains = {d.strip().lower() for d in raw.split(",") if d.strip()}
    return str(domain or "").strip().lower() in domains


def _account_reservation_available(domain: str, username: str, allow_parallel: bool) -> bool:
    if domain == "llwincode.com":
        # LLwin chạy 2 tab độc lập song song (1 nick/tab) — cấm 2 worker cùng đè lên 1 nick gây đơ slider!
        key = (domain, username.casefold())
        return bot_state._parallel_account_reservations.get(key, 0) < 1
    if _is_hybrid_parallel_domain(domain):
        key = (domain, username.casefold())
        _hfn = globals().get("get_hybrid_harvester")
        _hinst = _hfn() if callable(_hfn) else None
        # CHỈ cho phép nhiều luồng/tài khoản khi kho HybridV5 thực sự còn token (hoặc site tokenless như XX8).
        # Khi kho token cạn (0/8) và phải rơi về Edge CDP -> tự siết về đúng số tab vật lý để KHÔNG bị bão 'No available non-blocked tab'!
        if _hinst is not None and _hinst.has_ready_token(domain):
            cap = max(1, int(getattr(Config, "HYBRID_MAX_CONCURRENT_PER_ACCOUNT", 2) or 2))
        else:
            cap = _account_panel_capacity(domain, username)
        return bot_state._parallel_account_reservations.get(key, 0) < cap
    if _parallel_panel_domain(domain):
        key = (domain, username.casefold())
        return bot_state._parallel_account_reservations.get(key, 0) < _account_panel_capacity(domain, username)
    return allow_parallel or (domain, username) not in bot_state._inflight_accounts


def _reserve_account(domain: str, username: str, allow_parallel: bool) -> None:
    if domain == "llwincode.com" or _is_hybrid_parallel_domain(domain) or _is_token_pool_burst_domain(domain) or _parallel_panel_domain(domain):
        key = (domain, username.casefold())
        reservations = bot_state._parallel_account_reservations
        reservations[key] = reservations.get(key, 0) + 1
    elif not allow_parallel:
        bot_state._inflight_accounts.add((domain, username))


async def _get_next_available_account(
    channel_key: str,
    accounts: list,
    preferred_username: str | None = None,
    source_kind: str = "",
):
    lock = _account_rotation_locks.setdefault(channel_key, asyncio.Lock())
    allow_parallel = _same_account_parallel_enabled()
    async with lock:
        _refresh_daily_state()
        ordered = sorted(accounts, key=lambda a: a.get("priority", 999))
        if not ordered:
            return None

        today = _today_str()
        qkey = _quota_domain_key(channel_key, source_kind)
        persisted_cursor = 0
        db = _systems.get("db") if _systems else None
        loop = asyncio.get_running_loop()
        if db is not None and hasattr(db, "get_account_rotation"):
            if channel_key not in bot_state._rotation_loaded_domains:
                persisted_cursor, persisted_exhausted = await loop.run_in_executor(
                    _DB_EXECUTOR, db.get_account_rotation, channel_key, today
                )
                bot_state._domain_account_cursor.setdefault(channel_key, persisted_cursor)
                bot_state._rotation_loaded_domains.add(channel_key)
                for username in persisted_exhausted:
                    bot_state._daily_used.add((today, channel_key, username))
            if qkey != channel_key and qkey not in bot_state._rotation_loaded_domains:
                _, bucket_exhausted = await loop.run_in_executor(
                    _DB_EXECUTOR, db.get_account_rotation, qkey, today
                )
                bot_state._rotation_loaded_domains.add(qkey)
                for username in bucket_exhausted:
                    bot_state._daily_used.add((today, qkey, username))

        if preferred_username:
            preferred = str(preferred_username).lower()
            for acc in ordered:
                username = str(acc.get("username") or "")
                if username.lower() != preferred:
                    continue
                if _is_account_done_today(channel_key, username, source_kind):
                    return None
                if not _account_reservation_available(channel_key, username, allow_parallel):
                    return None
                _reserve_account(channel_key, username, allow_parallel)
                return acc
            return None

        # Mỗi site chỉ chạy đúng 2 tài khoản chưa SUCCESS hôm nay (MAX_ACTIVE_ACCOUNTS_PER_DOMAIN=2).
        # Khi 1 tài khoản báo SUCCESS trong ngày, tài khoản kế tiếp (priority 3, 4...) tự động thế chỗ.
        _pair_limit = max(1, int(getattr(Config, "MAX_ACTIVE_ACCOUNTS_PER_DOMAIN", 2) or 2))
        active_pair = [
            acc for acc in ordered
            if not _is_account_done_today(channel_key, str(acc.get("username") or ""), source_kind)
        ][:_pair_limit]
        if active_pair:
            ordered = active_pair

        # Khi domain có kho token Hybrid v5.2 sẵn sàng: chia đều song song cho 2 tài khoản đang chạy
        # theo mức tải hiện tại + vòng xoay thời gian để xả đồng bộ các mã của tin nhắn.
        _hybrid_fn = globals().get("get_hybrid_harvester")
        _hybrid_inst = _hybrid_fn() if callable(_hybrid_fn) else None
        if _is_hybrid_parallel_domain(channel_key) and _hybrid_inst is not None and _hybrid_inst.has_ready_token(channel_key):
            eligible_hybrid = [
                acc for acc in ordered
                if not _is_account_done_today(channel_key, acc["username"], source_kind)
                and _account_reservation_available(channel_key, acc["username"], allow_parallel)
            ]
            if eligible_hybrid:
                eligible_hybrid.sort(
                    key=lambda a: (
                        bot_state._parallel_account_reservations.get((channel_key, a["username"].casefold()), 0),
                        bot_state._account_last_dispatch.get((channel_key, a["username"].casefold()), 0.0),
                    )
                )
                picked = eligible_hybrid[0]
                _reserve_account(channel_key, picked["username"], allow_parallel)
                bot_state._account_last_dispatch[(channel_key, picked["username"].casefold())] = time.monotonic()
                return picked

        # Trên fallback Edge CDP: tạm né tài khoản vừa báo thiếu tab đăng nhập để chuyển ngay cho acc còn lại trong cặp.
        _now_m = time.monotonic()
        _non_missing = [
            acc for acc in ordered
            if bot_state._account_no_tab_until.get((channel_key, str(acc.get("username") or "").casefold()), 0.0) <= _now_m
        ]
        if _non_missing:
            ordered = _non_missing

        prefilled = _prefilled_accounts_for(channel_key)
        if prefilled:
            def _prefilled_rank(pname: str):
                try:
                    busy, token_age = browser_engine.get_account_tab_load(channel_key, pname)
                except Exception:
                    busy, token_age = False, 1e9
                last = bot_state._account_last_dispatch.get((channel_key, pname), 0.0)
                return (1 if busy else 0, 1 if token_age < _TOKEN_REGEN_SECONDS else 0, last)

            prefilled = sorted(prefilled, key=_prefilled_rank)
            for pname in prefilled:
                for acc in ordered:
                    username = acc["username"]
                    if username.lower() != pname:
                        continue
                    if _is_account_done_today(channel_key, username, source_kind):
                        continue
                    if not _account_reservation_available(channel_key, username, allow_parallel):
                        continue
                    _reserve_account(channel_key, username, allow_parallel)
                    bot_state._account_last_dispatch[(channel_key, pname)] = time.monotonic()
                    return acc

        start = bot_state._domain_account_cursor.get(
            channel_key, persisted_cursor
        ) % len(ordered)
        for offset in range(len(ordered)):
            acc = ordered[(start + offset) % len(ordered)]
            username = acc["username"]
            if _is_account_done_today(channel_key, username, source_kind):
                continue
            if not _account_reservation_available(channel_key, username, allow_parallel):
                continue
            _reserve_account(channel_key, username, allow_parallel)
            cursor = (start + offset + 1) % len(ordered)
            bot_state._domain_account_cursor[channel_key] = cursor
            if db is not None and hasattr(db, "save_account_cursor"):
                try:
                    await loop.run_in_executor(
                        _DB_EXECUTOR, db.save_account_cursor, channel_key, cursor, today
                    )
                except BaseException:
                    _release_account_reservation(channel_key, username)
                    raise
            return acc
        return None

def _release_account_reservation(channel_key: str, username):
    if username:
        bot_state._inflight_accounts.discard((channel_key, username))
        key = (channel_key, str(username).casefold())
        reservations = bot_state._parallel_account_reservations
        if key in reservations:
            if reservations[key] > 1:
                reservations[key] -= 1
            else:
                reservations.pop(key, None)


def _domain_has_unused_account(
    domain: str, accounts: list | None = None, source_kind: str = ""
) -> bool:
    """Return whether at least one account can still be used today.

    An account may be temporarily unavailable because another worker is using
    it; that case should be retried briefly. If every account already succeeded today, completing the item is preferable to blocking newer codes.
    """
    db = _systems.get("db") if _systems else None
    today = _today_str()
    qkey = _quota_domain_key(domain, source_kind)
    if db is not None and hasattr(db, "get_account_rotation"):
        if domain not in bot_state._rotation_loaded_domains:
            _cursor, persisted_exhausted = db.get_account_rotation(domain, today)
            bot_state._domain_account_cursor.setdefault(domain, _cursor)
            bot_state._rotation_loaded_domains.add(domain)
            for username in persisted_exhausted:
                bot_state._daily_used.add((today, domain, username))
        if qkey != domain and qkey not in bot_state._rotation_loaded_domains:
            _, bucket_exhausted = db.get_account_rotation(qkey, today)
            bot_state._rotation_loaded_domains.add(qkey)
            for username in bucket_exhausted:
                bot_state._daily_used.add((today, qkey, username))
    return any(
        not _is_account_done_today(domain, str(account.get("username") or ""), source_kind)
        for account in (_domain_accounts.get(domain, []) if accounts is None else accounts)
        if account.get("username")
    )


def has_unused_account_for_domain(domain: str) -> bool:
    """Kiểm tra nhanh trên RAM xem domain còn tài khoản nào chưa SUCCESS hôm nay không.

    Dùng cho HybridTokenHarvester để dừng đào token khi tất cả tài khoản của site đã đủ suất.
    Với site tách quota (vd xx88code.com), chỉ trả False khi CẢ hai nhánh spoiler và ocr đều đã hết suất.
    """
    dom = normalize_domain(domain)
    if not dom:
        return True
    accounts = _domain_accounts.get(dom) or _configured_accounts_for_domain(dom)
    if not accounts:
        return True
    if dom in _SPLIT_QUOTA_DOMAINS:
        return (
            _domain_has_unused_account(dom, accounts, source_kind="spoiler")
            or _domain_has_unused_account(dom, accounts, source_kind="ocr")
        )
    return _domain_has_unused_account(dom, accounts, source_kind="")


def _spoiler_entity_signature(message) -> str:
    """Stable offsets/lengths for spoiler entities (including RichMessage TextSpoiler)."""
    signature = []
    for entity in getattr(message, "entities", None) or []:
        if not isinstance(entity, MessageEntitySpoiler):
            continue
        try:
            signature.append((int(entity.offset), int(entity.length)))
        except (AttributeError, TypeError, ValueError):
            continue
    _, rich_spoilers = extract_rich_message_text_and_spoilers(message)
    if rich_spoilers:
        signature.append(("rich_spoilers", len(rich_spoilers), hashlib.md5("|".join(rich_spoilers).encode("utf-8", "ignore")).hexdigest()[:12]))
    return json.dumps(signature, separators=(",", ":")) if signature else ""


def _message_content_hash(text: str, spoiler_signature: str = "") -> str:
    payload = text or ""
    if spoiler_signature:
        payload = f"{payload}\x1fspoiler:{spoiler_signature}"
    return hashlib.md5(payload.encode("utf-8", errors="ignore")).hexdigest()


def _on_message_queue_drop(item) -> None:
    """Allow a dropped queue item to be re-enqueued from durable inbox."""
    if isinstance(item, tuple) and len(item) == 2:
        try:
            row_id = int(item[1])
            bot_state._inbox_enqueued_ids.discard(row_id)
            _inbox_message_cache.pop(row_id, None)
        except (TypeError, ValueError):
            pass


async def _retry_dropped_domain_item(
    inbox_id: int, claim_token: str | None, work_item_id: int | None = None
) -> None:
    """Retry a dropped domain item without blocking QueueManager's event loop."""
    if _durable_inbox is None:
        return
    try:
        if work_item_id:
            # QueueManager chỉ drop item còn nằm trong RAM queue (thường chưa
            # claim). Không tiêu retry budget; chỉ bỏ dấu enqueued và đánh thức
            # drain loop để SQLite đưa item trở lại khi queue có chỗ.
            bot_state._work_item_enqueued_ids.discard(int(work_item_id))
            if _inbox_wakeup is not None:
                _inbox_wakeup.set()
        else:
            await asyncio.get_running_loop().run_in_executor(
                _INBOX_STATE_EXECUTOR, _durable_inbox.retry_or_fail,
                inbox_id, "domain queue overflow/drop", 5, claim_token,
            )
    except Exception as exc:
        logger.error("❌ Không thể retry inbox row=%s sau domain queue drop: %s", inbox_id, exc)


def _on_domain_queue_drop(item) -> None:
    """Schedule bounded inbox retry without blocking QueueManager's event loop."""
    inbox_id = item.get("inbox_id") if isinstance(item, dict) else None
    claim_token = item.get("claim_token") if isinstance(item, dict) else None
    work_item_id = item.get("work_item_id") if isinstance(item, dict) else None
    if inbox_id and _durable_inbox is not None:
        try:
            task = asyncio.create_task(
                _retry_dropped_domain_item(int(inbox_id), claim_token, work_item_id),
                name=f"retry-dropped-domain-{inbox_id}",
            )
            bot_state.bg_tasks.add(task)
            task.add_done_callback(bot_state.bg_tasks.discard)
        except (TypeError, ValueError, RuntimeError) as exc:
            logger.error("❌ Không thể schedule retry inbox row=%s sau domain queue drop: %s", inbox_id, exc)




def _is_ocr_allowed_channel(chat_id) -> bool:
    try:
        return int(chat_id) in set(getattr(Config, "OCR_ALLOWED_CHANNEL_IDS", ()))
    except (TypeError, ValueError):
        return False


def _has_hi88_code_link(event) -> bool:
    """HI88 chỉ OCR media khi bài có link nhập code, kể cả hidden URL."""
    message = getattr(event, "message", None)
    texts = [
        getattr(message, "text", "") or "",
        getattr(message, "message", "") or "",
    ]
    haystack = " ".join(texts).lower()
    if "hi88-freecode.pages.dev" in haystack:
        return True
    for entity in getattr(message, "entities", None) or []:
        url = getattr(entity, "url", "") or ""
        if "hi88-freecode.pages.dev" in url.lower():
            return True
    return False


def _prune_site_code_seen():
    ttl = float(getattr(Config, "SITE_CODE_DEDUP_TTL", 300.0))
    now = time.time()
    for k in [k for k, ts in bot_state._site_code_seen.items() if now - ts > ttl]:
        del bot_state._site_code_seen[k]
    for k in [k for k, ts in bot_state._recent_domain_codes.items() if now - ts > ttl]:
        del bot_state._recent_domain_codes[k]
    mono_now = time.monotonic()
    for k in [k for k, until in bot_state._account_no_tab_until.items() if until <= mono_now]:
        del bot_state._account_no_tab_until[k]
    busy_cache = getattr(bot_state, "_busy_log_at", None)
    if busy_cache:
        for k in [k for k, ts in busy_cache.items() if mono_now - ts > 60.0]:
            del busy_cache[k]


def _prune_processed_message_hashes():
    ttl, now = 300.0, time.time()
    for k in [k for k, (_, ts) in bot_state._processed_message_hashes.items() if now - ts > ttl]:
        del bot_state._processed_message_hashes[k]


def _filter_recent_domain_codes(domain: str, codes: list[str]) -> list[str]:
    """Chống trùng tức thời trên RAM theo (domain, code) trước khi ghi inbox/queue."""
    ttl = max(10.0, float(getattr(Config, "SITE_CODE_DEDUP_TTL", 300.0)))
    now = time.time()
    fresh: list[str] = []
    for raw_code in codes or []:
        c = str(raw_code or "").strip()
        if not c:
            continue
        k = (domain, c.upper())
        prev = bot_state._recent_domain_codes.get(k)
        if prev is not None and (now - prev) < ttl:
            continue
        bot_state._recent_domain_codes[k] = now
        fresh.append(c)
    return fresh


def is_site_code_duplicate(domain: str, user: str, code: str) -> bool:
    """Chống trùng theo (domain, code) — 1 mã không bao giờ bị 2 tài khoản bắn trùng nhau."""
    ttl = max(10.0, float(getattr(Config, "SITE_CODE_DEDUP_TTL", 300.0)))
    now = time.time()
    k = (domain, str(code or "").strip().upper())
    prev = bot_state._site_code_seen.get(k)
    if prev is not None and (now - prev) < ttl:
        return True
    bot_state._site_code_seen[k] = now
    return False


def _clear_site_code_duplicate(domain: str, user: str, code: str) -> None:
    cu = str(code or "").strip().upper()
    bot_state._site_code_seen.pop((domain, cu), None)
    bot_state._recent_domain_codes.pop((domain, cu), None)


def _get_proc_semaphore() -> asyncio.Semaphore:
    global _proc_semaphore
    if _proc_semaphore is None:
        _proc_semaphore = asyncio.Semaphore(int(getattr(Config, "MAX_CONCURRENT_PROCESSING", 24)))
    return _proc_semaphore


def _get_submit_semaphore() -> asyncio.Semaphore:
    global _submit_semaphore
    if _submit_semaphore is None:
        _submit_semaphore = asyncio.Semaphore(
            int(getattr(Config, "MAX_CONCURRENT_SUBMITS", 8))
        )
    return _submit_semaphore


def _get_ocr_semaphore() -> asyncio.Semaphore:
    global _ocr_semaphore
    if _ocr_semaphore is None:
        _ocr_semaphore = asyncio.Semaphore(max(1, int(getattr(Config, "MAX_CONCURRENT_OCR", 2))))
    return _ocr_semaphore


def _domain_slot_limit(domain: str) -> int:
    """Cap concurrent work, including pages the user opens after startup."""
    if domain == "llwincode.com":
        auto_bg = bool(getattr(Config, "LLWIN_AUTO_SLIDER", True)) and bool(
            getattr(Config, "LLWIN_DRAG_WITHOUT_FOREGROUND", True)
        )
        default_slots = 2 if auto_bg else 1
        try:
            raw_slots = int(os.getenv("LLWIN_PARALLEL_SLOTS", str(default_slots)) or str(default_slots))
        except (TypeError, ValueError):
            raw_slots = default_slots
        return max(1, min(2, raw_slots))
    if _is_hybrid_parallel_domain(domain):
        hybrid_cap = max(
            1,
            int(getattr(Config, "HYBRID_HARVESTER_MAX_CONCURRENT_PER_DOMAIN", 8) or 8),
        )
        return max(1, min(hybrid_cap, int(getattr(Config, "MAX_CONCURRENT_SUBMITS_PER_DOMAIN", 8))))
    ceiling = 2
    if _is_token_pool_burst_domain(domain) or _parallel_panel_domain(domain):
        profile = get_site_profile(domain)
        ceiling = min(4, int(profile.tab_slots), int(getattr(Config, "TAB_POOL_SIZE", 4)),
                      int(getattr(Config, "MAX_TAB_PER_DOMAIN_CAP", 5)))
    limit = max(1, min(ceiling, int(getattr(Config, "MAX_CONCURRENT_SUBMITS_PER_DOMAIN", 8))))
    if domain == "tangquaqq88.com":
        limit = min(limit, max(1, int(getattr(Config, "QQ88_PARALLEL_SLOTS", 2))))
    return limit


class _TokenBucket:
    def __init__(self, rpm: float, burst: float):
        self.rate_per_sec = max(float(rpm), 1.0) / 60.0
        self.capacity = max(float(burst), 1.0)
        self.tokens = self.capacity
        self.last_refill = time.monotonic()
        self.blocked_until = 0.0  # v4.7.7: mốc monotonic đến khi domain bị tạm dừng sau 429
        # PATCH 2026-12-15 (429-escalate): đếm số lần "thăm dò" liên tiếp vẫn bị 429.
        self._penalty_streak = 0
        self.lock = asyncio.Lock()

    def penalize(self, seconds: float) -> float:
        """Tạm dừng bộ giới hạn sau khi site trả 429.

        Các lượt đang xếp hàng sẽ chờ hết cửa sổ phạt thay vì bắn tiếp vào site
        (mỗi lượt như vậy chắc chắn bị 429 và rơi về REVIEW_REQUIRED). Không bao giờ
        rút ngắn một cửa sổ phạt đang chạy. Trả về số giây còn lại của cửa sổ phạt.
        """
        try:
            seconds = float(seconds)
        except (TypeError, ValueError):
            return 0.0
        if seconds <= 0:
            return max(0.0, self.blocked_until - time.monotonic())
        now = time.monotonic()
        # PATCH 2026-12-15 (429-escalate): log e39code.com 15/12 12:19 cho thấy cửa sổ phạt cố định
        # 6s hết hạn là lượt thăm dò kế tiếp lại 429 (12:19:28 -> :34 -> :37 -> :48). Chỉ leo thang khi
        # 429 đến SAU KHI cửa sổ phạt cũ đã hết (= thăm dò thất bại); các 429 đến muộn của những lượt
        # đã gửi từ trước trong lúc cửa sổ còn chạy KHÔNG bị tính (tránh nhảy thẳng lên mức tối đa).
        if now >= self.blocked_until:
            if self._penalty_streak > 0 and (now - self.blocked_until) <= 90.0:
                self._penalty_streak += 1
            else:
                self._penalty_streak = 1
            try:
                _cap = float(getattr(Config, "RATE_LIMIT_DOMAIN_PENALTY_MAX_SECONDS", 60.0))
            except (TypeError, ValueError):
                _cap = 60.0
            seconds = max(seconds, min(seconds * (2 ** (self._penalty_streak - 1)), _cap))
        until = now + seconds
        if until > self.blocked_until:
            self.blocked_until = until
            # Sau cửa sổ phạt chỉ cho 1 lượt "thăm dò", không xả lại cả burst.
            self.tokens = min(self.tokens, 1.0)
            self.last_refill = until
        return max(0.0, self.blocked_until - now)

    async def acquire(self):
        while True:
            async with self.lock:
                now = time.monotonic()
                if now < self.blocked_until:
                    wait = self.blocked_until - now
                else:
                    self.tokens = min(self.capacity, self.tokens + (now - self.last_refill) * self.rate_per_sec)
                    self.last_refill = now
                    if self.tokens >= 1.0:
                        self.tokens -= 1.0
                        return
                    wait = (1.0 - self.tokens) / self.rate_per_sec
            await asyncio.sleep(wait)


def get_domain_rate_limiter(domain: str) -> _TokenBucket:
    if domain not in _domain_rate_limiters:
        limits = getattr(Config, "DOMAIN_RATE_LIMITS", {}).get(domain)
        if limits is None:
            limits = (
                getattr(Config, "REQUESTS_PER_MINUTE", 30),
                getattr(Config, "MAX_BURST", 5),
            )
        rpm, burst = limits
        _domain_rate_limiters[domain] = _TokenBucket(float(rpm), float(burst))
    return _domain_rate_limiters[domain]


def _domain_penalty_remaining(domain: str) -> float:
    """Số giây còn lại của cửa sổ phạt 429 của domain (0.0 nếu không bị phạt hoặc lỗi)."""
    try:
        return max(0.0, float(get_domain_rate_limiter(domain).blocked_until) - time.monotonic())
    except Exception:
        return 0.0


def get_domain_semaphore(domain: str) -> asyncio.Semaphore:
    if domain not in _domain_semaphores:
        limit = _domain_slot_limit(domain)
        _domain_semaphores[domain] = asyncio.Semaphore(limit)
    return _domain_semaphores[domain]


# ═══════════════════════════════════════════════════════════════
# CODE HISTORY
# ═══════════════════════════════════════════════════════════════
CODE_HISTORY_DIR = Path("logs/code_history")
CODE_HISTORY_DIR.mkdir(parents=True, exist_ok=True)
_HISTORY_FIELDS = [
    "time", "event_type", "channel", "site", "account", "code", "source",
    "status", "telegram_delay", "submit_elapsed", "message", "screenshot",
]


_HISTORY_WRITE_LOCK = threading.Lock()

def _write_history_rows(rows: list[dict]):
    with _HISTORY_WRITE_LOCK:
        _write_history_rows_locked(rows)

def _write_history_rows_locked(rows: list[dict]):
    if not rows:
        return
    try:
        by_date = {}
        for row in rows:
            day = str(row.get("time") or "")[:10]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                day = _today_str()
            by_date.setdefault(day, []).append(row)
        for day, day_rows in by_date.items():
            csv_p = CODE_HISTORY_DIR / f"code_history_{day}.csv"
            jsonl_p = CODE_HISTORY_DIR / f"code_history_{day}.jsonl"
            header = not csv_p.exists() or csv_p.stat().st_size == 0
            with csv_p.open("a", newline="", encoding="utf-8-sig") as f:
                w = csv.DictWriter(f, fieldnames=_HISTORY_FIELDS)
                if header:
                    w.writeheader()
                w.writerows(day_rows)
            with jsonl_p.open("a", encoding="utf-8") as f:
                f.writelines(json.dumps(row, ensure_ascii=False) + "\n" for row in day_rows)
    except Exception as e:
        logger.error("[History] Không ghi được %s dòng: %s", len(rows), type(e).__name__)


def _write_history_row(row: dict):
    _write_history_rows([row])


async def _history_writer_loop():
    while True:
        rows = []
        try:
            row = await _history_queue.get()
            if row is None:
                _history_queue.task_done()
                break
            rows.append(row)
            # Drain the already queued burst without waiting. This preserves
            # low latency for the first row while reducing file-open overhead
            # when one Telegram message fans out to many accounts/codes.
            for _ in range(31):
                try:
                    extra = _history_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if extra is None:
                    _history_queue.put_nowait(None)
                    break
                rows.append(extra)
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(_DB_EXECUTOR, _write_history_rows, rows)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.debug(f"⚠️ history_writer: {e}")
        finally:
            for _ in rows:
                try:
                    _history_queue.task_done()
                except Exception:
                    break


def start_history_writer():
    global _history_queue, _history_writer_task
    _history_queue = asyncio.Queue(maxsize=2000)
    _history_writer_task = asyncio.create_task(_history_writer_loop())


def append_code_history(event_type, code="", target_url="", account="", channel="", source="", status="", telegram_delay=None, submit_elapsed=None, message="", screenshot=""):
    try:
        row = {
            "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "event_type": event_type,
            "channel": channel or "",
            "site": normalize_domain(target_url),
            "account": account or "",
            "code": str(code or ""),
            "source": source or "",
            "status": status or "",
            "telegram_delay": "" if telegram_delay is None else f"{float(telegram_delay):.2f}",
            "submit_elapsed": "" if submit_elapsed is None else f"{float(submit_elapsed):.2f}",
            "message": str(message or "").replace("\n", " ")[:300],
            "screenshot": str(screenshot or ""),
        }
        if _history_queue is not None:
            try:
                _history_queue.put_nowait(row)
            except asyncio.QueueFull:
                if event_type == "FINAL_RESULT":
                    # Rare overflow: preserve terminal audit even if this local write blocks briefly.
                    _write_history_row(row)
                else:
                    logger.warning("[History] queue đầy — bỏ 1 dòng lịch sử (%s)", event_type)
        else:
            _write_history_row(row)
        return row
    except Exception as e:
        logger.debug(f"⚠️ append_history: {e}")
        return None


def build_daily_summary():
    try:
        csv_p = CODE_HISTORY_DIR / f"code_history_{_today_str()}.csv"
        if not csv_p.exists():
            return None
        summary = {}
        with csv_p.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                if row.get("event_type") != "RESULT":
                    continue
                k = (row.get("site", ""), row.get("account", ""))
                summary.setdefault(k, {"SUCCESS": 0, "FAILED": 0, "UNKNOWN": 0})
                s = row.get("status") or "UNKNOWN"
                summary[k][s] = summary[k].get(s, 0) + 1
        out = CODE_HISTORY_DIR / f"daily_summary_{_today_str()}.csv"
        with out.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=["date", "site", "account", "success", "failed", "unknown", "total"])
            w.writeheader()
            for (site, acc), c in sorted(summary.items()):
                s, fa, u = c.get("SUCCESS", 0), c.get("FAILED", 0), c.get("UNKNOWN", 0)
                w.writerow({"date": _today_str(), "site": site, "account": acc, "success": s, "failed": fa, "unknown": u, "total": s + fa + u})
        return str(out)
    except Exception as e:
        logger.warning(f"⚠️ daily_summary: {e}")
        return None


def build_final_summary():
    try:
        csv_p = CODE_HISTORY_DIR / f"code_history_{_today_str()}.csv"
        if not csv_p.exists():
            return None
        summary = {}
        with csv_p.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                if row.get("event_type") != "FINAL_RESULT":
                    continue
                k = (row.get("site", ""), row.get("account", ""))
                summary.setdefault(k, {"SUCCESS": 0, "FAILED": 0, "UNKNOWN": 0})
                s = row.get("status") or "UNKNOWN"
                if s in {"SUCCESS", "SUCCESS_POINTS", "SUCCESS_NO_POINTS"}:
                    s = "SUCCESS"
                elif s != "FAILED":
                    s = "UNKNOWN"
                summary[k][s] += 1
        out = CODE_HISTORY_DIR / f"final_summary_{_today_str()}.csv"
        with out.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=["date", "site", "account", "success", "failed", "unknown", "total"])
            w.writeheader()
            for (site, acc), c in sorted(summary.items()):
                s, fa, u = c.get("SUCCESS", 0), c.get("FAILED", 0), c.get("UNKNOWN", 0)
                w.writerow({"date": _today_str(), "site": site, "account": acc, "success": s, "failed": fa, "unknown": u, "total": s + fa + u})
        return str(out)
    except Exception as e:
        logger.warning(f"⚠️ final_summary: {e}")
        return None


def measure_telegram_delay_fast(msg_ts):
    try:
        if msg_ts.tzinfo is None:
            msg_ts = msg_ts.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - msg_ts).total_seconds()
    except Exception:
        return None


# ═══════════════════════════════════════════════════════════════
# DOMAIN WORKER
# ═══════════════════════════════════════════════════════════════
def build_domain_accounts_map() -> dict:
    domains = {
        normalize_domain(cfg.get("url", ""))
        for cfg in Config.CHANNEL_CONFIG.values()
        if cfg.get("url")
    }
    domains.update(
        normalize_domain(domain)
        for domain in getattr(Config, "DOMAIN_ACCOUNT_OVERRIDES", {})
    )
    result = {}
    for domain in domains:
        if not domain or not is_domain_enabled(domain):
            continue
        accounts = _configured_accounts_for_domain(domain)
        if accounts:
            result[domain] = accounts
    return result


async def _accounts_for_open_pages(domain: str, target_url: str, source_kind: str = "") -> tuple[list[dict], int]:
    configured = _domain_accounts.get(domain, [])
    _hybrid_fn = globals().get("get_hybrid_harvester")
    if _is_hybrid_parallel_domain(domain) and callable(_hybrid_fn):
        harvester = _hybrid_fn()
        if harvester is not None and harvester.has_ready_token(domain):
            return configured, _domain_slot_limit(domain)
    if is_tampermonkey_bridge_domain(domain):
        bridge = get_tampermonkey_bridge()
        connected = bridge.connected_accounts(domain) if bridge is not None else []
        if is_chrome_bridge_domain(domain) and bool(getattr(Config, "CHROME_BRIDGE_AUTO_OPEN_ON_CODE", True)):
            # 78WIN / F168 / FLY88 / F8BET tự mở 2 cửa sổ Chrome profile riêng biệt sát nhau khi có mã
            return configured, max(len(configured), len(connected))
        if not connected:
            return configured, 0
        by_lower = {str(a["username"]).casefold(): a for a in configured}
        active_rows = []
        for idx, name in enumerate(connected, 1):
            row = by_lower.get(name.casefold())
            if row is not None:
                active_rows.append(row)
            else:
                active_rows.append({"username": name, "priority": 100 + idx})
        return active_rows, len(active_rows)
    if browser_engine is None:
        return configured, 0
    accounts = {str(account["username"]).casefold(): account for account in configured}
    # Fast-path 0ms trên RAM cho LLwin khi đã có đủ 2 tab sống với tên tài khoản sẵn sàng (tránh quét CDP mỗi 15s!)
    if domain == "llwincode.com":
        ram_prefilled = [
            name for name in browser_engine.get_prefilled_accounts(domain)
            if name and name.casefold() in accounts
        ]
        if len(ram_prefilled) >= min(2, len(configured)):
            selected_ram = {name.casefold(): accounts[name.casefold()] for name in ram_prefilled}
            return list(selected_ram.values()), len(selected_ram)
    try:
        prefilled = await browser_engine.refresh_open_account_pages(
            domain, target_url, [account["username"] for account in configured],
        )
    except Exception as exc:
        logger.debug("[TabPool] %s chờ đọc panel: %s", domain, exc)
        return configured, 0
    if not prefilled:
        return configured, 0
    unknown = [name for name in prefilled if name.casefold() not in accounts]
    if unknown:
        logger.warning("⚠️ [%s] Bỏ qua tài khoản trên tab không có trong cấu hình: %s", domain, ", ".join(unknown))
    prefilled = [name for name in prefilled if name.casefold() in accounts]
    if not prefilled:
        return configured, 0
    selected = {username.casefold(): accounts[username.casefold()] for username in prefilled}
    # Keep unique account rows, but count each registered physical panel for workers.
    open_count = min(_domain_slot_limit(domain), len(prefilled)) if _parallel_panel_domain(domain) else len(selected)
    # Khi chạy Edge CDP (chưa có token HybridV5):
    # Chỉ giữ đúng cặp 2 tài khoản đang hoạt động; nếu site dùng panel có tên (như xx88code.com)
    # thì không nhét tài khoản chưa mở tab vào danh sách để tránh lặp lỗi 'Chưa có tab đăng nhập'.
    _pair_limit = max(1, int(getattr(Config, "MAX_ACTIVE_ACCOUNTS_PER_DOMAIN", 2) or 2))
    _active_configured = [
        acc for acc in configured
        if not (
            _is_account_done_today(domain, str(acc.get("username") or ""), source_kind)
            if source_kind
            else _is_account_completely_done_today(domain, str(acc.get("username") or ""))
        )
    ][:_pair_limit] or configured[:_pair_limit]
    _uses_named = False
    _pool_obj = getattr(browser_engine, "_tab_pool", None) if browser_engine is not None else None
    if _pool_obj is not None and hasattr(_pool_obj, "_uses_named_panels"):
        try:
            _uses_named = bool(_pool_obj._uses_named_panels(domain))
        except Exception:
            _uses_named = False
    if bool(getattr(Config, "AUTO_OPEN_MISSING_TABS", True)) and not _uses_named:
        _now_m = time.monotonic()
        for acc in _active_configured:
            k = str(acc.get("username") or "").casefold()
            if k and k not in selected and bot_state._account_no_tab_until.get((domain, k), 0.0) <= _now_m:
                selected[k] = acc
    return list(selected.values()), open_count


def get_domain_queue(domain: str) -> asyncio.Queue:
    if domain not in _domain_queues:
        q = asyncio.Queue(maxsize=int(getattr(Config, "DOMAIN_QUEUE_MAXSIZE", 500)))
        _domain_queues[domain] = q
        qm = get_queue_manager()
        if qm is not None:
            qm.register(f"domain:{domain}", q, on_drop=_on_domain_queue_drop)
    return _domain_queues[domain]


async def _enqueue_domain_item(item: dict) -> bool:
    """Route one item without letting a slow domain block message ingestion.

    Durable work-items are already persisted before this function runs. If the
    in-memory domain queue is full, leave the item pending in SQLite and let the
    inbox drain loop retry it when capacity returns. Volatile items (no durable
    id) keep the old blocking behavior so they are not silently lost.
    """
    domain = str(item.get("domain") or normalize_domain(item.get("target_url", "")))
    if not domain:
        return False
    q = get_domain_queue(domain)
    work_item_id = item.get("work_item_id")
    if work_item_id:
        try:
            q.put_nowait(item)
        except asyncio.QueueFull:
            bot_state._work_item_enqueued_ids.discard(int(work_item_id))
            if _inbox_wakeup is not None:
                _inbox_wakeup.set()
            logger.warning(
                "⚠️ [%s] domain queue đầy (%s/%s) — giữ work_item=%s trong DurableInbox",
                domain, q.qsize(), q.maxsize, work_item_id,
            )
            return False
        bot_state._work_item_enqueued_ids.add(int(work_item_id))
        return True

    await q.put(item)
    return True


# Domain có bước chờ người xác minh (Turnstile/captcha thủ công) trong worker.
# Domain ngoài danh sách này KHÔNG được complete_work_item khi PENDING_VERIFICATION
# (trước đây làm MẤT mã). Xem bản FIX4.
_VERIFY_WAIT_DOMAINS = frozenset({"tangquaqq88.com", "hi88-freecode.pages.dev", "llwincode.com"})


async def _submit_code_with_account_retries(
    account,
    code,
    target_url,
    domain,
    sync_expected: int = 1,
    source_kind: str = "",
    batch_id: str = "",
) -> str:
    user = account["username"]

    max_r = max(
        1,
        int(
            getattr(
                Config,
                "MAX_RETRIES_PER_ACCOUNT",
                1,
            )
        ),
    )

    retry = bool(
        getattr(
            Config,
            "RETRY_ON_TIMEOUT",
            True,
        )
    )

    captcha_retries_left = (
        max(0, int(getattr(Config, "XX88_CAPTCHA_RETRIES", 1)))
        if domain == "xx88code.com"
        else 0
    )
    normal_attempts = 0
    attempt = 0
    while True:
        attempt += 1
        result = (
            await submit_code_with_delay(
                user,
                code,
                target_url,
                _systems,
                sync_expected=sync_expected if attempt == 1 else 1,
                batch_id=batch_id if attempt == 1 else "",
            )
            or {}
        )

        success = bool(result.get("success", False))
        infra_failure = bool(result.get("_infra_failure", False))
        has_pts = bool(result.get("has_points", False))
        wrong = bool(result.get("is_wrong_code", False))
        blocked = bool(result.get("is_account_blocked", False))
        rate_limited = bool(result.get("rate_limited", False))
        retry_after = max(0.1, float(result.get("retry_after_seconds", getattr(Config, "RATE_LIMIT_BACKOFF_SECONDS", 5.0)) or 5.0))

        msg = str(
            result.get("message", "")
            or ""
        )[:120]

        result_code = str(
            result.get("code", "")
            or ""
        ).upper().strip()

        msg_upper = msg.upper()
        failure_kind = str(result.get("failure_kind", "") or "").upper()

        if failure_kind == "SYNC_ABORTED" or result.get("status") == "SYNC_ABORTED":
            # v4.4: cặp QQ88 bị hủy TRƯỚC submit (chưa gửi request nào) -> defer/retry
            # có giới hạn qua nhánh TOKEN_NOT_READY, không coi là lỗi hạ tầng.
            append_code_history(
                event_type="SUBMIT_ATTEMPT", code=code, target_url=target_url,
                account=user, status="SYNC_ABORTED", message=msg,
            )
            return "TOKEN_NOT_READY"

        if failure_kind == "TOKEN_NOT_READY" or result.get("status") == "TOKEN_NOT_READY":
            append_code_history(
                event_type="SUBMIT_ATTEMPT", code=code, target_url=target_url,
                account=user, status="TOKEN_NOT_READY", message=msg,
            )
            return "TOKEN_NOT_READY"

        if failure_kind == "PENDING_VERIFICATION" or result.get("status") == "PENDING_VERIFICATION":
            logger.warning(
                "⏸️ [%s] %s — PENDING_VERIFICATION, giữ nguyên page và kết thúc item để nhả worker",
                domain, msg or "Turnstile verification pending",
            )
            append_code_history(
                event_type="SUBMIT_ATTEMPT", code=code, target_url=target_url,
                account=user, status="PENDING_VERIFICATION", message=msg,
            )
            return "PENDING_VERIFICATION"

        if failure_kind == "CAPTCHA_EXPIRED" or result_code == "CAPTCHA_EXPIRED":
            # Token captcha quá hạn: mã CHƯA bị site từ chối → không đánh dấu
            # used. Thử lại một lần trên trang đã được làm mới; nếu vẫn hết
            # hạn thì coi như chờ xác minh lại (không mất mã).
            append_code_history(
                event_type="SUBMIT_ATTEMPT", code=code, target_url=target_url,
                account=user, status="CAPTCHA_EXPIRED", message=msg,
            )
            if retry and captcha_retries_left > 0:
                captcha_retries_left -= 1
                logger.warning(
                    "⌛ [%s] %s — captcha/token không hợp lệ, reload đã xong; retry xác minh còn=%s",
                    domain, code, captcha_retries_left,
                )
                await asyncio.sleep(0.25)
                continue
            if domain in _VERIFY_WAIT_DOMAINS:
                logger.warning("⌛ [%s] %s — captcha vẫn lỗi sau retry riêng → chờ xác minh lại", domain, code)
                return "PENDING_VERIFICATION"
            # FIX4: domain không có bước xác minh tay. Mã chưa được site nhận
            # (CAPTCHA_EXPIRED = "KHÔNG huỷ code") nên defer + retry có giới hạn
            # thay vì để worker complete_work_item làm mất mã.
            logger.warning("⌛ [%s] %s — captcha lỗi, không có bước xác minh tay → defer & retry có giới hạn", domain, code)
            return "TOKEN_NOT_READY"

        if failure_kind == "SITE_UI_CHANGED":
            logger.error("🧩 [%s] %s — SITE_UI_CHANGED, không retry mù", domain, msg)
            append_code_history(
                event_type="SUBMIT_ATTEMPT", code=code, target_url=target_url,
                account=user, status="SITE_UI_CHANGED", message=msg,
            )
            return "SITE_UI_CHANGED"

        # Remote rate limiting is a scheduler condition, not a failed code.
        # Return immediately so browser/tab locks are released; the domain
        # worker defers the durable item outside the hot submit path.
        if rate_limited:
            # v4.7.7: dừng cả domain trong cửa sổ phạt để các lượt đang xếp hàng không
            # bắn tiếp vào site đang trả 429.
            _penalty = min(
                max(float(retry_after), float(getattr(Config, "RATE_LIMIT_DOMAIN_PENALTY_SECONDS", 8.0))),
                float(getattr(Config, "RATE_LIMIT_DOMAIN_PENALTY_MAX_SECONDS", 60.0)),
            )
            get_domain_rate_limiter(domain).penalize(_penalty)
            _account_cooldown.penalize(domain, user, _account_min_interval(domain))
            logger.warning("[RateLimit] %s: tạm dừng bộ giới hạn domain %.1fs sau 429", domain, _penalty)
            append_code_history(
                event_type="SUBMIT_ATTEMPT", code=code, target_url=target_url,
                account=user, status="RATE_LIMITED",
                message=f"retry_after={retry_after:.1f}s {msg}".strip(),
            )
            append_code_history(
                event_type="FINAL_RESULT", code=code, target_url=target_url,
                account=user, status="REVIEW_REQUIRED",
                message="Remote rate limit: do not automatically replay this item; manual review required.",
            )
            logger.warning("[RateLimit] %s: dừng retry tự động của item; người vận hành cần dừng bot và kiểm tra giới hạn máy chủ.", domain)
            return "REVIEW_REQUIRED"

        # A busy/unavailable browser tab is not a site result. Keep it
        # retryable and never classify it as a false NO_RESULT.
        if infra_failure and result.get("dispatched") is not False:
            append_code_history(
                event_type="FINAL_RESULT", code=code, target_url=target_url, account=user,
                status="REVIEW_REQUIRED", message=msg or "Browser dispatch could not be confirmed",
            )
            return "REVIEW_REQUIRED"
        if (
            infra_failure
            and result.get("dispatched") is False
            and (
                "CHƯA CÓ TAB ĐĂNG NHẬP" in msg_upper
                or "CHUA CO TAB DANG NHAP" in msg_upper
                # PATCH 2026-12-13: cùng một tình huống "account không có tab dùng được" nhưng bị
                # báo bằng câu khác nên code cứ bị ghim vào account đó tới khi quá tuổi:
                #  - TM-Bridge: "Tampermonkey chưa kết nối cho <acc>" (QQ88 kuuteo012, 78win okletgo12)
                #  - Browser : "No selected panel for account ..." (v79/gg88 conve99sau sau khi Edge mở lại)
                or "TAMPERMONKEY CHƯA KẾT NỐI" in msg_upper
                or "NO SELECTED PANEL FOR ACCOUNT" in msg_upper
            )
        ):
            cooldown = max(5.0, float(getattr(Config, "MISSING_TAB_ACCOUNT_COOLDOWN_SECONDS", 60.0)))
            bot_state._account_no_tab_until[(domain, user.casefold())] = time.monotonic() + cooldown
            logger.warning(
                "🔀 [%s] %s chưa có tab đăng nhập — tạm né %.0fs và chuyển mã %s sang tài khoản còn lại",
                domain, user, cooldown, code,
            )
            append_code_history(
                event_type="SUBMIT_ATTEMPT",
                code=code,
                target_url=target_url,
                account=user,
                status="ACCOUNT_NO_TAB",
                message=msg,
            )
            return "ACCOUNT_NO_TAB"
        if infra_failure and not result.get("keep_page") and "CLOUDFLARE" not in msg_upper and "TURNSTILE" not in msg_upper:
            normal_attempts += 1
            if retry and normal_attempts < max_r:
                logger.warning(
                    "🔁 [%s] %s — browser infrastructure retry %s/%s — %s",
                    domain, code, normal_attempts, max_r, msg or "tab unavailable",
                )
                await asyncio.sleep(min(0.25 * normal_attempts, 1.0))
                continue
            append_code_history(
                event_type="SUBMIT_ATTEMPT",
                code=code,
                target_url=target_url,
                account=user,
                status="INFRA_FAILURE",
                message=msg or "browser infrastructure unavailable",
            )
            return "INFRA_FAILURE"

        # Không retry/reload cùng widget khi Cloudflare/Turnstile đang chờ
        # người dùng. Retry ở đây sẽ mở lại form và làm mới captcha hiện tại.
        if result.get("keep_page") or "CLOUDFLARE" in msg_upper or "TURNSTILE" in msg_upper:
            logger.warning(
                "⏸️ [%s] %s — giữ nguyên page, không retry captcha",
                domain,
                msg or "Cloudflare verification pending",
            )
            append_code_history(event_type="FINAL_RESULT", code=code, target_url=target_url,
                                account=user, status="REVIEW_REQUIRED", message=msg or "Verification pending")
            return "FAILED"

        # User rule v3.5: "đạt giới hạn" KHÔNG loại account khỏi vòng xoay.
        # Chỉ SUCCESS thật sự mới làm account nghỉ trong ngày. Outcome giới hạn
        # kết thúc lượt hiện tại nhưng các code sau vẫn được phép dùng account này.
        if (not success) and (
            blocked or bool(result.get("account_limit")) or _result_indicates_account_limit(msg_upper)
        ):
            append_code_history(
                event_type="SUBMIT_ATTEMPT",
                code=code,
                target_url=target_url,
                account=user,
                status="ACCOUNT_LIMIT",
                message=msg or result_code or "Account limit reached",
            )
            logger.warning(
                "↩️ [%s] %s báo đạt giới hạn — KHÔNG khóa account; code sau vẫn dùng bình thường",
                domain, user,
            )
            return "ACCOUNT_LIMIT"

        terminal_failure = (
            result_code in {
                "CODE_NOT_USED",
                "CODE_USED",
                "INVALID_CODE",
            }
            or "CODE ĐÃ ĐƯỢC SỬ DỤNG" in msg_upper
            or "MÃ ĐÃ ĐƯỢC SỬ DỤNG" in msg_upper
            or "CODE NOT USED" in msg_upper
        )

        # Chỉ lỗi code/business mới terminal. CAPTCHA/Turnstile được classifier
        # chuyển thành CAPTCHA_EXPIRED ở trên để reload + retry một lần.
        if terminal_failure:
            await _mark_code_used_if_final(domain, code, "FAILED")
            logger.warning(
                "⏭️ [%s] %s — %s — không retry",
                domain,
                code,
                msg or result_code or "terminal failure",
            )

            append_code_history(event_type="FINAL_RESULT", code=code, target_url=target_url,
                                account=user, status="FAILED", message=msg or result_code or "terminal failure")
            return "FAILED"

        if success and has_pts:
            await _mark_account_done_today(domain, user, source_kind=source_kind)
            logger.info("🔄 [%s] %s SUCCESS → ngừng account này hôm nay, xoay account kế tiếp", domain, user)
            await _mark_code_used_if_final(
                domain,
                code,
                "SUCCESS_POINTS",
            )

            append_code_history(
                event_type="FINAL_RESULT",
                code=code,
                target_url=target_url,
                account=user,
                status="SUCCESS_POINTS",
                message="OK có điểm",
            )

            return "SUCCESS_POINTS"

        if success and not has_pts:
            await _mark_account_done_today(domain, user, source_kind=source_kind)
            logger.info("🔄 [%s] %s SUCCESS → ngừng account này hôm nay, xoay account kế tiếp", domain, user)
            await _mark_code_used_if_final(
                domain,
                code,
                "SUCCESS_NO_POINTS",
            )

            append_code_history(
                event_type="FINAL_RESULT",
                code=code,
                target_url=target_url,
                account=user,
                status="SUCCESS_NO_POINTS",
                message="OK không điểm",
            )

            return "SUCCESS_NO_POINTS"

        if wrong:
            await _mark_code_used_if_final(
                domain,
                code,
                "FAILED",
            )

            append_code_history(
                event_type="SUBMIT_ATTEMPT",
                code=code,
                target_url=target_url,
                account=user,
                status="FAILED",
                message=msg,
            )

            append_code_history(event_type="FINAL_RESULT", code=code, target_url=target_url,
                                account=user, status="FAILED", message=msg or "Rejected code")
            return "FAILED"

        # Without a confirmed outcome, a further click may replay a request.
        append_code_history(
            event_type="FINAL_RESULT",
            code=code,
            target_url=target_url,
            account=user,
            status="NO_RESULT",
            message=(
                f"NO_RESULT sau {attempt} lần"
                f"{': ' + msg if msg else ''}"
            ),
        )

        return "NO_RESULT"


async def _complete_domain_item(work_item_id, inbox_id, claim_token):
    inbox = _durable_inbox
    if inbox is None:
        return
    loop = asyncio.get_running_loop()
    if work_item_id:
        await loop.run_in_executor(_INBOX_STATE_EXECUTOR, inbox.complete_work_item, int(work_item_id))
    elif inbox_id:
        await loop.run_in_executor(_INBOX_EXECUTOR, inbox.complete_item, int(inbox_id), claim_token)


async def domain_code_worker(domain: str, target_url: str, worker_id: int = 1):
    queue = get_domain_queue(domain)
    accounts = _domain_accounts.get(domain, [])
    site_tag = get_site_log_tag(target_url)
    log_tok = set_log_context(site_tag)
    try:
        logger.debug(f"👷 [Domain-Worker#{worker_id}] '{domain}' ready — {len(accounts)} accounts")
        while bot_state.is_running:
            try:
                item = await queue.get()  # Shutdown cancels idle workers explicitly.
            except asyncio.CancelledError:
                break

            code = item["code"]
            inbox_id = item.get("inbox_id")
            claim_token = item.get("claim_token")
            work_item_id = item.get("work_item_id")
            durable_item = None
            item_target_url = item.get("target_url") or target_url
            item_domain = str(item.get("domain") or normalize_domain(item_target_url))


            item_tok = set_log_context(site_tag)
            account = None
            dispatch_reserved = False
            current_task = asyncio.current_task()
            try:
                if current_task is not None:
                    _active_submit_tasks.add(current_task)
                # Mã quá cũ không được chiếm tab xác minh (HI88 1 tab, QQ88 tối đa 2 tab):
                # bỏ qua để mã mới phía sau được xử lý ngay.
                if work_item_id:
                    bot_state._work_item_enqueued_ids.discard(int(work_item_id))
                if not is_domain_enabled(item_domain):
                    logger.info("⏸️ [%s] Site đã tắt — bỏ item RAM, giữ dữ liệu bền", item_domain)
                    continue
                if work_item_id and _durable_inbox is not None:
                    durable_item = await asyncio.get_running_loop().run_in_executor(
                        _INBOX_STATE_EXECUTOR,
                        _durable_inbox.claim_work_item,
                        int(work_item_id),
                    )
                    if not durable_item:
                        continue
                    code = durable_item["code"]
                    item["code"] = code
                    item["target_url"] = durable_item["target_url"]
                    item["domain"] = durable_item["domain"]
                    for field in ("source_kind", "spoiler_count", "fanout", "fanout_index", "sync_expected"):
                        item[field] = durable_item[field]
                    item_target_url = item["target_url"] or target_url
                    item_domain = str(durable_item.get("domain") or item.get("domain") or normalize_domain(item_target_url))

                _max_age = float(getattr(Config, "CODE_MAX_AGE_SECONDS", 120.0))
                _stale, _age = first_known_age(
                    (item.get("msg_ts"), (durable_item or {}).get("created_at")),
                    _max_age,
                )
                _pickup_mono = time.monotonic()  # v4.7.7: mốc worker lấy item (đo độ trễ)
                _pickup_age_s = _age
                if _stale:
                    if work_item_id and _durable_inbox is not None:
                        await asyncio.get_running_loop().run_in_executor(
                            _INBOX_STATE_EXECUTOR,
                            _durable_inbox.complete_work_item,
                            int(work_item_id),
                        )
                    elif inbox_id and _durable_inbox is not None:
                        await asyncio.get_running_loop().run_in_executor(
                            _INBOX_STATE_EXECUTOR,
                            _durable_inbox.complete_item,
                            int(inbox_id),
                            claim_token,
                        )
                    logger.warning(
                        "⏭️ [%s#%s] bỏ mã cũ %.0fs (> %.0fs): %s",
                        item_domain, worker_id, _age, _max_age, code,
                    )
                    continue

                # Older durable items retain their key for a confirmed safe retry.
                lane = int(item.get("fanout_index") or 0)
                if inbox_id:
                    batch = f"inbox:{inbox_id}"
                else:
                    if not item.get("dispatch_batch"):
                        item["dispatch_batch"] = uuid4().hex
                    batch = item["dispatch_batch"]
                db = _systems["db"]
                loop = asyncio.get_running_loop()
                _fast_fn = getattr(db, "dispatch_target_fast", None)
                _fast_res = _fast_fn(item_domain, code, batch, lane) if callable(_fast_fn) else None
                if _fast_res is not None:
                    allowed, pinned_account = _fast_res
                else:
                    allowed, pinned_account = await loop.run_in_executor(
                        _DB_EXECUTOR, db.dispatch_target, item_domain, code, batch, lane,
                    )
                if not allowed:
                    if _is_hybrid_parallel_domain(item_domain) and int(item.get("sync_expected") or 1) > 1:
                        notify_hybrid_batch_left(item_domain, batch)
                    logger.info("⏭️ [%s] %s đã có làn xử lý từ trước (đã nộp hoặc đang chờ) — bỏ qua để không nộp trùng", item_domain, code)
                    await _complete_domain_item(work_item_id, inbox_id, claim_token)
                    continue

                item_source_kind = str(item.get("source_kind") or item.get("source") or "")
                preferred_username = pinned_account
                accounts_for_item, open_accounts = await _accounts_for_open_pages(
                    item_domain, item_target_url, source_kind=item_source_kind
                )
                if item_domain in _domain_workers and open_accounts:
                    _ensure_domain_workers(item_domain, item_target_url, open_accounts)
                account = await _get_next_available_account(
                    item_domain,
                    accounts_for_item,
                    preferred_username=preferred_username,
                    source_kind=item_source_kind,
                )
                if account is None:
                    if _is_hybrid_parallel_domain(item_domain) and int(item.get("sync_expected") or 1) > 1:
                        notify_hybrid_batch_left(item_domain, batch)
                    if preferred_username:
                        account_temporarily_busy = not _is_account_done_today(
                            item_domain, preferred_username, item_source_kind
                        )
                    else:
                        account_temporarily_busy = _domain_has_unused_account(
                            item_domain, accounts_for_item, source_kind=item_source_kind
                        )
                    configured_names = [str(a.get("username") or "") for a in _domain_accounts.get(item_domain, []) if a.get("username")]
                    if not configured_names:
                        account_reason = "NO_CONFIGURED_ACCOUNT"
                    elif preferred_username and not any(str(a.get("username") or "").casefold() == str(preferred_username).casefold() for a in accounts_for_item):
                        account_reason = "PINNED_ACCOUNT_UNAVAILABLE"
                    elif not open_accounts:
                        account_reason = "NO_OPEN_ACCOUNT_CONFIRMED"
                    elif account_temporarily_busy:
                        account_reason = "ACCOUNT_BUSY_OR_UNAVAILABLE"
                    elif all(_is_account_done_today(item_domain, name, item_source_kind) for name in configured_names):
                        account_reason = "QUOTA_EXHAUSTED"
                    else:
                        account_reason = "NO_ELIGIBLE_ACCOUNT"
                    if not account_temporarily_busy:
                        append_code_history(
                            event_type="FINAL_RESULT", code=code, target_url=item_target_url,
                            account="", status=account_reason,
                            message=f"configured={len(configured_names)} open={open_accounts}; eligibility unchanged",
                        )
                    if account_temporarily_busy:
                        _busy_delay = 0.25 if _is_hybrid_parallel_domain(item_domain) else 1
                        if work_item_id and _durable_inbox is not None:
                            await asyncio.get_running_loop().run_in_executor(
                                _INBOX_STATE_EXECUTOR,
                                _durable_inbox.defer_work_item,
                                int(work_item_id),
                                "all accounts temporarily busy",
                                _busy_delay,
                            )
                            if _inbox_wakeup is not None:
                                _inbox_wakeup.set()
                        elif inbox_id and _durable_inbox is not None:
                            await asyncio.get_running_loop().run_in_executor(
                                _INBOX_EXECUTOR,
                                _durable_inbox.retry_or_fail,
                                int(inbox_id),
                                "all accounts temporarily busy",
                                1,
                                claim_token,
                            )
                    elif work_item_id and _durable_inbox is not None:
                        await asyncio.get_running_loop().run_in_executor(
                            _INBOX_STATE_EXECUTOR,
                            _durable_inbox.complete_work_item,
                            int(work_item_id),
                        )
                    elif inbox_id and _durable_inbox is not None:
                        await asyncio.get_running_loop().run_in_executor(
                            _INBOX_EXECUTOR,
                            _durable_inbox.complete_item,
                            int(inbox_id),
                            claim_token,
                        )
                    _busy_key = (item_domain, code)
                    _busy_now = time.monotonic()
                    _busy_cache = getattr(bot_state, "_busy_log_at", None)
                    if _busy_cache is None:
                        _busy_cache = {}
                        bot_state._busy_log_at = _busy_cache
                    if not account_temporarily_busy or (_busy_now - _busy_cache.get(_busy_key, 0.0)) >= 5.0:
                        if account_temporarily_busy:
                            _busy_cache[_busy_key] = _busy_now
                        logger.warning(
                            "⏭️ [%s#%s] %s %s: %s",
                            item_domain,
                            worker_id,
                            "tạm hoãn" if account_temporarily_busy else "bỏ",
                            code,
                            account_reason,
                        )
                    continue

                if is_site_code_duplicate(item_domain, account["username"], code):
                    if _is_hybrid_parallel_domain(item_domain) and int(item.get("sync_expected") or 1) > 1:
                        notify_hybrid_batch_left(item_domain, batch)
                    logger.info(
                        "⏭️ [%s#%s] duplicate domain-user-code: %s/%s/%s",
                        item_domain,
                        worker_id,
                        item_domain,
                        account["username"],
                        code,
                    )
                    if work_item_id and _durable_inbox is not None:
                        await asyncio.get_running_loop().run_in_executor(
                            _INBOX_STATE_EXECUTOR,
                            _durable_inbox.complete_work_item,
                            int(work_item_id),
                        )
                    elif inbox_id and _durable_inbox is not None:
                        await asyncio.get_running_loop().run_in_executor(
                            _INBOX_STATE_EXECUTOR,
                            _durable_inbox.complete_item,
                            int(inbox_id),
                            claim_token,
                        )
                    continue

                if pinned_account is None and _fast_res is not None:
                    # Mã mới hoàn toàn đã khóa chống trùng tức thời trên RAM -> ghi SQLite nền để bắn 0ms!
                    known_set = getattr(db, "_dispatch_known_codes", None)
                    if isinstance(known_set, set):
                        known_set.add((item_domain, code.upper()))
                    dispatch_reserved = True
                    loop.run_in_executor(
                        _DB_EXECUTOR, db.reserve_dispatch, item_domain, code, batch, lane, account["username"],
                    )
                else:
                    dispatch_reserved = await loop.run_in_executor(
                        _DB_EXECUTOR, db.reserve_dispatch, item_domain, code, batch, lane, account["username"],
                    )
                    if not dispatch_reserved:
                        if _is_hybrid_parallel_domain(item_domain) and int(item.get("sync_expected") or 1) > 1:
                            notify_hybrid_batch_left(item_domain, batch)
                        logger.info("⏭️ [%s] %s đã được phân cho làn khác hoặc đã dùng", item_domain, code)
                        await _complete_domain_item(work_item_id, inbox_id, claim_token)
                        continue

                logger.info(f"⌨️ Đang nhập | {code} → {account['username']}")
                _submit_wait_ctx.set({
                    "pickup_mono": _pickup_mono,
                    "pickup_age_s": _pickup_age_s,
                    "enq_mono": item.get("enq_mono"),
                })
                item_sync_expected = (
                    min(max(1, int(item.get("sync_expected") or 1)), _domain_slot_limit(item_domain))
                    if _is_hybrid_parallel_domain(item_domain)
                    else 1
                )
                status = await _submit_code_with_account_retries(
                    account, code, item_target_url, item_domain,
                    sync_expected=item_sync_expected,
                    source_kind=item_source_kind,
                    batch_id=batch if _is_hybrid_parallel_domain(item_domain) else "",
                )
                if status == "PENDING_VERIFICATION" and item_domain not in _VERIFY_WAIT_DOMAINS:
                    # FIX4: không có worker nào chờ xác minh cho domain này -> không được
                    # complete (mất mã). Đổi sang defer có giới hạn retry.
                    logger.warning(
                        "⌛ [%s#%s] %s PENDING_VERIFICATION nhưng domain không có bước xác minh tay → defer",
                        item_domain, worker_id, code,
                    )
                    status = "TOKEN_NOT_READY"
                if status == "ACCOUNT_NO_TAB":
                    def _unpin_lane(_db=db, _dom=item_domain, _code=code.upper(), _batch=batch, _lane=lane, _acc=account["username"]):
                        fn = getattr(_db, "release_dispatch_unpinned", None)
                        if callable(fn):
                            fn(_dom, _code, _batch, _lane, _acc)
                            return
                        lock_obj = getattr(_db, "_lock", None)
                        conn_obj = getattr(_db, "conn", None)
                        if lock_obj is not None and conn_obj is not None:
                            with lock_obj, conn_obj:
                                conn_obj.execute(
                                    "DELETE FROM code_dispatch_lanes WHERE domain=? AND code=? AND batch=? AND lane=? AND account=?",
                                    (_dom, _code, _batch, _lane, _acc),
                                )
                    await loop.run_in_executor(_DB_EXECUTOR, _unpin_lane)
                    dispatch_reserved = False
                    _clear_site_code_duplicate(item_domain, account["username"], code)
                    if work_item_id and _durable_inbox is not None:
                        await asyncio.get_running_loop().run_in_executor(
                            _INBOX_STATE_EXECUTOR,
                            _durable_inbox.defer_work_item,
                            int(work_item_id),
                            f"account {account['username']} missing tab — reassigning",
                            0.2,
                        )
                        if _inbox_wakeup is not None:
                            _inbox_wakeup.set()
                    elif inbox_id and _durable_inbox is not None:
                        await asyncio.get_running_loop().run_in_executor(
                            _INBOX_EXECUTOR,
                            _durable_inbox.retry_or_fail,
                            int(inbox_id),
                            f"account {account['username']} missing tab — reassigning",
                            0.2,
                            claim_token,
                        )
                    else:
                        retry_item = dict(item)
                        retry_item["_volatile_attempts"] = int(item.get("_volatile_attempts", 0)) + 1
                        if retry_item["_volatile_attempts"] <= 3:
                            try:
                                queue.put_nowait(retry_item)
                            except asyncio.QueueFull:
                                pass
                    continue
                if status in {"TOKEN_NOT_READY", "RATE_LIMITED", "INFRA_FAILURE"}:
                    await loop.run_in_executor(
                        _DB_EXECUTOR, db.allow_dispatch_retry, item_domain, code, batch, lane, account["username"],
                    )
                    dispatch_reserved = False

                if status == "TOKEN_NOT_READY":
                    # Chưa hề gửi request giftcode; defer có giới hạn để token
                    # trang có thêm thời gian sinh ra, thay vì bỏ mất code.
                    _clear_site_code_duplicate(item_domain, account["username"], code)
                    if work_item_id and _durable_inbox is not None:
                        await asyncio.get_running_loop().run_in_executor(
                            _INBOX_STATE_EXECUTOR,
                            _durable_inbox.retry_work_item,
                            int(work_item_id),
                            "token/sync chưa sẵn sàng (XX88 Turnstile hoặc QQ88 sync)",
                            1,
                        )
                        if _inbox_wakeup is not None:
                            _inbox_wakeup.set()
                    elif inbox_id and _durable_inbox is not None:
                        await asyncio.get_running_loop().run_in_executor(
                            _INBOX_EXECUTOR,
                            _durable_inbox.retry_or_fail,
                            int(inbox_id),
                            "token/sync chưa sẵn sàng (XX88 Turnstile hoặc QQ88 sync)",
                            1,
                            claim_token,
                        )
                    else:
                        retry_item = dict(item)
                        retry_item["_volatile_attempts"] = int(item.get("_volatile_attempts", 0)) + 1
                        if retry_item["_volatile_attempts"] <= 2:
                            try:
                                queue.put_nowait(retry_item)
                            except asyncio.QueueFull:
                                logger.warning("⚠️ [%s#%s] queue full khi defer TOKEN_NOT_READY %s", item_domain, worker_id, code)
                    logger.warning(
                        "⏳ [%s#%s] %s — token chưa sẵn, defer ngắn",
                        item_domain, worker_id, code,
                    )
                    continue

                if status == "PENDING_VERIFICATION":
                    # Không tái dùng tab/account đang xác minh. Khi
                    # tab hiện tại đang chờ Cloudflare/captcha: việc đó chỉ tạo
                    # No available non-blocked tab rồi làm rối thứ tự queue.
                    # Watcher sẽ đưa đúng Edge tab ra foreground cho người dùng,
                    # giữ tab bị block và cleanup xong mới nhả domain worker.
                    logger.warning(
                        "🖐️ [%s#%s] %s đang chờ xác minh thủ công — tạm dừng worker domain, "
                        "không lấy mã kế tiếp",
                        item_domain, worker_id, code,
                    )
                    verification_done = True
                    if browser_engine is not None and item_domain in {
                        "tangquaqq88.com", "hi88-freecode.pages.dev", "llwincode.com"
                    }:
                        verification_done = await browser_engine.wait_for_pending_verification(
                            item_domain,
                            account["username"],
                            timeout_seconds=float(
                                getattr(Config, "PENDING_VERIFY_WORKER_WAIT_SECONDS", 210.0)
                            ),
                        )
                    if not verification_done:
                        logger.warning(
                            "⌛ [%s#%s] worker hết thời gian chờ xác minh %s; "
                            "watcher vẫn không bị cancel",
                            item_domain, worker_id, code,
                        )
                    verification_outcome = None
                    if verification_done and browser_engine is not None:
                        try:
                            verification_outcome = browser_engine.consume_pending_verification_result(
                                item_domain, account["username"], code
                            )
                        except Exception as exc:
                            logger.debug("⚠️ [%s] consume verify outcome lỗi: %s", item_domain, exc)

                    if verification_outcome:
                        verify_status = str(verification_outcome.get("status") or "NO_RESULT").upper()
                        if verify_status in {"SUCCESS_POINTS", "SUCCESS_NO_POINTS"}:
                            await _mark_account_done_today(
                                item_domain, account["username"], source_kind=item_source_kind
                            )
                            await _mark_code_used_if_final(item_domain, code, verify_status)
                            logger.info(
                                "🔄 [%s] %s SUCCESS sau xác minh → ngừng account này hôm nay, xoay account kế tiếp",
                                item_domain, account["username"],
                            )
                            try:
                                schedule_tracked_task(
                                    send_submit_success_notification(
                                        domain=item_domain,
                                        user=account["username"],
                                        code=code,
                                        has_points=bool(verification_outcome.get("has_points", False)),
                                        result_message=str(verification_outcome.get("message", "") or ""),
                                    ),
                                    bot_state.bg_tasks,
                                    name=f"submit-success-verify-{item_domain}-{account['username']}-{code}",
                                )
                            except Exception:
                                pass
                        elif verify_status == "FAILED":
                            await _mark_code_used_if_final(item_domain, code, "FAILED")
                        logger.info(
                            "🎯 [%s#%s] %s outcome sau xác minh → %s",
                            item_domain, worker_id, code, verify_status,
                        )
                    else:
                        logger.warning(
                            "⚠️ [%s#%s] %s xác minh xong nhưng chưa có outcome business rõ ràng — không khóa account",
                            item_domain, worker_id, code,
                        )
                    _clear_site_code_duplicate(item_domain, account["username"], code)
                    if work_item_id and _durable_inbox is not None:
                        await asyncio.get_running_loop().run_in_executor(
                            _INBOX_STATE_EXECUTOR,
                            _durable_inbox.complete_work_item,
                            int(work_item_id),
                        )
                    elif inbox_id and _durable_inbox is not None:
                        await asyncio.get_running_loop().run_in_executor(
                            _INBOX_EXECUTOR,
                            _durable_inbox.complete_item,
                            int(inbox_id),
                            claim_token,
                        )
                    logger.info(
                        "▶️ [%s#%s] xác minh/cleanup %s đã kết thúc — tiếp tục mã kế tiếp",
                        item_domain, worker_id, code,
                    )
                    continue

                if status == "SITE_UI_CHANGED":
                    if work_item_id and _durable_inbox is not None:
                        await asyncio.get_running_loop().run_in_executor(
                            _INBOX_STATE_EXECUTOR,
                            _durable_inbox.complete_work_item,
                            int(work_item_id),
                        )
                    elif inbox_id and _durable_inbox is not None:
                        await asyncio.get_running_loop().run_in_executor(
                            _INBOX_STATE_EXECUTOR,
                            _durable_inbox.complete_item,
                            int(inbox_id),
                            claim_token,
                        )
                    continue

                if status == "RATE_LIMITED":
                    if account is not None:
                        _clear_site_code_duplicate(item_domain, account["username"], code)
                    delay = max(0.1, float(getattr(Config, "RATE_LIMIT_BACKOFF_SECONDS", 5.0)))
                    if item_domain == "getcodexx8bonus.pages.dev":
                        delay = max(delay, 12.0)
                    if work_item_id and _durable_inbox is not None:
                        await asyncio.get_running_loop().run_in_executor(
                            _INBOX_STATE_EXECUTOR,
                            _durable_inbox.defer_work_item,
                            int(work_item_id),
                            "remote rate limited",
                            delay,
                        )
                        if _inbox_wakeup is not None:
                            _inbox_wakeup.set()
                    elif inbox_id and _durable_inbox is not None:
                        await asyncio.get_running_loop().run_in_executor(
                            _INBOX_EXECUTOR,
                            _durable_inbox.retry_or_fail,
                            int(inbox_id),
                            "remote rate limited",
                            delay,
                            claim_token,
                        )
                    else:
                        await asyncio.sleep(delay)
                        try:
                            queue.put_nowait(dict(item))
                        except asyncio.QueueFull:
                            logger.warning("⚠️ [%s#%s] queue full while deferring rate limit for %s", item_domain, worker_id, code)
                    continue

                if status == "INFRA_FAILURE":
                    if account is not None:
                        _clear_site_code_duplicate(item_domain, account["username"], code)
                    retry_state = "retried"
                    if work_item_id and _durable_inbox is not None:
                        retry_state = await asyncio.get_running_loop().run_in_executor(
                            _INBOX_STATE_EXECUTOR,
                            _durable_inbox.retry_work_item,
                            int(work_item_id),
                            f"browser infrastructure unavailable for {code}",
                            10,
                        )
                    elif inbox_id and _durable_inbox is not None:
                        retry_state = await asyncio.get_running_loop().run_in_executor(
                            _INBOX_EXECUTOR,
                            _durable_inbox.retry_or_fail,
                            int(inbox_id),
                            f"browser infrastructure unavailable for {code}",
                            10,
                            claim_token,
                        )
                    # DurableInbox sẽ tự đưa row pending trở lại queue sau
                    # backoff. Chỉ requeue trực tiếp khi item không có inbox
                    # row, tránh tạo hai bản sao của cùng một code.
                    if retry_state == "retried" and not inbox_id and not work_item_id:
                        attempts = int(item.get("_volatile_attempts", 0)) + 1
                        if attempts <= 2:
                            try:
                                queue.put_nowait({**item, "_volatile_attempts": attempts})
                            except asyncio.QueueFull:
                                logger.warning("⚠️ [%s#%s] queue full while deferring %s", item_domain, worker_id, code)
                    continue

                # ✅ FIX RETRY-STORM + RESET TOÀN ROW:
                # _submit_code_with_account_retries() ĐÃ tự retry nội bộ
                # (theo MAX_RETRIES_PER_ACCOUNT) trước khi trả về đây, nên
                # mọi kết quả SUCCESS*/FAILED/NO_RESULT ở tầng này đều là
                # kết quả CUỐI CÙNG cho đúng 1 code trong dòng inbox (dòng
                # có thể chứa nhiều code nếu 1 tin nhắn Telegram có nhiều
                # mã). Trước đây:
                #   - FAILED  → mark_failed() ghi đè TOÀN BỘ dòng, xoá luôn
                #     tiến độ của các code anh em khác chưa xử lý xong.
                #   - còn lại (NO_RESULT) → retry() reset TOÀN BỘ dòng về
                #     'pending' + remaining_items=0, KHÔNG giới hạn số lần
                #     → bị replay lại (fetch lại message, extract lại code,
                #     submit lại) VÔ HẠN mỗi vài giây, làm nghẽn queue và
                #     trễ tin nhắn mới.
                # Giờ mọi outcome ở tầng code-đơn-lẻ này đều dùng
                # complete_item() để CHỈ giảm remaining_items của dòng
                # (không đụng tới code anh em khác, không replay lại toàn
                # bộ tin nhắn Telegram). Việc retry ở cấp submit đã được
                # _submit_code_with_account_retries() đảm nhiệm; muốn retry
                # nhiều hơn thì tăng MAX_RETRIES_PER_ACCOUNT trong .env.
                if work_item_id and _durable_inbox is not None:
                    asyncio.get_running_loop().run_in_executor(
                        _INBOX_STATE_EXECUTOR,
                        _durable_inbox.complete_work_item,
                        int(work_item_id),
                    )
                elif inbox_id and _durable_inbox is not None:
                    asyncio.get_running_loop().run_in_executor(
                        _INBOX_EXECUTOR, _durable_inbox.complete_item, int(inbox_id), claim_token
                    )

                icon = "✅" if status.startswith("SUCCESS") else ("❌" if status == "FAILED" else "⏰")
                logger.info(f"{icon} [{item_domain}#{worker_id}] {code} → {status}")
            except Exception as e:
                logger.error(f"❌ [{item_domain}#{worker_id}] {code}: {e}")
                if dispatch_reserved:
                    logger.warning("⚠️ [%s] %s chưa xác định kết quả, giữ làn để tránh gửi lại", item_domain, code)
                    try:
                        await _complete_domain_item(work_item_id, inbox_id, claim_token)
                    except Exception:
                        logger.exception("❌ Không thể hoàn tất item chưa xác định work_item=%s", work_item_id)
                    continue
                if account is not None:
                    _clear_site_code_duplicate(item_domain, account["username"], code)
                if work_item_id and _durable_inbox is not None:
                    try:
                        await asyncio.get_running_loop().run_in_executor(
                            _INBOX_STATE_EXECUTOR,
                            _durable_inbox.retry_work_item,
                            int(work_item_id),
                            f"domain worker: {e}",
                            5,
                        )
                    except Exception:
                        logger.exception("❌ Không thể retry work item=%s", work_item_id)
                elif inbox_id and _durable_inbox is not None:
                    try:
                        # ✅ FIX: retry_or_fail — bound bởi MAX_INBOX_ATTEMPTS.
                        await asyncio.get_running_loop().run_in_executor(
                            _INBOX_EXECUTOR,
                            _durable_inbox.retry_or_fail,
                            int(inbox_id),
                            f"domain worker: {e}",
                            5,
                            claim_token,
                        )
                    except Exception:
                        logger.exception("❌ Không thể retry inbox row=%s", inbox_id)
                elif not work_item_id and not inbox_id:
                    # Defensive fallback cho chế độ chạy không có durable inbox:
                    # lỗi tạm thời không được làm rơi code khỏi domain queue.
                    volatile_attempts = int(item.get("_volatile_attempts", 0)) + 1
                    if volatile_attempts <= 3:
                        retry_item = dict(item)
                        retry_item["_volatile_attempts"] = volatile_attempts
                        try:
                            queue.put_nowait(retry_item)
                        except asyncio.QueueFull:
                            logger.error(
                                "❌ [%s#%s] mất item %s vì domain queue đầy và không có DurableInbox",
                                item_domain,
                                worker_id,
                                code,
                            )
                    else:
                        logger.error(
                            "🛑 [%s#%s] bỏ item %s sau %s lỗi khi không có DurableInbox",
                            item_domain,
                            worker_id,
                            code,
                            volatile_attempts - 1,
                        )
            finally:
                if account is not None:
                    _release_account_reservation(item_domain, account.get("username"))
                reset_log_context(item_tok)
                if current_task is not None:
                    _active_submit_tasks.discard(current_task)
                queue.task_done()
    finally:
        reset_log_context(log_tok)


def _ensure_domain_workers(domain: str, url: str, requested: int) -> int:
    workers = _domain_workers.setdefault(domain, [])
    total = min(requested, _domain_slot_limit(domain))
    added = max(0, total - len(workers))
    for worker_id in range(len(workers) + 1, total + 1):
        worker = asyncio.create_task(domain_code_worker(domain, url, worker_id), name=f"domain-{domain}-{worker_id}")
        workers.append(worker)
        bot_state.bg_tasks.add(worker)
    return added


def start_domain_workers():
    global _domain_accounts
    _domain_accounts = build_domain_accounts_map()
    dmap = {}
    for cfg in Config.CHANNEL_CONFIG.values():
        if not cfg.get("enabled", True):
            continue
        d = normalize_domain(cfg.get("url", ""))
        if d and d not in dmap:
            dmap[d] = cfg["url"]

    db_init = _systems.get("db") if _systems else None
    if db_init is not None and hasattr(db_init, "get_account_rotation"):
        today_init = _today_str()
        for dom_init in list(_domain_accounts):
            try:
                cur_i, exh_i = db_init.get_account_rotation(dom_init, today_init)
                bot_state._domain_account_cursor.setdefault(dom_init, cur_i)
                bot_state._rotation_loaded_domains.add(dom_init)
                for u_done in exh_i:
                    bot_state._daily_used.add((today_init, dom_init, u_done))
                if dom_init in _SPLIT_QUOTA_DOMAINS:
                    for bkt in ("ocr", "spoiler"):
                        qk = f"{dom_init}:{bkt}"
                        _, b_exh = db_init.get_account_rotation(qk, today_init)
                        bot_state._rotation_loaded_domains.add(qk)
                        for u_done in b_exh:
                            bot_state._daily_used.add((today_init, qk, u_done))
            except Exception as _rot_exc:
                logger.debug("⚠️ preload rotation %s: %s", dom_init, _rot_exc)

    total = 0
    for d, url in dmap.items():
        if d in _domain_workers:
            continue
        if _is_hybrid_parallel_domain(d):
            total += _ensure_domain_workers(d, url, _domain_slot_limit(d))
            continue
        profile = get_site_profile(d)
        available = len(_domain_accounts.get(d, []))
        if d == "llwincode.com":
            warm_slots = _domain_slot_limit(d)
        elif is_tampermonkey_bridge_domain(d):
            warm_slots = max(1, min(2, available))
        else:
            warm_slots = int(profile.tab_slots) if profile is not None else 1
        if _parallel_panel_domain(d):
            available = min(2, available) * 2
        total += _ensure_domain_workers(d, url, max(1, min(warm_slots, available)))
    logger.info(f"🚀 {total} domain workers (browser-only) cho {len(dmap)} domain")


async def _mark_code_used_if_final(domain: str, code: str, status: str):
    if status not in ("SUCCESS_POINTS", "SUCCESS_NO_POINTS", "FAILED"):
        return
    db = _systems.get("db") if _systems else None
    if db is None:
        return
    try:
        cu = str(code or "").strip().upper()
        cache = getattr(db, "_used_codes_cache", None)
        if isinstance(cache, set) and cu:
            cache.add((domain, cu))
        loop = asyncio.get_running_loop()
        loop.run_in_executor(_DB_EXECUTOR, db.mark_code_used, domain, code)
    except Exception as e:
        logger.debug(f"⚠️ mark_code_used: {e}")




# ═══════════════════════════════════════════════════════════════
# EXTRACT CODE
# ═══════════════════════════════════════════════════════════════
def validate_candidate(code: str, target_url: str, source: str = "normal"):
    try:
        return CodeValidator.validate_code(code, target_url, source=source)
    except TypeError:
        return CodeValidator.validate_code(code, target_url)


def get_filter_group_name(target_url: str) -> str:
    name, _ = CodeValidator.get_filter_group(target_url)
    return name


def unique_keep_order(items):
    seen, result = set(), []
    for it in items:
        c = CodeValidator.clean_code(it)
        if not c:
            continue
        u = c.upper()
        if u not in seen:
            seen.add(u)
            result.append(c)
    return result


def remove_noise_from_text(text: str) -> str:
    t = text or ""
    t = _URL_RE.sub(" ", t)
    t = _WWW_RE.sub(" ", t)
    t = _DOMAIN_RE.sub(" ", t)
    t = _HASHTAG_RE.sub(" ", t)
    return t.replace("：", ":").replace("|", " ").replace("•", " ")


def line_has_code_marker(line: str) -> bool:
    return bool(_CODE_MARKER_RE.search(line or ""))


def line_is_noise(line: str) -> bool:
    u = line.strip()
    if not u:
        return True
    if _NOISE_RE.search(u):
        return True
    if _CURRENCY_RE.search(u):
        return True
    return False


_VIETNAMESE_DIACRITIC_RE = re.compile(r"[àáảãạăằắẳẵặâầấẩẫậèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵđ]", re.IGNORECASE)


def _line_has_vietnamese(line: str) -> bool:
    if not line:
        return False
    if _VIETNAMESE_DIACRITIC_RE.search(line):
        return True
    lower = line.lower()
    return any(w in lower for w in CodeValidator.VIETNAMESE_TEXT_WORDS)


def extract_tokens_from_line(line: str):
    mn = getattr(Config, "CODE_MIN_LENGTH", 6)
    mx = getattr(Config, "CODE_MAX_LENGTH", 15)
    return [c for c in _TOKEN_RE.findall(line or "") if mn <= len(CodeValidator.clean_code(c)) <= mx]


def extract_spoiler_codes(event, target_url: str):
    codes = []
    message = getattr(event, "message", None)
    if message is None:
        return codes
    entities = getattr(message, "entities", None) or []
    full = getattr(message, "message", None) or getattr(message, "text", None) or ""
    _, rich_spoilers = extract_rich_message_text_and_spoilers(message)
    diagnose_s8 = True  # diagnostics for every domain; validation unchanged
    if not full and not rich_spoilers and not diagnose_s8:
        return codes
    seen_candidates = set()
    rejected: dict[str, int] = {}
    spans = 0
    try:
        seen_codes = set()
        all_spoilers = list(_iter_spoiler_texts(full, entities)) + list(rich_spoilers)
        for sp in all_spoilers:
            spans += 1
            for line in (sp.splitlines() if "\n" in sp else [sp]):
                line = line.strip()
                if not line:
                    continue
                for tok in (extract_tokens_from_line(line) or [line]):
                    candidate_key = CodeValidator.clean_code(tok).upper()
                    if not candidate_key or candidate_key in seen_candidates:
                        continue
                    seen_candidates.add(candidate_key)
                    v = validate_candidate(tok, target_url, source="spoiler")
                    clean_code = v.get("clean_code")
                    normalized = str(clean_code or "").upper()
                    if diagnose_s8 and not v.get("valid"):
                        reason = v.get("reason") or ""
                        if v.get("is_fake"):
                            group = "shape_or_noise"
                        elif "Độ dài không hợp lệ" in reason:
                            group = "length"
                        elif "Không đủ đặc điểm code thật" in reason:
                            group = "entropy"
                        elif "không thuộc" in reason:
                            group = "site"
                        else:
                            group = "other"
                        rejected[group] = rejected.get(group, 0) + 1
                    if v.get("valid") and normalized and normalized not in seen_codes:
                        seen_codes.add(normalized)
                        codes.append(clean_code)
                        logger.info(f"🔒 Spoiler: {v['clean_code']}")
    except Exception as e:
        logger.warning(f"⚠️ spoiler: {e}")
        if diagnose_s8:
            rejected["extract_error"] = 1
    if diagnose_s8:
        logger.info(
            "[SpoilerDiag] domain=%s chat=%s message_id=%s entities=%d spans=%d candidates=%d accepted=%d rejected=%s",
            normalize_domain(target_url), getattr(event, "chat_id", None), getattr(message, "id", None),
            sum(isinstance(entity, MessageEntitySpoiler) for entity in entities),
            spans, len(seen_candidates), len(codes),
            ",".join(f"{group}:{count}" for group, count in sorted(rejected.items())) or "-",
        )
    return unique_keep_order(codes)


def extract_marker_near_codes(text: str, target_url: str):
    lines = [l.strip() for l in remove_noise_from_text(text).splitlines()]
    codes = []
    _, group_config = CodeValidator.get_filter_group(target_url)
    marker_scan_lines = max(
        0,
        int(group_config.get("marker_scan_lines", 3) or 0),
    )
    for i, line in enumerate(lines):
        if not line_has_code_marker(line):
            continue
        scan = [line] if line else []
        for off in range(1, marker_scan_lines + 1):
            if i + off < len(lines):
                scan.append(lines[i + off])
        for sl in scan:
            if line_is_noise(sl):
                continue
            for tok in extract_tokens_from_line(sl):
                v = validate_candidate(CodeValidator.clean_code(tok), target_url, source="marker")
                if v["valid"]:
                    codes.append(v["clean_code"])
                    logger.info(f"🎯 Marker: {v['clean_code']}")
    return unique_keep_order(codes)


_PLAIN_TEXT_ORDER_PHONE_CONTEXT_RE = re.compile(
    r"(?:mã\s*(?:đơn|don|dh)|đơn\s*hàng|don\s*hang|order|invoice|"
    r"transaction|tracking|mã\s*giao\s*dịch|ma\s*giao\s*dich|"
    r"sđt|sdt|điện\s*thoại|dien\s*thoai|phone|hotline|liên\s*hệ|lien\s*he)",
    re.IGNORECASE,
)


def _plain_text_token_is_safe(token: str, line: str) -> bool:
    """Conservative guard for unmarked text; markers/spoilers use stricter paths."""
    clean = CodeValidator.clean_code(token)
    if not clean or not any(ch.isalpha() for ch in clean):
        # Không tự suy đoán số thuần trong text thường: tránh số điện thoại,
        # mã OTP, ngày tháng và mã đơn chỉ gồm chữ số.
        return False

    digit_count = sum(ch.isdigit() for ch in clean)
    if digit_count >= 7 or (len(clean) >= 10 and digit_count / len(clean) >= 0.7):
        return False

    context = line[max(0, line.find(token) - 40): line.find(token) + len(token) + 40]
    if _PLAIN_TEXT_ORDER_PHONE_CONTEXT_RE.search(context):
        return False

    return True


def extract_plain_text_codes(text: str, target_url: str):
    """Scan ordinary text conservatively when no spoiler/marker code was found."""
    if not text:
        return []

    codes = []
    # HI88/XX88/RR88/GG88/MM88: mọi mã thật đi qua plain-text phải có chữ số
    # (chặn từ thường toàn chữ như VALORANT, TOPNOHU, DARKEST) và chặn tên brand+VIP.
    group_name = get_filter_group_name(target_url)
    requires_digit = group_name in {"hi88", "xx88", "multi_site_strict", "mm88"}
    for raw_line in remove_noise_from_text(text).splitlines():
        line = raw_line.strip()
        if not line or line_has_code_marker(line) or line_is_noise(line):
            continue
        for token in extract_tokens_from_line(line):
            if not _plain_text_token_is_safe(token, line):
                continue
            up_tok = CodeValidator.clean_code(token).upper()
            if up_tok.endswith(("VIP", "CSDL", "LINK", "NOHU", "BANCA", "CASINO", "LIVE", "GAME", "FREE", "CODE")):
                continue
            if requires_digit and not any(ch.isdigit() for ch in up_tok):
                continue
            result = validate_candidate(
                CodeValidator.clean_code(token), target_url, source="plain_text"
            )
            if result.get("valid"):
                codes.append(result.get("clean_code") or token)
                logger.info("🎯 Plain-text: %s", result.get("clean_code") or token)
    return unique_keep_order(codes)



from llwin_kt_parser import extract_llwin_kt_codes_ex


def extract_bot_code_lists(text: str, channel_cfg: dict | None = None) -> list[str]:
    """Compatibility entry point for CSKH text parsers.

    PATCH_MARKER_2026-12-15-cskh-tail9: chỉ GG88/RR88/MM88 CSKH được bật
    thuật toán khối 9 mã cuối tin qua ``cskh_tail9`` trong config.
    """
    return extract_cskh_codes(
        text,
        tail9=bool((channel_cfg or {}).get("cskh_tail9")),
    )


def extract_hi88_near_link_codes(text: str, target_url: str) -> list:
    if not text:
        return []
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    codes = []
    for i, line in enumerate(lines):
        if "hi88-freecode.pages.dev" not in line.lower():
            continue
        nearby = []
        for off in range(1, 4):
            if i - off >= 0:
                nearby.append(lines[i - off])
            if i + off < len(lines):
                nearby.append(lines[i + off])
        for candidate_line in nearby:
            if line_is_noise(candidate_line):
                continue
            if _line_has_vietnamese(candidate_line):
                continue
            for tok in extract_tokens_from_line(candidate_line):
                v = validate_candidate(tok, target_url, source="marker")
                if v["valid"]:
                    codes.append(v["clean_code"])
                    logger.info(f"🎯 [HI88-LINK] {v['clean_code']}")
    return unique_keep_order(codes)


def extract_codes_by_regex(text: str, site_type: str = "qq88") -> list:
    if not text:
        return []
    codes = []
    if site_type == "qq88":
        BL = {"QQ88", "CODE", "DANGNHAP", "GAMEBAI", "NOHU", "CASINO", "REVIEWPHIM", "TINTUC", "KHUYENMAI", "GIFTCODE", "FREECODE", "CAMERA", "TROLL", "BONGDA", "THETHAO", "MINIGAME"}
        for m in _ALNUM_TOKEN_RE.findall(text):
            if any(k in m.upper() for k in BL):
                continue
            hl = any(c.isalpha() for c in m)
            hd = any(c.isdigit() for c in m)
            hll = any(c.islower() for c in m)
            hu = any(c.isupper() for c in m)
            if hl and (hd or (hll and hu)):
                codes.append(m)
    return list(dict.fromkeys(codes))



_78WIN_TEXT_STRONG_SPECIAL = frozenset("#$%&*@=?!+~^")
_78WIN_TEXT_ALL_SPECIAL = frozenset(getattr(Config, "SPECIAL_CODE_CHARS_30", "") or "~!@#$%^&*()_+{}|:\"<>?`=[]\\;',./»«-")
_78WIN_TEXT_DATE_RE = re.compile(r"^\d{1,4}[/\-:]\d{1,2}(?:[/\-:]\d{1,4})?$")
_78WIN_TEXT_CLEAN_RE = re.compile(r"[^A-Za-z0-9]+")

_F168_CODE_RE = re.compile(
    r"M[ÃA]\s*CODE\s*[:\-–—]\s*([A-Za-z0-9]{6,15})\b",
    re.IGNORECASE,
)
_F8BET_ANGLE_AFTER_MARKER_RE = re.compile(
    r"(?:M[ÓO]N\s*QU[ÀA]\s*B[ẤA]T\s*NG[ỜO]|M[ÃA]\s*CODE(?:\s*MAY\s*M[ẮA]N)?)[^<\n]{0,60}<\s*([A-Za-z0-9]{6,15})\s*>",
    re.IGNORECASE | re.DOTALL,
)
_F8BET_ANGLE_ANY_RE = re.compile(r"<\s*([A-Za-z0-9]{6,15})\s*>", re.DOTALL)
_FLY88_CAMEL_NOISE_RE = re.compile(r"^[A-Z][a-z]{3,}(?:[A-Z][a-z]{2,})*$")
_FLY88_BANNER_WORDS = frozenset({
    "DANGKY", "DANGNHAP", "NHANCODE", "KHUYENMAI", "TRANGCHU", "FANPAGE",
    "YOUTUBE", "FACEBOOK", "TIKTOK", "TELEGRAM", "HOTLINE", "SUPPORT",
    "LIVESTREAM", "MINIGAME", "GIFTCODE", "TAIKHOAN", "CHAMSOC", "HOIDAP",
    "SUKIEN", "THUONG", "QUATANG", "MIENPHI", "CODEFREE", "CAPTCHA",
})


def extract_78win_special_text_codes(text: str, target_url: str, *, min_special: int = 2) -> list[str]:
    """Tách mã 78WIN kèm >= 2 ký tự đặc biệt từ nội dung text / spoiler (VD: AB@12#CD -> AB12CD)."""
    if not text:
        return []
    strip_special = bool(getattr(Config, "SEVEN8WIN_STRIP_SPECIAL_CHARS", True))
    min_len = max(4, int(getattr(Config, "SEVEN8WIN_OCR_MIN_LENGTH", 6) or 6))
    max_len = max(min_len, int(getattr(Config, "SEVEN8WIN_OCR_MAX_LENGTH", 15) or 15))
    min_sp = max(1, int(min_special or getattr(Config, "SEVEN8WIN_OCR_MIN_SPECIAL_CHARS", 2) or 2))

    cleaned_text = _URL_RE.sub(" ", text)
    cleaned_text = _WWW_RE.sub(" ", cleaned_text)
    cleaned_text = _TME_RE.sub(" ", cleaned_text)
    cleaned_text = _DOMAIN_RE.sub(" ", cleaned_text)

    found: list[str] = []
    seen: set[str] = set()
    for raw_line in cleaned_text.splitlines():
        line = raw_line.strip()
        if not line or line_is_noise(line):
            continue
        for raw_tok in re.split(r"\s+", line):
            tok = raw_tok.strip(" \t\r\n\"'«»")
            if not tok or len(tok) < min_len + min_sp:
                continue
            if any(ch.isalpha() and not ch.isascii() for ch in tok):
                continue
            if _78WIN_TEXT_DATE_RE.match(tok):
                continue
            total_sp = sum(1 for ch in tok if ch in _78WIN_TEXT_ALL_SPECIAL)
            if total_sp < min_sp:
                continue
            first_alnum = next((i for i, ch in enumerate(tok) if ch.isascii() and ch.isalnum()), -1)
            last_alnum = next((i for i in range(len(tok) - 1, -1, -1) if tok[i].isascii() and tok[i].isalnum()), -1)
            if first_alnum < 0 or last_alnum <= first_alnum:
                continue
            inner = tok[first_alnum : last_alnum + 1]
            strong_sp = sum(1 for ch in tok if ch in _78WIN_TEXT_STRONG_SPECIAL)
            inner_sp = sum(1 for ch in inner if ch in _78WIN_TEXT_ALL_SPECIAL)
            if strong_sp == 0 and inner_sp < min_sp:
                continue
            alnum = _78WIN_TEXT_CLEAN_RE.sub("", tok)
            if not (min_len <= len(alnum) <= max_len) or not alnum.isalnum():
                continue
            if len(set(alnum.upper())) <= 2:
                continue
            if alnum.isdigit() and strong_sp < 2:
                continue
            candidate_for_validator = alnum if strip_special else tok
            v = validate_candidate(candidate_for_validator, target_url, source="marker")
            if v.get("valid"):
                final_code = str(v.get("clean_code") or candidate_for_validator) if strip_special else tok
                key = final_code.upper()
                if key not in seen:
                    seen.add(key)
                    found.append(final_code)
                    logger.info("🎯 [78WIN-2SP] %s (raw=%s)", final_code, tok)
            elif strip_special and alnum.isalpha() and len(set(alnum.upper())) >= 3 and strong_sp >= 2:
                if not CodeValidator.is_likely_fake(alnum, CodeValidator.get_filter_group(target_url)[1]):
                    key = alnum.upper()
                    if key not in seen:
                        seen.add(key)
                        found.append(alnum)
                        logger.info("🎯 [78WIN-2SP] %s (raw=%s)", alnum, tok)
    return found


def extract_f168_codes(text: str) -> list[str]:
    """F168: chỉ lấy mã đứng ngay sau 'Mã CODE:' (giữ nguyên chữ hoa/thường, VD: goPembk5)."""
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for m in _F168_CODE_RE.finditer(text):
        code = m.group(1).strip()
        if not code or not code.isascii() or not code.isalnum():
            continue
        if len(set(code.upper())) <= 2:
            continue
        if code not in seen:
            seen.add(code)
            found.append(code)
            logger.info("🎯 [F168] %s", code)
    return found


def extract_f8bet_angle_codes(text: str) -> list[str]:
    """F8BET: bắt mã trong dấu < ... > gần cuối tin (VD: Món quà bất ngờ: Mã CODE may mắn < rNVBP96u1t >)."""
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    # Ưu tiên cụm đứng sau 'Món quà bất ngờ' / 'Mã CODE'
    for m in _F8BET_ANGLE_AFTER_MARKER_RE.finditer(text):
        code = m.group(1).strip()
        if code.isascii() and code.isalnum() and len(set(code.upper())) >= 3 and code not in seen:
            seen.add(code)
            found.append(code)
            logger.info("🎯 [F8BET] %s", code)
    if found:
        return found
    # Dự phòng: lấy mã trong < ... > xuất hiện ở nửa cuối tin nhắn
    tail_start = max(0, len(text) // 3)
    tail_matches = list(_F8BET_ANGLE_ANY_RE.finditer(text[tail_start:]))
    if not tail_matches:
        tail_matches = list(_F8BET_ANGLE_ANY_RE.finditer(text))
    for m in tail_matches:
        code = m.group(1).strip()
        if not (code.isascii() and code.isalnum()) or len(set(code.upper())) < 3:
            continue
        has_mix = (any(c.isalpha() for c in code) and any(c.isdigit() for c in code)) or (
            any(c.isupper() for c in code) and any(c.islower() for c in code)
        )
        if has_mix and code not in seen:
            seen.add(code)
            found.append(code)
            logger.info("🎯 [F8BET] %s", code)
    return found


def _extract_fly88_9char_ocr_codes(text: str) -> list[str]:
    """FLY88 OCR ảnh: bắt đoạn mã đúng 9 ký tự ASCII gồm CẢ chữ hoa và chữ thường (VD: RCVsjMcKk)."""
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for raw_tok in re.findall(r"[A-Za-z0-9]{9}", str(text)):
        if not raw_tok.isascii():
            continue
        if not (any(c.isupper() for c in raw_tok) and any(c.islower() for c in raw_tok)):
            continue
        up = raw_tok.upper()
        if up in _FLY88_BANNER_WORDS or len(set(up)) <= 2:
            continue
        if _FLY88_CAMEL_NOISE_RE.fullmatch(raw_tok):
            continue
        if raw_tok not in seen:
            seen.add(raw_tok)
            found.append(raw_tok)
    return found


def _is_fly88_reward_url(value: str) -> bool:
    token = str(value or "").strip().rstrip(".,;:!?)]}…")
    if not token:
        return False
    try:
        parsed = urlparse(token if "://" in token else "https://" + token)
        return (
            parsed.scheme.lower() in {"http", "https"}
            and parsed.username is None
            and parsed.password is None
            and (parsed.hostname or "").lower().rstrip(".")
            in {"fly88code.com", "www.fly88code.com"}
        )
    except ValueError:
        return False


def _has_fly88_reward_link(message, raw_text: str = "") -> bool:
    for entity in getattr(message, "entities", None) or ():
        if _is_fly88_reward_url(getattr(entity, "url", "")):
            return True
    for row in getattr(getattr(message, "reply_markup", None), "rows", None) or ():
        for button in getattr(row, "buttons", None) or ():
            if _is_fly88_reward_url(getattr(button, "url", "")):
                return True
    text = raw_text or ""
    return any(_is_fly88_reward_url(match.group()) for match in _QQ88_LINK_TOKEN_RE.finditer(text))


def extract_codes_from_message(
    event,
    raw_text: str,
    target_url: str,
    channel_name: str = "",
    include_text_after_spoiler: bool = False,
    spoiler_codes: list[str] | None = None,
    channel_cfg: dict | None = None,
):
    # Contract: spoiler is always attempted before marker/regex/OCR paths.
    group = get_filter_group_name(target_url)
    logger.debug(f"[EXTRACT] group={group} | url={target_url}")

    spoiler = (
        extract_spoiler_codes(event, target_url)
        if spoiler_codes is None
        else list(spoiler_codes)
    )
    if spoiler:
        logger.warning(f"🎯 [SPOILER] {len(spoiler)}: {spoiler}")
        # HI88/QQ88 có thể có nhiều mã ở spoiler và caption; phải ưu tiên
        # merge trước fast path để không bỏ sót caption khi cờ bật mặc định.
        merge_spoiler_text = group in {"qq88", "hi88"}
        if merge_spoiler_text:
            collected = list(spoiler)
        elif getattr(Config, "SPOILER_FAST_PATH", True):
            return unique_keep_order(spoiler)
        elif not include_text_after_spoiler:
            return unique_keep_order(spoiler)
        else:
            collected = list(spoiler)
    else:
        collected = []

    if channel_cfg and channel_cfg.get("bot_code_lists"):
        started = time.perf_counter()
        bot_codes = extract_bot_code_lists(raw_text or "", channel_cfg)
        if bot_codes:
            logger.info(
                "🎯 [BOT-LIST%s] %s | %s mã | parse_ms=%.2f",
                "-TAIL9" if channel_cfg.get("cskh_tail9") else "",
                channel_name, len(bot_codes), (time.perf_counter() - started) * 1000.0,
            )
            return unique_keep_order(collected + bot_codes)
        # CSKH: do not fall through to generic regex on advertising text.
        logger.info("[BOT-LIST] %s | không tìm thấy cụm 9 mã hợp lệ", channel_name)
        return unique_keep_order(collected)

    if group == "qq88":
        caption = (
            getattr(event.message, "message", None)
            or getattr(event.message, "text", None)
            or raw_text
            or ""
        ).strip().lower()
        has_media = bool(getattr(event, "media", None))
        has_text = bool((raw_text or caption).strip())
        if collected:
            logger.info("✅ [QQ88] spoiler/text đã nhận; không yêu cầu link khi đã có mã hợp lệ")
        elif has_text:
            logger.info("✅ [QQ88] text")
        elif has_media:
            if "tangquaqq88.com" in caption:
                logger.info("⏭️ [QQ88] chỉ có caption/link, không có spoiler code → bỏ qua, không OCR")
            else:
                logger.info("⏭️ [QQ88] no link → skip")
                return []
        else:
            logger.info("⏭️ [QQ88] nothing → skip")
            return []


    if group == "78win":
        sp2_codes = extract_78win_special_text_codes(raw_text, target_url)
        if sp2_codes:
            collected.extend(sp2_codes)
        return unique_keep_order(collected)

    if group == "f168":
        return unique_keep_order(extract_f168_codes(raw_text))

    if group == "f8bet":
        return unique_keep_order(extract_f8bet_angle_codes(raw_text))

    if group == "fly88":
        return []

    if group == "hi88":
        hc = extract_hi88_near_link_codes(raw_text, target_url)
        if hc:
            logger.warning(f"🎯 [HI88-LINK] {hc}")
            collected.extend(hc)

    mc = extract_marker_near_codes(raw_text, target_url)
    if mc:
        logger.warning(f"🎯 [MARKER] {len(mc)}: {mc}")
        collected.extend(mc)

    # QQ88/HI88 có thể phát nhiều mã trong cùng tin: một mã ở spoiler/marker
    # và mã khác ở caption/text thường. Vì vậy hai nhóm này vẫn phải quét
    # plain-text rồi merge; các nhóm khác giữ fast path chống nhận nhầm cũ.
    if not collected or group in {"qq88", "hi88"}:
        pc = extract_plain_text_codes(raw_text, target_url)
        if pc:
            logger.warning(f"🎯 [PLAIN-TEXT] {len(pc)}: {pc}")
            collected.extend(pc)

    if collected:
        merged = unique_keep_order(collected)
        logger.warning(f"🎯 [EXTRACT-MERGED] {len(merged)}: {merged}")
        return merged


    if group == "qq88" and "tangquaqq88.com" in raw_text.lower():
        cleaned = _URL_RE.sub("", raw_text)
        cleaned = _TME_RE.sub("", cleaned)
        rq = []
        for raw_code in extract_codes_by_regex(cleaned, "qq88"):
            # Mỗi candidate chỉ cần validate một lần; bản cũ gọi validate
            # hai lần (điều kiện và giá trị), gây thêm CPU trên fallback.
            result = validate_candidate(raw_code, target_url, source="regex")
            if result.get("valid"):
                rq.append(result.get("clean_code") or raw_code)
        if rq:
            logger.info(f"🎯 [QQ88-REGEX] {rq}")
            return list(dict.fromkeys(rq))

    return []


# ═══════════════════════════════════════════════════════════════
# SUBMIT CODE — BROWSER-ONLY
# ═══════════════════════════════════════════════════════════════
async def submit_code_safe(
    user: str, code: str, target_url: str, systems: dict, *, sync_expected: int = 1, batch_id: str = ""
):
    domain = normalize_domain(target_url)
    if not is_domain_enabled(domain):
        return {"success": False, "message": "Site disabled", "status": "SITE_DISABLED"}
    logger.info(f"🚀 [Browser] SUBMIT | {user} | {code} | {domain}")
    started = time.monotonic()
    try:
        adapter = _get_browser_adapter()
        result = await adapter.submit_for_target(
            user, code, target_url, systems, sync_expected=sync_expected, batch_id=batch_id
        )
        raw = dict(result.raw)
        raw.setdefault("success", result.success)
        raw.setdefault("message", result.message)
        if result.kind.value == "TECHNICAL_FAILURE":
            raw["_infra_failure"] = True
        raw.update({
            "route": "browser",
            "browser_kind": result.kind.value,
            "elapsed_seconds": result.elapsed_seconds or (time.monotonic() - started),
        })
        # PATCH_MARKER_2026-12-14-telethon-dc-diag-metric: ghi metric vô điều
        # kiện, kể cả raw thiếu latency_ms; raw gốc cho dashboard không đổi.
        _log_submit_metric(domain, user, code, raw, started, str(raw.get("route") or "browser"))
        if raw.get("success") and domain in {"hi88-freecode.pages.dev", "tangquaqq88.com"}:
            schedule_tracked_task(
                send_submit_success_notification(
                    domain=domain,
                    user=user,
                    code=code,
                    has_points=bool(raw.get("has_points", False)),
                    result_message=str(raw.get("message", "") or ""),
                ),
                bot_state.bg_tasks,
                name=f"submit-success-notify-{domain}-{user}-{code}",
            )
        # record_outcome() owns normal SUCCESS/FAILED/UNKNOWN rows. Browser
        # infrastructure failures return before that function, so explicitly
        # add those attempts here; otherwise accounts with no available tab
        # disappear from the live dashboard entirely.
        if raw.get("_infra_failure") or raw.get("failure_kind") or raw.get("status") == "PENDING_VERIFICATION":
            elapsed_ms = float(raw.get("elapsed_seconds") or (time.monotonic() - started)) * 1000.0
            dashboard_status = str(raw.get("status") or raw.get("failure_kind") or "INFRA_FAILURE")
            update_dashboard(
                domain=domain,
                account=user,
                code=code,
                status=dashboard_status,
                rtt_ms=elapsed_ms,
                raw_response=str(raw.get("message") or result.message or "browser infrastructure failure"),
                latency_ms=raw.get("latency_ms"),
            )
        return raw
    except Exception as exc:
        logger.error(f"❌ [Browser|{domain}] submit lỗi: {exc}")
        _log_submit_metric(
            domain, user, code,
            {"status": "INFRA_FAILURE", "route": "browser"},
            started, "browser",
        )
        return {
            "success": False,
            "message": str(exc),
            "route": "browser",
            "_infra_failure": True,
            "elapsed_seconds": time.monotonic() - started,
        }

async def submit_code_with_delay(
    user: str, code: str, target_url: str, systems: dict, *, sync_expected: int = 1, batch_id: str = ""
):
    domain = normalize_domain(target_url)
    timer = RequestTimer(request_id=f"submit:{domain}:{user}:{code}", kind="submit_request")

    ik = (domain, code.upper())
    if ik in bot_state._inflight_codes:
        timer.finish("duplicate")
        return {"success": False, "message": "In-flight duplicate"}
    bot_state._inflight_codes.add(ik)

    try:
        result = {"success": False, "message": "Not started"}
        submit_started = time.monotonic()
        # v4.7.7: copy context để mỗi lượt submit có bộ đếm chờ riêng (QQ88 chạy 2 tab song song).
        _waits = dict(_submit_wait_ctx.get() or {})
        _submit_wait_ctx.set(_waits)
        # PATCH_MARKER_2026-12-15-xx8-account-cooldown
        # Log 13-15/12: 67/67 lần XX8 chặn đều cách lượt trước của chính tài khoản đó <12s;
        # từ 12s trở lên là 0/53. Tài khoản được chọn TRƯỚC cổng token nên cùng một tài khoản
        # có thể ra hai lượt liền nhau. Chờ khoảng nghỉ theo tài khoản ở đây, trước semaphore
        # và token để không giữ chỗ của tài khoản khác trong lúc chờ.
        _t_acct = time.monotonic()
        await _account_cooldown.wait(domain, user, _account_min_interval(domain))
        _waits["account_wait_ms"] = (time.monotonic() - _t_acct) * 1000.0
        # Global cap bảo vệ CPU/RAM Edge; semaphore domain vẫn giữ cân bằng
        # giữa các site bên trong global budget.
        _t_slot = time.monotonic()
        async with get_domain_semaphore(domain):
            _waits["slot_wait_ms"] = (time.monotonic() - _t_slot) * 1000.0
            _t_rate = time.monotonic()
            async with timer.stage_async("rate_limit_wait"):
                await get_domain_rate_limiter(domain).acquire()
            _waits["rate_wait_ms"] = (time.monotonic() - _t_rate) * 1000.0
            _t_glob = time.monotonic()
            async with _get_submit_semaphore():
                _waits["global_slot_wait_ms"] = (time.monotonic() - _t_glob) * 1000.0
                try:
                    async with timer.stage_async("browser_submit"):
                        submit_timeout = max(5.0, float(getattr(Config, "SUBMIT_TIMEOUT_SECONDS", 45.0)))
                        if is_tampermonkey_bridge_domain(domain):
                            submit_timeout = max(
                                submit_timeout,
                                float(getattr(Config, "TAMPERMONKEY_BRIDGE_JOB_TIMEOUT_SECONDS", 110.0)) + 10.0,
                            )
                        result = await asyncio.wait_for(
                            submit_code_safe(
                                user, code, target_url, systems, sync_expected=sync_expected, batch_id=batch_id
                            ),
                            timeout=submit_timeout,
                        )
                except asyncio.TimeoutError:
                    result = {
                        "success": False,
                        "message": f"Timeout {submit_timeout:.0f}s",
                        "_infra_failure": True,
                    }
                    update_dashboard(
                        domain=domain,
                        account=user,
                        code=code,
                        status="INFRA_FAILURE",
                        rtt_ms=submit_timeout * 1000.0,
                        raw_response=result["message"],
                    )
                except Exception as e:
                    result = {"success": False, "message": str(e), "_infra_failure": True}
                    update_dashboard(
                        domain=domain,
                        account=user,
                        code=code,
                        status="INFRA_FAILURE",
                        rtt_ms=(time.monotonic() - submit_started) * 1000.0,
                        raw_response=str(e),
                    )

        # ✅ RTT FIX: không còn sleep nhân tạo sau submit.
        # Một sleep ở đây chạy SAU KHI domain semaphore đã được release — tức là
        # KHÔNG throttle được gì (task kế tiếp trên cùng domain đã có thể
        # acquire semaphore ngay lập tức), chỉ cộng thêm ~150ms vào MỌI lần
        # đo RTT một cách vô ích. Việc giới hạn tốc độ submit trên mỗi
        # domain đã được đảm nhiệm đầy đủ bởi get_domain_rate_limiter()
        # (token bucket, acquire ở đầu hàm) + get_domain_semaphore()
        # (giới hạn concurrency) — không cần thêm sleep thừa ở cuối.
        return result
    finally:
        timer.finish("done")
        bot_state._inflight_codes.discard(ik)




# ═══════════════════════════════════════════════════════════════
# ĐĂNG KÝ KÊNH/TÀI KHOẢN
# ═══════════════════════════════════════════════════════════════
def build_unique_account_targets():
    items, seen = [], set()
    for cid, cfg in sorted(Config.CHANNEL_CONFIG.items(), key=lambda x: x[1].get("priority", 999)):
        if not cfg.get("enabled", True):
            continue
        url = cfg["url"]
        d = normalize_domain(url)
        _pair_limit = max(1, int(getattr(Config, "MAX_ACTIVE_ACCOUNTS_PER_DOMAIN", 2) or 2))
        accs = [
            a for a in _configured_accounts_for_domain(d)
            if not _is_account_completely_done_today(d, str(a.get("username") or ""))
        ][:_pair_limit]
        if not accs:
            continue
        for a in sorted(accs, key=lambda x: x.get("priority", 999)):
            k = (d, a["username"])
            if k in seen:
                continue
            seen.add(k)
            if _is_account_completely_done_today(d, a["username"]):
                continue
            items.append({"chat_id": cid, "channel_name": cfg.get("name", ""), "target_url": url, "domain": d, "key": f"{d}|{a['username']}", "accounts": [a]})
    return items


async def init_channels_and_accounts():
    bot_state._site_code_seen.clear()
    targets = build_unique_account_targets()
    if not targets:
        logger.error("❌ No channels")
        return
    logger.info(
        "✅ %s target domain+tài khoản duy nhất đăng ký từ %s channel cấu hình",
        len(targets),
        len(Config.CHANNEL_CONFIG),
    )
    logger.info("🤖 BOT RUNNING (BROWSER-ONLY)")


# ═══════════════════════════════════════════════════════════════
# INIT SYSTEMS
# ═══════════════════════════════════════════════════════════════
async def init_systems():
    print_version_info()
    db = init_database(Config.DATABASE_PATH)
    hm, pm = init_monitoring()
    try:
        hm.set_high_memory_callback(_emergency_ram_cleanup)
    except Exception:
        pass
    get_shutdown_handler().setup(bot_state)
    start_history_writer()
    global _durable_inbox
    _durable_inbox = DurableInbox(
        getattr(Config, "TELEGRAM_INBOX_DB_PATH", "data/telegram_inbox.db"),
        lease_seconds=getattr(Config, "TELEGRAM_INBOX_LEASE_SECONDS", 300),
        # ✅ FIX retry-storm: giới hạn số lần thử + backoff tăng dần —
        # xem retry_or_fail() trong durable_inbox.py.
        max_attempts=getattr(Config, "MAX_INBOX_ATTEMPTS", 5),
        retry_base_delay=getattr(Config, "INBOX_RETRY_BASE_DELAY", 2.0),
        retry_max_delay=getattr(Config, "INBOX_RETRY_MAX_DELAY", 120.0),
    )
    recovery_mode = getattr(
        Config,
        "TELEGRAM_INBOX_RECOVERY_MODE",
        "at_least_once",
    )
    loop = asyncio.get_running_loop()
    if recovery_mode == "live_only":
        fresh_cutoff = datetime.now(timezone.utc) - timedelta(seconds=float(Config.CODE_MAX_AGE_SECONDS))
        archived = await loop.run_in_executor(
            _INBOX_STATE_EXECUTOR,
            lambda: _durable_inbox.archive_live_only(fresh_cutoff=fresh_cutoff),
        )
        logger.info("[Inbox] live-only: giữ lịch sử, không phát lại mục cũ %s", archived)
    else:
        reclaimed = await loop.run_in_executor(
            _INBOX_STATE_EXECUTOR,
            _durable_inbox.reclaim_stale,
        )
        if reclaimed:
            logger.warning("♻️ [Inbox] at-least-once: thu hồi %s row bị kẹt", reclaimed)
    logger.info("📥 [Inbox] recovery_mode=%s", recovery_mode)
    return {
        "db": db,
        "db_executor": _DB_EXECUTOR,
        "inbox": _durable_inbox,
        "performance_monitor": pm,
        "health_monitor": hm,
    }


def _emergency_ram_cleanup():
    try:
        gc.collect(0)
        if browser_engine is not None:
            try:
                # Thread-safe flag only; Playwright cleanup itself is performed
                # by browser_watchdog on the asyncio thread.
                browser_engine.request_browser_memory_cleanup()
            except Exception:
                pass
        logger.warning("🧹 [RAM] đã yêu cầu Edge dọn tab rảnh")
    except Exception:
        pass


async def verify_telegram_session():
    try:
        me = await client.get_me()
        dc = client.session.dc_id
        logger.info(f"✅ Session: @{me.username or me.id} | DC{dc}")
        return True
    except AuthKeyDuplicatedError:
        raise
    except Exception as e:
        logger.error(f"❌ session: {e}")
        return False


async def sync_telegram_dialogs() -> bool:
    """Load all dialogs so Telethon caches channel entities/access_hashes."""
    if not getattr(Config, "TELEGRAM_SYNC_DIALOGS", True):
        logger.info("⏭️ Skip Telegram dialog sync (TELEGRAM_SYNC_DIALOGS=false)")
        return True

    timeout = max(
        10.0,
        float(getattr(Config, "TELEGRAM_DIALOG_SYNC_TIMEOUT", 120.0)),
    )
    try:
        logger.info("📥 Syncing dialogs để kích hoạt update stream (limit=None)...")
        dialogs = await asyncio.wait_for(
            client.get_dialogs(limit=None),
            timeout=timeout,
        )
        dialog_ids = {
            int(get_peer_id(dialog.entity))
            for dialog in dialogs
            if getattr(dialog, "entity", None) is not None
            and getattr(dialog.entity, "id", None) is not None
        }
        configured = {int(chat_id) for chat_id in Config.CHANNEL_CONFIG}
        cached = len(configured & dialog_ids)
        logger.info(
            "✅ Telegram dialogs synced | total=%s configured_cached=%s/%s",
            len(dialogs),
            cached,
            len(configured),
        )
        missing = sorted(configured - dialog_ids)
        if missing:
            logger.warning(
                "⚠️ Dialog cache còn thiếu %s channel; thử resolve trực tiếp "
                "để làm nóng entity cache",
                len(missing),
            )
            sem = asyncio.Semaphore(8)

            async def resolve_missing(chat_id: int) -> bool:
                async with sem:
                    try:
                        entity = await asyncio.wait_for(
                            client.get_entity(chat_id),
                            timeout=float(
                                getattr(Config, "TELEGRAM_CHANNEL_TIMEOUT", 10.0)
                            ),
                        )
                        return getattr(entity, "id", None) is not None
                    except AuthKeyDuplicatedError:
                        raise
                    except Exception as exc:
                        logger.warning(
                            "⚠️ Không resolve được channel %s trong sync: %s",
                            chat_id,
                            exc,
                        )
                        return False

            resolved = await asyncio.gather(
                *(resolve_missing(chat_id) for chat_id in missing)
            )
            resolved_count = sum(bool(item) for item in resolved)
            logger.info(
                "✅ Direct entity resolve trong sync: %s/%s",
                resolved_count,
                len(missing),
            )

            if resolved_count < len(missing):
                logger.warning(
                    "⚠️ Dialog cache chưa đủ sau direct resolve; tiếp tục khởi động "
                    "để bước verify_channels kiểm tra quyền truy cập thực tế"
                )
        return True
    except Exception as exc:
        logger.error("❌ Telegram dialog sync lỗi: %s", exc)
        return False


# PATCH_MARKER_2026-12-15-channel-recovery-p0
def _recovery_env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _recovery_env_float(name: str, default: float) -> float:
    try:
        return float(str(os.getenv(name, "")).strip() or default)
    except ValueError:
        return default


async def _warm_telegram_entity_cache(timeout: float) -> bool:
    """Ép get_dialogs() để seed access_hash, kể cả khi TELEGRAM_SYNC_DIALOGS=false.

    Chỉ được gọi khi có kênh chưa resolve (session mới/entity cache rỗng), nên
    khởi động bình thường vẫn nhanh như cũ.
    """
    try:
        dialogs = await asyncio.wait_for(
            client.get_dialogs(limit=None), timeout=max(5.0, float(timeout))
        )
        logger.info("📥 [ChannelRecovery] get_dialogs xong | %s dialog", len(dialogs))
        return True
    except AuthKeyDuplicatedError:
        raise
    except Exception as exc:
        logger.warning(
            "⚠️ [ChannelRecovery] get_dialogs lỗi/timeout: %s: %r", type(exc).__name__, exc
        )
        return False


async def _resolve_channel_for_recovery(chat_id: int) -> bool:
    entity = await client.get_entity(chat_id)
    return getattr(entity, "id", None) is not None


def _on_channel_recovered(chat_id: int, cfg: dict) -> None:
    logger.warning(
        "🟢 [ChannelRecovery] kênh %s (%s) truy cập lại được — nhận tin từ bây giờ",
        chat_id, (cfg or {}).get("name", ""),
    )


async def verify_channels_and_get_ids(only=None):
    sem = asyncio.Semaphore(8)
    valid = {}

    async def chk(cid, cfg):
        async with sem:
            try:
                entity = await asyncio.wait_for(
                    client.get_entity(cid),
                    timeout=float(
                        getattr(Config, "TELEGRAM_CHANNEL_TIMEOUT", 10.0)
                    ),
                )
                logger.debug(
                    "✅ [Telegram channel] id=%s name=%s entity=%s",
                    cid,
                    cfg.get("name", ""),
                    getattr(entity, "title", None) or getattr(entity, "username", None) or type(entity).__name__,
                )
                return cid, cfg
            except AuthKeyDuplicatedError:
                raise
            except Exception as e:
                logger.error(
                    "❌ [Telegram channel INVALID/NO ACCESS] id=%s name=%s error=%s",
                    cid,
                    cfg.get("name", ""),
                    e,
                )
                return cid, None

    enabled_channels = [
        (c, cfg) for c, cfg in Config.CHANNEL_CONFIG.items() if cfg.get("enabled", True)
    ]
    if only is not None:  # PATCH_MARKER_2026-12-15-channel-recovery-p0: verify lại tập con
        _only = {int(c) for c in only}
        enabled_channels = [(c, cfg) for c, cfg in enabled_channels if int(c) in _only]
    res = await asyncio.gather(*[chk(c, cfg) for c, cfg in enabled_channels])
    for cid, cfg in res:
        if cfg is not None:
            valid[cid] = cfg
    logger.info(
        "📋 %s/%s enabled channels valid | handler will subscribe by numeric chat_id (not name)",
        len(valid),
        len(enabled_channels),
    )
    return valid


# ═══════════════════════════════════════════════════════════════
# OCR
# ═══════════════════════════════════════════════════════════════
def _strip_promo_label_lines(t: str) -> str:
    lines = t.split("\n")
    kept = []
    skip = False
    for ln in lines:
        s = ln.strip()
        if skip:
            skip = False
            continue
        if _PROMO_LABEL_INLINE_RE.match(s):
            continue
        if _PROMO_LABEL_ONLY_RE.match(s):
            skip = True
            continue
        kept.append(ln)
    return "\n".join(kept)


def _ocr_candidates_for_line(line: str, *, strict_xx88: bool = False) -> list[str]:
    """Return code-shaped candidates without concatenating banner text.

    OCR commonly returns lines such as ``CODE: ABC123`` or ``MÃ KHUYẾN MÃI
    ABC123``. Validating the whole line would either join label+code or allow
    a long banner to reach the validator. XX88 therefore validates each
    alphanumeric token independently; the normal path keeps the legacy
    line-oriented behavior for sites that may use special characters.
    """
    raw = (line or "").strip()
    if not raw:
        return []
    if not strict_xx88:
        return [raw]
    candidates = _ALNUM_TOKEN_RE.findall(raw)
    if not candidates and raw.isalnum():
        candidates = [raw]
    return list(dict.fromkeys(candidates))


def _is_xx88_ocr_banner_token(candidate: str) -> bool:
    """Reject known XX88 promo/banner words before generic code validation."""
    return str(candidate or "").strip().upper() in _XX88_OCR_BANNER_TOKENS


def _xx88_ocr_shape_ok(candidate: str) -> bool:
    """XX88 video OCR is deliberately stricter than spoiler/text parsing.

    Real XX88 video codes observed in the supplied logs are six alphanumeric
    characters. Restricting only the OCR path prevents banner words such as
    ``DANHMING`` from being submitted without changing normal/spoiler codes.
    """
    value = str(candidate or "").strip().upper()
    expected_len = max(4, int(getattr(Config, "XX88_OCR_CODE_LENGTH", 6)))
    return len(value) == expected_len and value.isalnum()


def _is_qq88_ocr_noise_token(candidate: str) -> bool:
    """Reject QQ88 game names and UI labels after OCR normalization.

    OCR may split labels (``Bet VND``) or join them (``BetVND``), so matching
    is performed on a compact uppercase representation before applying the
    regex. Also filters non-digit UI/banner words (SCARTER, ExtraBet) and
    uppercase banner+number strings (FREEGAME110). Scoped to QQ88 image OCR only.
    """
    raw = str(candidate or "").strip()
    compact = re.sub(r"[^A-Z0-9]", "", raw.upper())
    if not compact or _QQ88_OCR_NOISE_RE.search(compact):
        return True
    has_digit = any(ch.isdigit() for ch in compact)
    has_lower = any(ch.islower() for ch in raw)
    has_upper = any(ch.isupper() for ch in raw)
    if not has_digit and (not has_lower or not has_upper):
        return True
    if not has_digit and _QQ88_CAMEL_WORD_RE.fullmatch(re.sub(r"[^A-Za-z]", "", raw)):
        return True
    if not has_lower and _QQ88_BANNER_NUM_RE.fullmatch(compact):
        return True
    return False


def _qq88_ocr_priority_key(code: str) -> tuple[int, int]:
    """Ưu tiên chuỗi giống mã QQ88 thật (chữ thường + chữ hoa + số, 10-12 ký tự) lên đầu."""
    raw = str(code or "").strip()
    has_lower = any(ch.islower() for ch in raw)
    has_upper = any(ch.isupper() for ch in raw)
    has_digit = any(ch.isdigit() for ch in raw)
    tier = 0 if (has_lower and has_upper and has_digit) else (1 if has_digit else 2)
    len_penalty = 0 if 10 <= len(raw) <= 12 else abs(len(raw) - 11) + 1
    return (tier, len_penalty)


async def process_image_from_telegram(event, channel_config, systems):
    if not _is_ocr_allowed_channel(getattr(event, "chat_id", None)):
        logger.info("⏭️ [OCR] Bỏ qua: channel không nằm trong OCR_ALLOWED_CHANNEL_IDS")
        return {"success": False, "codes": [], "message": "OCR channel not allowed", "text": ""}
    if getattr(Config, "PAUSE_OCR_ON_HIGH_CPU", True):
        try:
            import monitoring as mon

            while True:
                hm = getattr(mon, "_health_monitor", None)
                if not hm or not getattr(hm, "pause_ocr", False):
                    break
                # PATCH 2026-12-06: trước đây chờ vô hạn; nay bỏ khi tin quá tuổi mã.
                _lg_stale, _lg_age = is_stale(
                    telegram_message_time(event.message),
                    float(getattr(Config, "CODE_MAX_AGE_SECONDS", 120.0)),
                )
                if _lg_stale:
                    logger.warning("⏭️ [OCR] Tin %s quá tuổi %.0fs khi chờ tài nguyên (legacy)", event.message.id, float(_lg_age or 0.0))
                    return {"success": False, "codes": [], "message": "OCR wait stale", "text": ""}
                await asyncio.sleep(0.5)
        except Exception:
            pass
    async with _get_ocr_semaphore():
        return await _process_image_inner(event, channel_config, systems)


async def _process_image_inner(event, channel_config, systems):
    target_url = channel_config.get("url", "")
    req_t = get_current_timer()
    image_started = time.perf_counter()
    ocr_started = None
    size_bytes = None
    dl = None
    img_path = None
    ocr_cache_status = "not_checked"
    telegram_media_id = None

    try:
        logger.info("📸 [OCR] processing")
        tmp = tempfile.mkdtemp(prefix="ocr_")
        try:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            report_download_started()
            try:
                if req_t:
                    async with req_t.stage_async("telegram_download"):
                        dl = await _media_download_manager.download(event, tmp)
                else:
                    dl = await _media_download_manager.download(event, tmp)
            finally:
                report_download_finished()

            img_path = dl.path
            size_bytes = dl.size_bytes

            if dl.dedup_hit:
                return {"success": False, "codes": [], "message": "dedup", "text": ""}
            if not img_path:
                return {"success": False, "codes": [], "message": "download fail", "text": ""}

            orig_ext = Path(img_path).suffix or ".jpg"
            uniq = Path(tmp) / f"ocr_{ts}{orig_ext}"
            Path(img_path).rename(uniq)
            img_path = str(uniq)

            loop = asyncio.get_running_loop()
            # RapidOCR/ONNXRuntime có thể mất 1–3 giây khi khởi tạo lần đầu.
            # Không gọi đồng bộ trên event loop vì sẽ làm trễ Telegram updates.
            ext = await loop.run_in_executor(_OCR_EXECUTOR, get_image_extractor)
            if ext is None:
                return {"success": False, "codes": [], "message": "OCR not init", "text": ""}

            crop = channel_config.get("ocr_crop")
            ocr_crops = channel_config.get("ocr_crops") or ([crop] if crop else [None])
            is_video = orig_ext.lower() in VIDEO_FORMATS
            telegram_media_id = _telegram_media_id(event)
            cache_key = await loop.run_in_executor(
                _MEDIA_EXECUTOR,
                _ocr_file_cache_key,
                img_path,
                target_url,
                ocr_crops,
                is_video,
                bool((channel_config or {}).get("ocr_single_code_mode", False)),
                telegram_media_id,
            )
            cached_result = _ocr_cache_get(cache_key)
            if cached_result is not None:
                ocr_cache_status = "hit"
                logger.info(
                    "⚡ [OCR] cache HIT media_id=%s file=%s",
                    telegram_media_id or "file-hash-fallback",
                    Path(img_path).name,
                )
                return cached_result
            ocr_cache_status = "miss"
            logger.debug(
                "🧊 [OCR] cache MISS media_id=%s file=%s",
                telegram_media_id or "file-hash-fallback",
                Path(img_path).name,
            )

            fs_fallback = []
            if is_video:
                fs = channel_config.get("ocr_frame_seconds")
                # Nhiều mốc giây = thứ tự ưu tiên, KHÔNG phải OCR đồng thời:
                # chỉ lấy 1 frame ở mốc đầu; các mốc sau chỉ dùng khi mốc đầu
                # không ra code hợp lệ (mỗi lần vẫn chỉ 1 frame).
                if fs and len(fs) > 1:
                    fs_fallback = list(fs[1:])
                    fs = [fs[0]]

                def _frames():
                    return extract_frames_from_video(
                        img_path,
                        tmp,
                        max_frames=max(2, int(getattr(Config, "VIDEO_OCR_MAX_FRAMES", 3))),
                        # Luôn giữ frame video đầy đủ. Crop ở bước OCR bên dưới
                        # để có thể fallback sang vùng rộng/full-frame khi layout
                        # XX88 thay đổi. Crop ngay lúc trích frame từng làm mất
                        # toàn bộ chữ nếu tọa độ cũ không còn đúng.
                        crop_box=None,
                        frame_seconds=fs,
                    )

                if req_t:
                    async with req_t.stage_async("video_frame_extraction"):
                        frame_paths = await loop.run_in_executor(_MEDIA_EXECUTOR, _frames)
                else:
                    frame_paths = await loop.run_in_executor(_MEDIA_EXECUTOR, _frames)

                if not frame_paths and not fs_fallback:
                    return {"success": False, "codes": [], "message": "no frames", "text": ""}
                targets = frame_paths
            else:
                targets = [img_path]

            group = get_filter_group_name(target_url)
            is_xx88 = normalize_domain(target_url) == "xx88code.com"
            is_qq88 = normalize_domain(target_url) == "tangquaqq88.com"
            is_fly88 = normalize_domain(target_url) == "fly88code.com"
            single_code_mode = bool((channel_config or {}).get("ocr_single_code_mode", False))
            require_consensus = bool((channel_config or {}).get("ocr_require_consensus", True))

            def valid_codes_in_text(text: str) -> list[str]:
                """Return plausible codes for OCR frame quality/early-exit checks."""
                if is_fly88:
                    return _extract_fly88_9char_ocr_codes(text)
                found: list[str] = []
                found_upper: set[str] = set()
                for line in (text or "").splitlines():
                    line = _strip_promo_label_lines(line).strip()
                    if len(line) < 4:
                        continue
                    for candidate in _ocr_candidates_for_line(line, strict_xx88=is_xx88):
                        c = CodeValidator.clean_code(candidate)
                        if not c or (is_xx88 and _is_xx88_ocr_banner_token(c)):
                            continue
                        if is_xx88 and not _xx88_ocr_shape_ok(c):
                            continue
                        if is_qq88 and _is_qq88_ocr_noise_token(c):
                            continue
                        if group == "multi_site_strict":
                            c = c.upper()
                        try:
                            valid = CodeValidator.validate_code(c, target_url=target_url, source="image_ocr")
                        except TypeError:
                            valid = CodeValidator.validate_code(c, target_url)
                        upper_c = c.upper()
                        if valid.get("valid") and upper_c not in found_upper:
                            found_upper.add(upper_c)
                            found.append(c)
                return found

            def text_has_valid_code(text: str) -> bool:
                found = valid_codes_in_text(text)
                if is_xx88:
                    minimum = max(1, int(getattr(Config, "XX88_OCR_MIN_CODES_PER_FRAME", 2)))
                    return len(found) >= minimum
                return bool(found)

            async def run_ocr(paths, already_cropped, stop_early=False):
                crop_boxes = [None] if already_cropped else ocr_crops
                async def one(index, path, crop_box):
                    result = await loop.run_in_executor(
                        _OCR_EXECUTOR, ext.extract_code_from_image, path, "eng", crop_box
                    )
                    return index, result.strip() if isinstance(result, str) else ""

                # Không tạo task cho toàn bộ frame×crop cùng lúc. Khi có burst
                # media, danh sách task lớn sẽ đẩy inference dư thừa vào
                # ThreadPoolExecutor; cancel() sau early-exit không dừng được
                # inference đã bắt đầu trong ONNXRuntime. Giữ cửa sổ bằng số
                # worker OCR để task mới chỉ được nạp khi có slot rảnh.
                jobs = [
                    (index, path, crop_box)
                    for index, (path, crop_box) in enumerate(
                        ( (path, crop_box) for path in paths for crop_box in crop_boxes )
                    )
                ]
                window = max(1, int(getattr(Config, "MAX_CONCURRENT_OCR", 2)))
                active = set()
                next_job = 0

                def schedule_next() -> None:
                    nonlocal next_job
                    while next_job < len(jobs) and len(active) < window:
                        active.add(asyncio.create_task(one(*jobs[next_job])))
                        next_job += 1

                results = []
                schedule_next()
                try:
                    while active:
                        done, active = await asyncio.wait(
                            active, return_when=asyncio.FIRST_COMPLETED
                        )
                        early_exit = False
                        for completed in done:
                            try:
                                index, result = await completed
                            except Exception:
                                continue
                            if result:
                                results.append((index, result))
                            if stop_early and result and text_has_valid_code(result):
                                logger.info(
                                    "⚡ [OCR-EarlyExit] Tìm thấy code hợp lệ, "
                                    "hủy các tác vụ OCR còn lại"
                                )
                                early_exit = True
                                break
                        if early_exit:
                            for task in active:
                                task.cancel()
                            await asyncio.gather(*active, return_exceptions=True)
                            active.clear()
                            break
                        schedule_next()
                finally:
                    if active:
                        for task in active:
                            task.cancel()
                        await asyncio.gather(*active, return_exceptions=True)
                return [text for _, text in sorted(results)]

            use_fast = (
                bool(getattr(Config, "OCR_FAST_PATH", True))
                and bool((channel_config or {}).get("ocr_single_code_mode", False))
                and len(targets) > 1
                and len(ocr_crops) == 1
            )

            ocr_started = time.perf_counter()
            if use_fast:
                min_chars = max(1, int(getattr(Config, "OCR_FAST_MIN_CHARS", 8)))
                crop_for_ocr = crop

                _, text = await ext.extract_first_valid_code(
                    targets,
                    crop_box=crop_for_ocr,
                    already_cropped=False,
                    is_valid_fn=lambda value: len((value or "").replace("\n", "")) >= min_chars,
                )

                per_frame = [text] if text else []
            else:
                if req_t:
                    async with req_t.stage_async("ocr"):
                        per_frame = await run_ocr(
                            targets,
                            False,
                            stop_early=(not require_consensus or single_code_mode),
                        )
                else:
                    per_frame = await run_ocr(
                        targets,
                        False,
                        stop_early=(not require_consensus or single_code_mode),
                    )

            if is_video and fs_fallback and not any(text_has_valid_code(t) for t in per_frame):
                for fallback_sec in fs_fallback:
                    logger.info(
                        "↩️ [OCR] Frame giây %s không có code — thử giây %s (mỗi lần 1 frame)",
                        fs[0], fallback_sec,
                    )

                    def _frames_fallback(sec=fallback_sec):
                        return extract_frames_from_video(
                            img_path,
                            tmp,
                            max_frames=1,
                            # Giữ full frame cho fallback giống fast path.
                            crop_box=None,
                            frame_seconds=[sec],
                        )

                    fallback_paths = await loop.run_in_executor(_MEDIA_EXECUTOR, _frames_fallback)
                    if not fallback_paths:
                        continue
                    per_frame = await run_ocr(
                        fallback_paths,
                        False,
                        stop_early=(not require_consensus or single_code_mode),
                    )
                    if any(text_has_valid_code(t) for t in per_frame):
                        break

            extracted = "\n".join(per_frame)

            if not extracted:
                # Giữ đúng 1 ảnh debug mới nhất khi XX88 OCR không thấy chữ.
                # File bị ghi đè ở lần sau nên không làm phình ổ đĩa.
                if is_xx88 and bool((channel_config or {}).get("ocr_debug_save_failed_frame", False)):
                    try:
                        debug_dir = Path("data") / "ocr_debug"
                        debug_dir.mkdir(parents=True, exist_ok=True)
                        debug_src = None
                        if is_video:
                            # targets luôn là full-frame sau fix ở trên.
                            debug_src = next((Path(x) for x in targets if Path(x).exists()), None)
                        elif Path(img_path).exists():
                            debug_src = Path(img_path)
                        if debug_src is not None:
                            debug_dst = debug_dir / "xx88_last_no_text.jpg"
                            import shutil as _shutil
                            _shutil.copy2(debug_src, debug_dst)
                            logger.warning("🧪 [OCR|XX88] đã lưu frame debug: %s", debug_dst)
                    except Exception as exc:
                        logger.debug("⚠️ [OCR|XX88] không lưu được frame debug: %s", exc)
                return {"success": False, "codes": [], "message": "no text", "text": ""}

            logger.info(f"✅ [OCR] {len(extracted)} chars")

            codes = []

            if is_fly88:
                fly_seen: set[str] = set()
                for ft in per_frame:
                    for fc in _extract_fly88_9char_ocr_codes(ft):
                        if fc not in fly_seen:
                            fly_seen.add(fc)
                            codes.append({"code": fc, "raw": fc, "confidence": 0.95})
                            logger.info(f"✅ [OCR|FLY88] {fc}")

            if not codes and not is_fly88:
                use_cons = (
                    len(per_frame) >= 2
                    and bool((channel_config or {}).get("ocr_require_consensus", True))
                )
                seen_idx = {}
                sample = {}
                for i, ft in enumerate(per_frame):
                    ft = _strip_promo_label_lines(ft)
                    for ln in ft.split("\n"):
                        ln = ln.strip()
                        if len(ln) < 4:
                            continue
                        for candidate in _ocr_candidates_for_line(ln, strict_xx88=is_xx88):
                            c = CodeValidator.clean_code(candidate)
                            if not c or len(c) < 4:
                                continue
                            if is_xx88 and _is_xx88_ocr_banner_token(c):
                                logger.debug("⏭️ [OCR|XX88] bỏ token banner/promo: %s", c)
                                continue
                            if is_xx88 and not _xx88_ocr_shape_ok(c):
                                logger.debug("⏭️ [OCR|XX88] bỏ token sai độ dài/hình dạng: %s", c)
                                continue
                            if is_qq88 and _is_qq88_ocr_noise_token(c):
                                logger.debug("⏭️ [OCR|QQ88] bỏ tên game/nhãn giao diện: %s", c)
                                continue
                            if group == "multi_site_strict":
                                c = c.upper()
                            try:
                                v = CodeValidator.validate_code(c, target_url=target_url, source="image_ocr")
                            except TypeError:
                                v = CodeValidator.validate_code(c, target_url)
                            if not v["valid"]:
                                continue
                            k = c.upper()
                            seen_idx.setdefault(k, set()).add(i)
                            sample.setdefault(k, (c, ln))
                for k, idxs in seen_idx.items():
                    c, ln = sample[k]
                    n = len(idxs)
                    if use_cons and n < 2:
                        continue
                    codes.append({"code": c, "raw": ln, "confidence": 0.9 if n < 2 else 0.97})
                    logger.info(f"✅ [OCR] {c}")

            single = (channel_config or {}).get("ocr_single_code_mode", False)
            if single and len(codes) > 1:
                codes = [codes[0]]

            if is_xx88 and codes:
                minimum = max(1, int(getattr(Config, "XX88_OCR_MIN_CODES_PER_FRAME", 2)))
                if len(codes) < minimum:
                    logger.warning(
                        "⏭️ [OCR|XX88] chỉ có %s candidate hợp lệ (<%s) — bỏ batch độ tin cậy thấp: %s",
                        len(codes), minimum, [item.get("code") for item in codes],
                    )
                    codes = []

            if codes:
                if is_qq88 and len(codes) > 1:
                    codes.sort(key=lambda item: _qq88_ocr_priority_key(item.get("code", "")))
                max_ocr = int(
                    (channel_config or {}).get(
                        "max_ocr_codes_per_batch",
                        getattr(Config, "MAX_OCR_CODES_PER_BATCH", 4),
                    )
                )
                if len(codes) > max_ocr:
                    codes = codes[:max_ocr]
                if not codes:
                    return {"success": False, "codes": [], "message": "too many", "text": extracted}
                result = {"success": True, "codes": codes, "message": f"{len(codes)} codes", "text": extracted}
                _ocr_cache_put(cache_key, result)
                return result
            result = {"success": False, "codes": [], "message": "no valid", "text": extracted}
            _ocr_cache_put(cache_key, result)
            return result
        finally:
            total_elapsed_ms = (time.perf_counter() - image_started) * 1000.0
            ocr_elapsed_ms = (
                (time.perf_counter() - ocr_started) * 1000.0
                if ocr_started is not None
                else None
            )
            logger.info(
                "⏱️ [OCR-TIMING] image=%s domain=%s total_ms=%.1f ocr_ms=%s "
                "download_ms=%s frames=%s size_bytes=%s cache_status=%s media_id=%s",
                Path(img_path).name if img_path else "(download-failed)",
                normalize_domain(target_url),
                total_elapsed_ms,
                f"{ocr_elapsed_ms:.1f}" if ocr_elapsed_ms is not None else "n/a",
                f"{getattr(dl, 'elapsed_ms', 0.0):.1f}" if dl is not None else "n/a",
                len(locals().get("targets", []) or []),
                size_bytes if size_bytes is not None else "n/a",
                ocr_cache_status,
                telegram_media_id or "none",
            )
            if req_t:
                req_t.emit("media_complete", media=True, file_size_bytes=size_bytes, media_extension=Path(img_path).suffix.lower() if img_path else None, download_elapsed_ms=getattr(dl, "elapsed_ms", None), download_bytes_per_sec=getattr(dl, "bytes_per_sec", None), download_attempts=getattr(dl, "attempts", None), download_dedup_hit=getattr(dl, "dedup_hit", None))
            try:
                shutil.rmtree(tmp)
            except Exception:
                pass
    except Exception as e:
        logger.error(f"❌ [OCR] {e}\n{traceback.format_exc()}")
        return {"success": False, "codes": [], "message": f"OCR error: {e}", "text": ""}





async def submit_codes_from_image(
    user, codes_data, target_url, channel_config, systems, inbox_id=None, claim_token=None,
    *, incremental: bool = False, msg_ts=None,
):
    domain = normalize_domain(target_url)
    if not is_domain_enabled(domain):
        return
    _ocr_accs = _domain_accounts.get(domain) or _configured_accounts_for_domain(domain)
    if _ocr_accs and not await asyncio.get_running_loop().run_in_executor(
        _DB_EXECUTOR, _domain_has_unused_account, domain, _ocr_accs, "ocr"
    ):
        logger.info("🔒 [%s] Đã khóa OCR đến 00:00 (hết lượt OCR mọi tài khoản) — bỏ đẩy mã OCR mới", domain)
        if inbox_id and _durable_inbox is not None and not incremental:
            await asyncio.get_running_loop().run_in_executor(
                _INBOX_STATE_EXECUTOR, _durable_inbox.mark_ignored, int(inbox_id), "quota_exhausted_skip_ocr", claim_token
            )
        return
    codes = unique_keep_order([item.get("code", "") for item in codes_data or []])
    db = systems.get("db") if systems else None
    if db is not None and codes:
        unused = await asyncio.get_running_loop().run_in_executor(_DB_EXECUTOR, db.unused_codes, domain, codes)
        codes = [code for code in codes if code.upper() in unused]
    codes = _filter_recent_domain_codes(domain, codes)
    if msg_ts is None and inbox_id and _durable_inbox is not None:
        row = await asyncio.get_running_loop().run_in_executor(_INBOX_STATE_EXECUTOR, _durable_inbox.get, int(inbox_id))
        msg_ts = (row or {}).get("message_date")
    _ocr_batch_tag = f"inbox:{inbox_id}" if inbox_id else f"msg:{uuid4().hex[:10]}"
    items = [{"code": code, "domain": domain, "target_url": target_url,
              "source": "image_ocr", "source_kind": "ocr",
              "channel_name": channel_config.get("name", ""),
              "inbox_id": inbox_id, "claim_token": claim_token,
              "dispatch_batch": _ocr_batch_tag,
              "msg_ts": msg_ts, "fanout_index": 0,
              "fanout": False,
              "sync_expected": _message_wave_sync_expected(domain, len(codes), idx)}
             for idx, code in enumerate(codes)]
    if inbox_id and _durable_inbox is not None:
        if not items:
            if not incremental:
                await asyncio.get_running_loop().run_in_executor(
                    _INBOX_STATE_EXECUTOR, _durable_inbox.mark_ignored, int(inbox_id), "ocr_no_code", claim_token)
            return
        ids = await asyncio.get_running_loop().run_in_executor(
            _INBOX_STATE_EXECUTOR, _durable_inbox.create_work_items, int(inbox_id), items, claim_token,
            incremental)
        items = [{**item, "work_item_id": item_id} for item, item_id in zip(items, ids) if item_id]
    queued = 0
    deferred = 0
    for item in items:
        if await _enqueue_domain_item(item):
            queued += 1
        else:
            deferred += 1
    logger.info(
        "📥 [IMG] %s code | %s lượt account → %s queued, %s deferred | %s",
        len(codes), len(items), queued, deferred, domain,
    )


def _is_video_ocr_message(message) -> bool:
    document, _ = extract_rich_message_media(message)
    if document is None:
        return False
    mime = str(getattr(document, "mime_type", "") or "").lower()
    if mime.startswith("video/") or mime == "image/gif":
        return True
    return any(
        isinstance(attr, DocumentAttributeVideo)
        for attr in (getattr(document, "attributes", None) or ())
    )


def _has_downloadable_media(message) -> bool:
    """Chỉ coi photo hoặc document (kể cả trong RichMessage) là media OCR thật; bỏ qua link preview/poll."""
    doc, photo = extract_rich_message_media(message)
    return doc is not None or photo is not None


# QQ88 photo-only policy: only the two explicitly configured channels use it.
_QQ88_LINK_TOKEN_RE = re.compile(
    r"(?<![\w@./-])(?:https?://[^\s<>\"'“”‘’]+|"
    r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}"
    r"(?::[0-9]+)?(?:[/?#][^\s<>\"'“”‘’]*)?)",
    re.IGNORECASE,
)


def _is_qq88_reward_url(value: str) -> bool:
    token = str(value or "").strip().rstrip(".,;:!?)]}…")
    if not token:
        return False
    try:
        parsed = urlparse(token if "://" in token else "https://" + token)
        return (
            parsed.scheme.lower() in {"http", "https"}
            and parsed.username is None
            and parsed.password is None
            and (parsed.hostname or "").lower().rstrip(".")
            in {"tangquaqq88.com", "www.tangquaqq88.com"}
        )
    except ValueError:
        return False


def _has_qq88_reward_link(message, raw_text: str = "") -> bool:
    # Supports a visible link/domain in text/caption and Telegram hidden text URLs.
    for entity in getattr(message, "entities", None) or ():
        if _is_qq88_reward_url(getattr(entity, "url", "")):
            return True
    # Telegram URL buttons are also explicit links in the post.
    for row in getattr(getattr(message, "reply_markup", None), "rows", None) or ():
        for button in getattr(row, "buttons", None) or ():
            if _is_qq88_reward_url(getattr(button, "url", "")):
                return True
    text = raw_text or ""
    return any(_is_qq88_reward_url(match.group()) for match in _QQ88_LINK_TOKEN_RE.finditer(text))


def _qq88_has_still_image(message) -> bool:
    doc, photo = extract_rich_message_media(message)
    if _is_video_ocr_message(message):
        return False
    if photo is not None:
        return True
    mime = str(getattr(doc, "mime_type", "") or "").lower()
    return mime in {"image/jpeg", "image/jpg", "image/png", "image/webp", "image/bmp", "image/tiff"}


def _should_use_streaming_ocr(event, cfg: dict) -> bool:
    if _streaming_ocr_service is None:
        return False
    # Toàn bộ luồng OCR video LUÔN chạy streaming x2 + bắn ngay (không chờ tải 100%)
    if _is_video_ocr_message(getattr(event, "message", None)):
        return True
    if not bool(getattr(Config, "OCR_STREAMING_ENABLED", True)):
        return False
    domain = normalize_domain(cfg.get("url", "") or cfg.get("domain", ""))
    allowed = set(getattr(Config, "OCR_STREAMING_DOMAINS", ()))
    if allowed and domain not in allowed:
        return False
    return not bool(getattr(Config, "OCR_STREAMING_VIDEO_ONLY", True))


async def _wait_for_streaming_ocr_capacity(event) -> bool:
    """Honor the same CPU/RAM pause gate used by the legacy OCR path."""
    if not bool(getattr(Config, "PAUSE_OCR_ON_HIGH_CPU", True)):
        return True
    try:
        import monitoring as mon

        reported = False
        while bot_state.is_running:
            monitor = getattr(mon, "_health_monitor", None)
            if monitor is None or not getattr(monitor, "pause_ocr", False):
                return True
            stale, age = is_stale(
                telegram_message_time(event.message),
                float(getattr(Config, "CODE_MAX_AGE_SECONDS", 120.0)),
            )
            if stale:
                logger.warning("⏭️ [OCR] Tin %s đã quá tuổi %.0fs trong lúc chờ tài nguyên", event.message.id, age)
                return False
            if not reported:
                logger.warning("⏸️ [OCR] Tin %s đang chờ tài nguyên (%s)", event.message.id, monitor.pause_reason)
                reported = True
            await asyncio.sleep(0.5)
    except Exception:
        return True
    return False


def _dispatch_streaming_ocr_codes(
    domain: str,
    codes: list[str],
    channel_name: str,
    *,
    tg_age_s: float = 0.0,
    source: str = "ocr_video",
    job=None,
) -> int:
    """Bridge live OCR hits into the existing durable/domain dispatch path."""
    context = getattr(job, "context", None) if job is not None else None
    if not isinstance(context, dict) or context.get("dispatch_closed"):
        return 0
    _dom_live = normalize_domain(domain)
    _ocr_live_accs = _domain_accounts.get(_dom_live) or _configured_accounts_for_domain(_dom_live)
    if _ocr_live_accs and all(
        _is_account_done_today(_dom_live, str(a.get("username") or ""), source_kind="ocr")
        for a in _ocr_live_accs
        if a.get("username")
    ):
        logger.info("🔒 [%s] OCR đã khóa đến 00:00 — dừng phát thêm mã OCR đang quét", _dom_live)
        return 0
    accepted = unique_keep_order([str(code).strip() for code in codes if str(code).strip()])
    seen = context.setdefault("dispatch_codes", set())
    accepted = [code for code in accepted if code.upper() not in seen]
    if not accepted:
        return 0
    seen.update(code.upper() for code in accepted)

    event = context["event"]
    cfg = context["cfg"]
    systems = context["systems"]
    account = context.get("account")
    context["dispatch_started"] = True
    task = asyncio.create_task(
        submit_codes_from_image(
            account,
            [{"code": code, "raw": code, "confidence": 1.0} for code in accepted],
            cfg["url"],
            cfg,
            systems,
            getattr(event, "inbox_id", None),
            getattr(event, "claim_token", None),
            incremental=True,
            msg_ts=context.get("msg_ts"),
        ),
        name=f"ocr-live-dispatch-{getattr(getattr(event, 'message', None), 'id', 'media')}",
    )
    context.setdefault("dispatch_tasks", []).append(task)
    logger.info(
        "⚡ [OCR-STREAM] phát ngay %s | channel=%s age=%.1fs source=%s",
        ",".join(accepted), channel_name, float(tg_age_s or 0.0), source,
    )
    return len(accepted)


async def _start_streaming_ocr_service() -> None:
    global _streaming_ocr_service
    if _streaming_ocr_service is not None:
        return
    service = MediaOCRService(
        client,
        build_ocr_settings(Config),
        _dispatch_streaming_ocr_codes,
        logger,
    )
    try:
        await service.start()
    except Exception:
        await service.stop()
        raise
    _streaming_ocr_service = service
    logger.info(
        "🚀 OCR streaming ready | domains=%s | video_only=%s",
        sorted(getattr(Config, "OCR_STREAMING_DOMAINS", ())) or "all",
        bool(getattr(Config, "OCR_STREAMING_VIDEO_ONLY", True)),
    )


async def _stop_streaming_ocr_service() -> None:
    global _streaming_ocr_service
    service = _streaming_ocr_service
    _streaming_ocr_service = None
    if service is not None:
        await service.stop()


async def _retry_ocr_inbox_event(event, reason: str, delay_seconds: float = 2.0) -> None:
    inbox_id = getattr(event, "inbox_id", None)
    if inbox_id and _durable_inbox is not None:
        # Video OCR quá 35s mà vẫn lỗi tải (đặc biệt DC1) thì dừng retry ngay để không lặp 3 kênh mirror tới 111s!
        ocr_max_retry_age = min(35.0, float(Config.CODE_MAX_AGE_SECONDS))
        if is_stale(telegram_message_time(event.message), ocr_max_retry_age)[0]:
            await _ignore_inbox_event(event, "ocr_retry_stale")
            return
        await asyncio.get_running_loop().run_in_executor(
            _INBOX_STATE_EXECUTOR,
            _durable_inbox.retry_or_fail,
            int(inbox_id),
            reason,
            delay_seconds,
            getattr(event, "claim_token", None),
        )


# ═══════════════════════════════════════════════════════════════
# MESSAGE PROCESSING
# ═══════════════════════════════════════════════════════════════
async def _enqueue_ocr_media_job(event, cfg, systems, account: str | None) -> bool:
    """Đẩy media sang queue riêng để message worker được giải phóng sớm."""
    domain = normalize_domain(cfg["url"])
    if not is_domain_enabled(domain):
        await _ignore_inbox_event(event, "domain_disabled")
        return False
    _ocr_accounts = _domain_accounts.get(domain) or _configured_accounts_for_domain(domain)
    if _ocr_accounts and not await asyncio.get_running_loop().run_in_executor(
        _DB_EXECUTOR, _domain_has_unused_account, domain, _ocr_accounts, "ocr"
    ):
        logger.info("⏭️ [%s] bỏ qua tải/OCR media: tất cả tài khoản đã hết quota hôm nay (QUOTA_EXHAUSTED)", domain)
        await _ignore_inbox_event(event, "quota_exhausted_skip_ocr")
        return False
    queue = _ocr_media_queues.get(domain)
    if queue is None:
        queue = asyncio.Queue(maxsize=max(1, Config.OCR_MEDIA_QUEUE_MAXSIZE))
        _ocr_media_queues[domain] = queue
        # PATCH 2026-12-13: LLwin đăng cùng lúc 4 video ở 4 kênh; 1 worker/domain xử lý nối tiếp nên
        # video thứ 2 bắt đầu sau 47s. Cho phép vài worker cùng đọc một hàng đợi domain.
        _n_media_workers = max(1, int(getattr(Config, "OCR_MEDIA_WORKERS_PER_DOMAIN", 2) or 1))
        for _wi in range(_n_media_workers):
            _ocr_media_workers.append(
                asyncio.create_task(
                    ocr_media_worker(domain, queue),
                    name=f"ocr-media-{domain}" if _n_media_workers == 1 else f"ocr-media-{domain}-{_wi + 1}",
                )
            )
    inbox_id = getattr(event, "inbox_id", None)
    claim_token = getattr(event, "claim_token", None)
    if inbox_id and _durable_inbox is not None:
        await asyncio.get_running_loop().run_in_executor(
            _INBOX_STATE_EXECUTOR,
            _durable_inbox.set_remaining,
            int(inbox_id),
            1,
            claim_token,
        )
    try:
        queue.put_nowait((event, cfg, systems, account))
        logger.info(
            "📥 [OCR-QUEUE] domain=%s chat=%s message=%s q=%s/%s",
            domain,
            getattr(event, "chat_id", "?"),
            getattr(getattr(event, "message", None), "id", "?"),
            queue.qsize(),
            queue.maxsize,
        )
        return True
    except asyncio.QueueFull:
        if inbox_id and _durable_inbox is not None:
            await asyncio.get_running_loop().run_in_executor(
                _INBOX_STATE_EXECUTOR,
                _durable_inbox.retry_or_fail,
                int(inbox_id),
                "ocr_media_queue_full",
                2.0,
                claim_token,
            )
        logger.warning("⚠️ [OCR-QUEUE] đầy — giữ row=%s trong durable inbox để retry", inbox_id)
        return False


async def ocr_media_worker(domain: str, queue: asyncio.Queue):
    logger.info("👷 OCR/media worker %s ready", domain)
    while True:
        job = None
        try:
            job = await queue.get()
            event, cfg, systems, account = job
            try:
                # PATCH 2026-12-06: job nằm trong hàng đợi quá CODE_MAX_AGE_SECONDS thì mã đã chết —
                # bỏ ngay, không tải/OCR, để worker domain không bị kẹt sau job cũ.
                _q_stale, _q_age = is_stale(
                    telegram_message_time(event.message),
                    float(getattr(Config, "CODE_MAX_AGE_SECONDS", 120.0)),
                )
                if _q_stale:
                    logger.info(
                        "⏭️ [OCR-QUEUE %s] bỏ job quá tuổi %.0fs (message=%s)",
                        domain, float(_q_age or 0.0), getattr(event.message, "id", "?"),
                    )
                    await _ignore_inbox_event(event, "ocr_queue_stale")
                    continue
                _worker_ocr_accs = _domain_accounts.get(domain) or _configured_accounts_for_domain(domain)
                if _worker_ocr_accs and not await asyncio.get_running_loop().run_in_executor(
                    _DB_EXECUTOR, _domain_has_unused_account, domain, _worker_ocr_accs, "ocr"
                ):
                    logger.info(
                        "🔒 [OCR-QUEUE %s] Đã khóa OCR đến 00:00 (đủ lượt mọi tài khoản) — bỏ qua media %s",
                        domain, getattr(event.message, "id", "?"),
                    )
                    await _ignore_inbox_event(event, "quota_exhausted_skip_ocr")
                    continue
                if _should_use_streaming_ocr(event, cfg):
                    if not await _wait_for_streaming_ocr_capacity(event):
                        await _ignore_inbox_event(event, "ocr_wait_stale")
                        continue
                    context = {
                        "event": event,
                        "cfg": cfg,
                        "systems": systems,
                        "account": account,
                        "msg_ts": telegram_message_time(event.message),
                        "dispatch_started": False,
                        "dispatch_tasks": [],
                    }
                    age_s = measure_telegram_delay_fast(
                        telegram_message_time(event.message)
                    ) or 0.0
                    outcome = await _streaming_ocr_service.enqueue_and_wait(
                        int(getattr(event, "chat_id", 0) or 0),
                        cfg,
                        event.message,
                        max(0.0, float(age_s)),
                        context=context,
                    )
                    context["dispatch_closed"] = True
                    if outcome is not None and outcome.get("skip_reason"):
                        reason = outcome["skip_reason"]
                        if reason in {"site_queue_full", "media_breaker_open"}:
                            await _retry_ocr_inbox_event(
                                event, f"ocr_skip:{reason}", float(outcome.get("retry_after") or 2.0),
                            )
                        else:
                            await _ignore_inbox_event(event, f"ocr_skip:{reason}")
                        continue
                    if outcome is None:
                        if _is_video_ocr_message(event.message):
                            await _ignore_inbox_event(event, "video_ocr_stream_rejected")
                            continue
                        # Unsupported/rejected input keeps the proven legacy
                        # path; this is also the rollback path for API drift.
                        result = await process_image_from_telegram(event, cfg, systems)
                        if result.get("success"):
                            await submit_codes_from_image(
                                account,
                                result["codes"],
                                cfg["url"],
                                cfg,
                                systems,
                                getattr(event, "inbox_id", None),
                                getattr(event, "claim_token", None),
                            )
                        else:
                            await _ignore_inbox_event(event, "ocr_no_result")
                        continue

                    dispatch_results = await asyncio.gather(
                        *context["dispatch_tasks"], return_exceptions=True
                    )
                    dispatch_error = next(
                        (value for value in dispatch_results if isinstance(value, BaseException)),
                        None,
                    )
                    if dispatch_error is not None:
                        raise dispatch_error
                    if not context["dispatch_started"]:
                        err_text = str(outcome.get("error") or "")
                        if err_text:
                            await _retry_ocr_inbox_event(event, f"ocr_stream: {err_text}")
                        else:
                            await _ignore_inbox_event(event, "ocr_stream_no_result")
                    elif _durable_inbox is not None and getattr(event, "inbox_id", None):
                        _iid = int(event.inbox_id)
                        _ctok = getattr(event, "claim_token", None)
                        await asyncio.get_running_loop().run_in_executor(
                            _INBOX_STATE_EXECUTOR,
                            lambda: _durable_inbox.mark_ignored_if_empty(
                                _iid, "duplicate_ocr_codes", _ctok, force_check_children=True
                            ),
                        )
                else:
                    if domain == "gg88live.tv" and _is_video_ocr_message(event.message):
                        await _ignore_inbox_event(event, "gg88_video_requires_streaming")
                        continue
                    result = await process_image_from_telegram(event, cfg, systems)
                    if result.get("success"):
                        await submit_codes_from_image(
                            account,
                            result["codes"],
                            cfg["url"],
                            cfg,
                            systems,
                            getattr(event, "inbox_id", None),
                            getattr(event, "claim_token", None),
                        )
                    else:
                        await _ignore_inbox_event(event, "ocr_no_result")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("❌ [OCR-QUEUE %s] %s: %s", domain, type(exc).__name__, exc)
                inbox_id = getattr(event, "inbox_id", None)
                if inbox_id and _durable_inbox is not None:
                    await asyncio.get_running_loop().run_in_executor(
                        _INBOX_STATE_EXECUTOR,
                        _durable_inbox.mark_failed,
                        int(inbox_id),
                        f"ocr_media_worker: {exc}",
                        getattr(event, "claim_token", None),
                    )
        except asyncio.CancelledError:
            break
        finally:
            if job is not None:
                queue.task_done()


def _canonical_message_text(message, rich_text="") -> str:
    """Prefer raw Telegram text, preserving separately supplied RichMessage."""
    raw = str(getattr(message, "message", None) or "").strip()
    if not raw:
        raw = str(getattr(message, "text", None) or "").strip()
    rich = str(rich_text or "").strip()
    if not raw:
        return rich
    if rich and rich != raw and rich not in raw:
        return raw + "\n" + rich
    return raw


async def _ignore_inbox_event(event, reason: str) -> None:
    logger.info("[RX-IGNORE] chat=%s message=%s reason=%s",
                getattr(event, "chat_id", None),
                getattr(getattr(event, "message", None), "id", None), reason)
    inbox_id = getattr(event, "inbox_id", None)
    claim_token = getattr(event, "claim_token", None)
    if inbox_id and _durable_inbox is not None:
        await asyncio.get_running_loop().run_in_executor(
            _INBOX_EXECUTOR,
            _durable_inbox.mark_ignored,
            int(inbox_id),
            reason,
            claim_token,
        )


async def _process_telegram_message_impl(event):
    if not _systems:
        await _ignore_inbox_event(event, "systems_not_ready")
        return
    if event.chat_id not in Config.CHANNEL_CONFIG:
        await _ignore_inbox_event(event, "channel_not_configured")
        return
    cfg = Config.CHANNEL_CONFIG.get(event.chat_id)
    if not cfg:
        await _ignore_inbox_event(event, "channel_config_missing")
        return
    if not cfg.get("enabled", True):
        await _ignore_inbox_event(event, "channel_disabled")
        return

    msg_date = telegram_message_time(event.message)
    if msg_date is None:
        await _ignore_inbox_event(event, "message_date_missing")
        return

    target_url = cfg["url"]
    domain = normalize_domain(target_url)
    accounts = _configured_accounts_for_domain(domain)
    bot_code_lists = cfg.get("bot_code_lists", False)
    rich_text, rich_spoilers = extract_rich_message_text_and_spoilers(event.message)
    # P8 uses raw .message before formatted .text. They can represent the
    # same Telegram post with different Markdown, so do not parse both copies.
    raw_text = _canonical_message_text(event.message, rich_text)
    _learn_auto_urls_from_message(event, raw_text, cfg)
    has_spoiler_entity = bool(rich_spoilers) or any(
        isinstance(ent, MessageEntitySpoiler)
        for ent in (getattr(event.message, "entities", None) or ())
    )
    if has_spoiler_entity:
        mark_urgent_spoiler_active(3.0)

    channel_spoiler_only = (
        bool(getattr(Config, "SPOILER_ONLY_MODE", False))
        or bool(cfg.get("spoiler_only", False))
    )

    if (
        not is_tampermonkey_bridge_domain(domain)
        and browser_engine is not None
        and hasattr(browser_engine, "prewarm_domain_tabs_nowait")
    ):
        browser_engine.prewarm_domain_tabs_nowait(domain)
    logger.info(f"📨 Nhận tin | {cfg['name']} | {len(raw_text)} ký tự")

    # KJC SPECIAL MODE
    if (
        getattr(Config, "KJC_SPECIAL_MODE", True)
        and is_kjc_special_channel(event.chat_id)
    ):
        kjc_spoilers = extract_kjc_spoiler_codes(event)
        kjc_codes = unique_keep_order(kjc_spoilers)
        if not kjc_codes:
            await _ignore_inbox_event(event, "kjc_no_spoiler")
            return
        else:
            channel_name = cfg.get("name", "")
            labeled_domains = detect_kjc_labeled_domains(event, raw_text)
            kjc_items = build_kjc_broadcast_items(kjc_codes, channel_name, labeled_domains)

            logger.info(
                "📡 [KJC] phát hiện %s code, route=%s, sang %s domain",
                len(kjc_codes),
                ",".join(labeled_domains) if labeled_domains else "broadcast-all",
                len(labeled_domains) if labeled_domains else len(_KJC_BROADCAST_DOMAINS),
            )

            eligible_kjc = []
            spoiler_keys = {code.upper() for code in kjc_spoilers}
            kjc_delay = measure_telegram_delay_fast(msg_date)
            db_kjc = _systems.get("db") if _systems else None
            unused_by_domain: dict[str, set[str]] = {}
            if db_kjc is not None and kjc_items:
                loop = asyncio.get_running_loop()
                by_dom: dict[str, list[str]] = {}
                for it in kjc_items:
                    by_dom.setdefault(it["domain"], []).append(it["code"])
                for dom_k, dom_codes in by_dom.items():
                    unused_by_domain[dom_k] = await loop.run_in_executor(
                        _DB_EXECUTOR, db_kjc.unused_codes, dom_k, dom_codes
                    )
            for item in kjc_items:
                dom_k = item["domain"]
                if db_kjc is not None and item["code"].upper() not in unused_by_domain.get(dom_k, set()):
                    continue
                if not _filter_recent_domain_codes(dom_k, [item["code"]]):
                    continue
                if item["code"].upper() not in spoiler_keys:
                    item["source_kind"] = item["source"] = "text"
                else:
                    item["source_kind"] = "kjc_spoiler"
                item["inbox_id"] = getattr(event, "inbox_id", None)
                item["claim_token"] = getattr(event, "claim_token", None)
                item["msg_ts"] = msg_date
                append_code_history(
                    event_type="DETECTED", code=item["code"], target_url=item["target_url"],
                    channel=channel_name, source=item["source_kind"],
                    status="PENDING", telegram_delay=kjc_delay,
                )
                eligible_kjc.append(item)

            _kjc_batch_tag = f"inbox:{getattr(event, 'inbox_id', None)}" if getattr(event, "inbox_id", None) else f"msg:{uuid4().hex[:10]}"
            _kjc_dom_totals: dict[str, int] = {}
            for _it in eligible_kjc:
                _kjc_dom_totals[_it["domain"]] = _kjc_dom_totals.get(_it["domain"], 0) + 1
            _kjc_dom_idx: dict[str, int] = {}
            for _it in eligible_kjc:
                _dk = _it["domain"]
                _idx_d = _kjc_dom_idx.get(_dk, 0)
                _kjc_dom_idx[_dk] = _idx_d + 1
                _it["dispatch_batch"] = _kjc_batch_tag
                _it["sync_expected"] = _message_wave_sync_expected(_dk, _kjc_dom_totals[_dk], _idx_d)

            inbox_id = getattr(event, "inbox_id", None)
            if inbox_id and eligible_kjc and _durable_inbox is not None:
                item_ids = await asyncio.get_running_loop().run_in_executor(
                    _INBOX_EXECUTOR,
                    _durable_inbox.create_work_items,
                    int(inbox_id),
                    eligible_kjc,
                    getattr(event, "claim_token", None),
                )
                eligible_kjc = [
                    {**item, "work_item_id": item_id}
                    for item, item_id in zip(eligible_kjc, item_ids) if item_id
                ]
            
            routed_kjc = len(eligible_kjc)
            queued_kjc = 0
            deferred_kjc = 0
            for item in eligible_kjc:
                item_domain = item["domain"]
                if await _enqueue_domain_item(item):
                    queued_kjc += 1
                    logger.info("📥 [KJC] %s -> %s", item["code"], item_domain)
                else:
                    deferred_kjc += 1

            if deferred_kjc:
                logger.warning(
                    "⚠️ [KJC] %s item giữ trong DurableInbox vì domain queue đang đầy",
                    deferred_kjc,
                )
            if inbox_id and not routed_kjc:
                await _ignore_inbox_event(event, "kjc_queue_empty")
            return

    if not is_domain_enabled(domain):
        await _ignore_inbox_event(event, "domain_disabled")
        return

    cached_codes = None
    source_kind = "unknown"

    # F168: nếu tin có chứa spoiler (VD 'Game áp dụng: [spoiler]') -> bỏ qua toàn bộ tin, không nhập mã!
    if domain == "f168km.info" and cfg.get("f168_skip_if_spoiler", True):
        if has_spoiler_entity:
            logger.info(
                "⏭️ [F168] Bỏ tin %s chat=%s vì tin có kèm spoiler (game chỉ định)",
                getattr(event.message, "id", None), event.chat_id,
            )
            await _ignore_inbox_event(event, "f168_has_spoiler_skip")
            return
        f168_codes = extract_f168_codes(raw_text)
        if not f168_codes:
            await _ignore_inbox_event(event, "f168_no_code_label")
            return
        cached_codes = unique_keep_order(f168_codes)
        source_kind = "text"

    # F8BET: chỉ bắt mã trong dấu < ... > gần cuối tin nhắn bot
    if cached_codes is None and domain == "f8bet9.co":
        f8_codes = extract_f8bet_angle_codes(raw_text)
        if not f8_codes:
            await _ignore_inbox_event(event, "f8bet_no_angle_code")
            return
        cached_codes = unique_keep_order(f8_codes)
        source_kind = "text"

    # FLY88: chỉ OCR ảnh khi tin có kèm link https://fly88code.com/
    if cached_codes is None and cfg.get("fly88_image_link_required", False):
        if not _has_fly88_reward_link(event.message, raw_text):
            await _ignore_inbox_event(event, "fly88_image_no_reward_link")
            return
        if not _qq88_has_still_image(event.message):
            await _ignore_inbox_event(event, "fly88_no_still_image")
            return
        if not _is_ocr_allowed_channel(event.chat_id):
            await _ignore_inbox_event(event, "media_not_ocr_allowed")
            return
        logger.info(
            "[FLY88-LINK-IMAGE] chat=%s message=%s | link fly88code.com hợp lệ, OCR ảnh tìm mã 9 ký tự hoa+thường",
            event.chat_id, getattr(event.message, "id", None),
        )
        acc = accounts[0]["username"] if accounts else None
        await _enqueue_ocr_media_job(event, cfg, _systems, acc)
        return

    # Ưu tiên giải đố KT cho kênh LLwin TRƯỚC nhánh spoiler để tránh spoiler quảng cáo/gợi ý cướp luồng.
    if cached_codes is None and domain == "llwincode.com" and raw_text and cfg.get("llwin_kt_enabled", True):
        kt_codes, kt_handled, kt_reason = extract_llwin_kt_codes_ex(raw_text, cfg)
        if kt_handled:
            if kt_codes:
                if kt_reason:
                    logger.warning(
                        "⚠️ [LLWIN-KT] Giải được %s mã (có phần lỗi bỏ qua: %s) | chat=%s msg=%s",
                        len(kt_codes), kt_reason, event.chat_id, getattr(event.message, "id", None),
                    )
                # ĐÊ decodes to Đ, not D. The existing site code contract is ASCII.
                ascii_codes = [c for c in kt_codes if c.isascii() and c.isalnum()]
                if len(ascii_codes) != len(kt_codes):
                    logger.warning("[LLWIN-KT] Non-ASCII decoded character; manual review required")
                if not ascii_codes:
                    await _ignore_inbox_event(event, "llwin_kt_non_ascii")
                    return
                cached_codes = unique_keep_order(ascii_codes)
                source_kind = "kt"
                logger.warning(
                    "🧩 [LLWIN-KT] Giải thành công %s mã: %s | chat=%s msg=%s",
                    len(cached_codes), ", ".join(cached_codes), event.chat_id, getattr(event.message, "id", None),
                )
            elif kt_reason != "kt_mode_masked_token_without_hint":
                logger.warning(
                    "⚠️ [LLWIN-KT] Không giải được KT (%s) cho tin %s chat=%s — thử dự phòng nhánh spoiler | raw=%r",
                    kt_reason, getattr(event.message, "id", None), event.chat_id, raw_text[:700],
                )

    # Strict per-message priority: real Telegram spoiler, then text/KT, then media.
    # No OCR is started for a message with an accepted spoiler or text candidate.
    if cached_codes is None:
        spoiler_codes = extract_spoiler_codes(event, target_url)
        if spoiler_codes:
            cached_codes = unique_keep_order(spoiler_codes)
            source_kind = "spoiler"
        elif channel_spoiler_only:
            await _ignore_inbox_event(event, "spoiler_only_no_code")
            return
        elif cfg.get("qq88_image_link_required", False):
            # Spoiler branch above already wins, including when the post has an image.
            # In these two channels never run generic caption/text extraction before OCR.
            if not _has_qq88_reward_link(event.message, raw_text):
                await _ignore_inbox_event(event, "qq88_image_no_reward_link")
                return
            if not _qq88_has_still_image(event.message):
                await _ignore_inbox_event(event, "qq88_no_still_image")
                return
            if not _is_ocr_allowed_channel(event.chat_id):
                await _ignore_inbox_event(event, "media_not_ocr_allowed")
                return
            logger.info("[QQ88-LINK-IMAGE] chat=%s message=%s | link hợp lệ, không có spoiler, OCR ảnh",
                        event.chat_id, getattr(event.message, "id", None))
            acc = accounts[0]["username"] if accounts else None
            await _enqueue_ocr_media_job(event, cfg, _systems, acc)
            return

    if cached_codes is None:
        text_codes = extract_codes_from_message(
            event, raw_text, target_url, channel_name=cfg.get("name", ""),
            spoiler_codes=[], channel_cfg=cfg,
        )
        if text_codes:
            cached_codes = unique_keep_order(text_codes)
            source_kind = "bot_list" if bot_code_lists else "text"
        elif _has_downloadable_media(getattr(event, "message", None)) and not bot_code_lists:
            if not _is_ocr_allowed_channel(event.chat_id):
                await _ignore_inbox_event(event, "media_not_ocr_allowed")
                return
            if _is_video_ocr_message(event.message) and not cfg.get("ocr_video_enabled", False):
                await _ignore_inbox_event(event, "ocr_video_disabled")
                return
            acc = accounts[0]["username"] if accounts else None
            await _enqueue_ocr_media_job(event, cfg, _systems, acc)
            return
        else:
            await _ignore_inbox_event(event, "no_code")
            return
    delay = measure_telegram_delay_fast(msg_date)
    mk = (event.chat_id, event.message.id)
    # Với tin spoiler/media, raw_text bị đặt "" nên hash cũ luôn giống nhau:
    # tin được edit để thêm/đổi mã spoiler bị coi là trùng và rơi mất trong
    # 5 phút. Gộp cả chữ ký spoiler và các mã đã tách vào hash.
    ch = _message_content_hash(
        f"{raw_text}|{'|'.join(cached_codes or [])}",
        _spoiler_entity_signature(event.message),
    )
    prev = bot_state._processed_message_hashes.get(mk)
    if prev and prev[0] == ch and not getattr(event, "inbox_id", None):
        return
    bot_state._processed_message_hashes[mk] = (ch, time.time())

    final_codes = list(cached_codes or [])

    if not final_codes:
        await _ignore_inbox_event(event, "no_code")
        return

    final_codes = unique_keep_order(final_codes)

    logger.info(
        "✅ Đã nhận code | %s | %s | source=%s",
        cfg['name'], ', '.join(final_codes), source_kind,
    )
    for c in final_codes:
        append_code_history(
            event_type="DETECTED", code=c, target_url=target_url,
            channel=cfg.get("name", ""), source=source_kind,
            status="PENDING", telegram_delay=delay,
        )

    dedup = []
    db = _systems["db"] if _systems else None
    if db is not None:
        try:
            loop = asyncio.get_running_loop()
            unused = await loop.run_in_executor(_DB_EXECUTOR, db.unused_codes, domain, final_codes)
            dedup = [c for c in final_codes if str(c).strip().upper() in unused]
        except Exception as e:
            logger.error(
                "❌ Lỗi kiểm tra batch dedup (sẽ retry inbox an toàn): %s",
                e,
            )
            raise
    else:
        dedup = list(final_codes)
    dedup = _filter_recent_domain_codes(domain, dedup)
    if not dedup:
        logger.info(
            f"⏭️ [{domain}] bỏ {', '.join(final_codes)}: code đã dùng/đang xử lý/trùng kênh (chống trùng 3 tầng)"
        )
        await _ignore_inbox_event(event, "duplicate_or_used_code")
        return

    if accounts and not await asyncio.get_running_loop().run_in_executor(
        _DB_EXECUTOR, _domain_has_unused_account, domain, accounts, source_kind
    ):
        logger.info(
            "⏭️ [%s] bỏ %s code (%s): tất cả tài khoản đã hết quota hôm nay (QUOTA_EXHAUSTED)",
            domain, len(dedup), source_kind,
        )
        await _ignore_inbox_event(event, "quota_exhausted")
        return

    cn = cfg.get("name", "")
    inbox_id = getattr(event, "inbox_id", None)
    _msg_batch_tag = f"inbox:{inbox_id}" if inbox_id else f"msg:{uuid4().hex[:10]}"
    dispatch_items = [
        {
            "code": c,
            "channel_name": cn,
            "domain": domain,
            "target_url": target_url,
            "inbox_id": inbox_id,
            "claim_token": getattr(event, "claim_token", None),
            "dispatch_batch": _msg_batch_tag,
            "msg_ts": msg_date,
            "source_kind": source_kind,
            "source": source_kind,
            "fanout": False,
            "fanout_index": 0,
            "sync_expected": _message_wave_sync_expected(domain, len(dedup), idx),
        }
        for idx, c in enumerate(dedup)
    ]
    n = len(dispatch_items)
    if inbox_id and n and _durable_inbox is not None:
        item_ids = await asyncio.get_running_loop().run_in_executor(
            _INBOX_EXECUTOR,
            _durable_inbox.create_work_items,
            int(inbox_id),
            dispatch_items,
            getattr(event, "claim_token", None),
        )
        dispatch_items = [
            {**item, "work_item_id": item_id}
            for item, item_id in zip(dispatch_items, item_ids) if item_id
        ]
    queued = 0
    deferred = 0
    for item in dispatch_items:
        # Durable item không được phép chặn message worker khi một site chậm.
        if await _enqueue_domain_item(item):
            queued += 1
        else:
            deferred += 1
    logger.info(
        "📥 Đã phân luồng | %s code | %s lượt | queued=%s deferred=%s | %s",
        len(dedup), n, queued, deferred, domain,
    )
    if inbox_id and not n:
        # ✅ FIX: retry_or_fail (bound) thay vì retry() vô hạn.
        await asyncio.get_running_loop().run_in_executor(
            _INBOX_EXECUTOR,
            _durable_inbox.retry_or_fail,
            int(inbox_id),
            "domain queue full",
            None,
            getattr(event, "claim_token", None),
        )


async def process_telegram_message(event):
    timer = RequestTimer.from_event(event, kind="telegram_request")
    queue_wait_ms = getattr(event, "queue_wait_ms", None)
    if queue_wait_ms is not None:
        queue_wait_seconds = max(0.0, float(queue_wait_ms)) / 1000.0
        timer.started_perf -= queue_wait_seconds
        timer.stages["ingress_queue_wait"] = queue_wait_seconds
    tok = set_current_timer(timer)
    cfg = Config.CHANNEL_CONFIG.get(getattr(event, "chat_id", None))
    tag = get_site_log_tag(cfg.get("url", "")) if cfg else f"chat_{getattr(event,'chat_id','?')}"
    lt = set_log_context(tag)
    try:
        with timer.stage("process_message"):
            r = await _process_telegram_message_impl(event)
        timer.finish("ok")
        return r
    except asyncio.CancelledError:
        timer.finish("cancelled")
        raise
    except Exception as e:
        timer.finish("error", error_type=type(e).__name__)
        raise
    finally:
        reset_current_timer(tok)
        reset_log_context(lt)


# ═══════════════════════════════════════════════════════════════
# MESSAGE WORKERS
# ═══════════════════════════════════════════════════════════════
async def message_worker(wid: int):
    logger.debug(f"👷 Worker #{wid}")

    # During graceful shutdown, finish items already present in the queue;
    # new Telegram ingress is stopped by the shutdown path.  A hard timeout
    # below still prevents shutdown from waiting forever on a stuck browser.
    while bot_state.is_running or (message_queue is not None and not message_queue.empty()):
        row_id = None
        claimed_row_id = None
        row = None
        claimed_token = None
        queue_age_ms = None
        queued_at_perf = None
        try:
            item = await message_queue.get()  # Shutdown drains then cancels workers.
            if isinstance(item, tuple) and len(item) == 2:
                queued_at_perf, row_id = item
                queue_age_ms = (time.perf_counter() - queued_at_perf) * 1000
                if queue_age_ms > 500:
                    logger.warning(
                        "🐌 Telegram message queue delay %.0fms | qsize=%s/%s",
                        queue_age_ms,
                        message_queue.qsize(),
                        message_queue.maxsize,
                    )
            else:
                row_id = item
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"❌ worker#{wid} lấy message lỗi: {e}")
            await asyncio.sleep(0.2)
            continue

        try:
            async with _get_proc_semaphore():
                inbox = _durable_inbox
                if inbox is None:
                    bot_state._inbox_enqueued_ids.discard(int(row_id))
                    logger.warning(
                        "⚠️ [Worker #%s] DurableInbox chưa sẵn sàng — "
                        "giữ row=%s để drain lại sau khi inbox khởi tạo",
                        wid,
                        row_id,
                    )
                    continue
                bot_state._inbox_enqueued_ids.discard(int(row_id))
                row = await asyncio.get_running_loop().run_in_executor(_INBOX_EXECUTOR, inbox.claim, int(row_id))
                if not row:
                    continue
                claimed_row_id = int(row_id)
                claimed_token = row.get("claim_token")
                # Tin đã quá cũ (backlog sau restart / hàng đợi dồn): giftcode đã
                # hết hạn, không tốn client.get_messages hay tab nữa — nhường
                # chỗ cho tin mới đang chờ phía sau trong cùng queue.
                _stale, _age = first_known_age(
                    (row.get("message_date"), row.get("created_at")),
                    float(getattr(Config, "CODE_MAX_AGE_SECONDS", 120.0)),
                )
                if _stale:
                    _inbox_message_cache.pop(int(row_id), None)
                    await asyncio.get_running_loop().run_in_executor(
                        _INBOX_EXECUTOR,
                        inbox.mark_ignored,
                        int(row_id),
                        "stale_message",
                        claimed_token,
                    )
                    logger.info(
                        "⏭️ [Worker #%s] bỏ tin cũ %.0fs (> %.0fs) row=%s",
                        wid, _age, float(getattr(Config, "CODE_MAX_AGE_SECONDS", 120.0)), row_id,
                    )
                    continue
                # A row in DurableInbox is proof that this process already
                # accepted the event.  Process it even when
                # TELEGRAM_CATCH_UP=false; that flag only prevents replaying
                # Telegram history, not recovery of locally durable events.
                # Luồng realtime đã giữ message object từ event Telethon;
                # chỉ gọi lại Telegram API khi cache miss (recovery sau restart
                # hoặc item đã nằm quá lâu trong durable inbox).
                msg = _inbox_message_cache.pop(int(row_id), None)
                if msg is None:
                    msg = _recent_messages_by_key.get((int(row["chat_id"]), int(row["message_id"])))
                if msg is None:
                    if await asyncio.get_running_loop().run_in_executor(
                        _INBOX_STATE_EXECUTOR,
                        inbox.has_active_work_items,
                        int(row_id),
                    ):
                        # Recovery path: the item drain loop will resume pending
                        # domain/account work items; do not replay Telegram text.
                        continue
                    msg = await asyncio.wait_for(
                        client.get_messages(int(row["chat_id"]), ids=int(row["message_id"])),
                        timeout=max(0.1, float(Config.CHANNEL_POLL_FETCH_TIMEOUT)),
                    )
                if not msg:
                    # ✅ FIX: retry_or_fail (bound) thay vì retry() vô hạn —
                    # tránh 1 message_id không lấy lại được lặp mãi.
                    await asyncio.get_running_loop().run_in_executor(
                        _INBOX_EXECUTOR,
                        inbox.retry_or_fail,
                        int(row_id),
                        "Telegram message unavailable",
                        None,
                        claimed_token,
                    )
                    continue
                ev = SimpleNamespace(
                    chat_id=int(row["chat_id"]),
                    message=msg,
                    media=getattr(msg, "media", None),
                    inbox_id=int(row_id),
                    claim_token=claimed_token,
                    queue_wait_ms=(
                        (time.perf_counter() - queued_at_perf) * 1000
                        if queued_at_perf is not None else None
                    ),
                )
                await process_telegram_message(ev)
                await asyncio.get_running_loop().run_in_executor(
                    _INBOX_EXECUTOR,
                    inbox.mark_ignored_if_empty,
                    int(row_id),
                    "no_code_or_not_routed",
                    claimed_token,
                )
        except asyncio.CancelledError:
            # A claimed row is marked ``processing`` before browser/OCR work.
            # Requeue it before allowing cancellation to propagate; otherwise
            # a graceful stop can strand it until the lease expires.
            if claimed_row_id is not None and _durable_inbox is not None:
                try:
                    current = await asyncio.get_running_loop().run_in_executor(
                        _INBOX_EXECUTOR,
                        _durable_inbox.get,
                        claimed_row_id,
                    )
                    if current and current.get("status") == "processing":
                        await asyncio.get_running_loop().run_in_executor(
                            _INBOX_EXECUTOR,
                            _durable_inbox.retry,
                            claimed_row_id,
                            "worker cancelled during shutdown",
                            0,
                            claimed_token,
                        )
                        logger.warning(
                            "♻️ [Inbox] requeue row=%s vì worker bị hủy",
                            claimed_row_id,
                        )
                except Exception:
                    logger.exception(
                        "❌ [Inbox] không requeue được row=%s khi worker bị hủy",
                        claimed_row_id,
                    )
            raise
        except Exception as e:
            logger.error(f"❌ worker#{wid}: {e}")
            try:
                if _durable_inbox is not None and row_id is not None:
                    # ✅ FIX: retry_or_fail (bound) thay vì retry() vô hạn.
                    await asyncio.get_running_loop().run_in_executor(
                        _INBOX_EXECUTOR,
                        _durable_inbox.retry_or_fail,
                        int(row_id),
                        str(e),
                        None,
                        claimed_token,
                    )
            except Exception:
                logger.exception("❌ [Worker #%s] retry_or_fail lỗi, row=%s", wid, row_id)
        finally:
            try:
                message_queue.task_done()
            except Exception:
                pass


async def _inbox_drain_loop():
    global _inbox_wakeup
    if _inbox_wakeup is None:
        _inbox_wakeup = asyncio.Event()
    while bot_state.is_running:
        try:
            inbox = _durable_inbox
            # New ingress wakes this loop immediately. During backlog, avoid
            # repeatedly querying SQLite when the in-memory queue is already
            # near capacity; workers will drain it before the next sweep.
            queue_has_capacity = (
                message_queue is not None
                and not message_queue.full()
                and (
                    message_queue.maxsize <= 1
                    or message_queue.qsize() < int(message_queue.maxsize * 0.90)
                )
            )
            found_work = False
            if inbox is not None:
                due_items = await asyncio.get_running_loop().run_in_executor(
                    _INBOX_STATE_EXECUTOR,
                    inbox.due_work_items,
                    int(getattr(Config, "TELEGRAM_INBOX_DRAIN_BATCH", 250)),
                    tuple(domain for domain, queue in _domain_queues.items() if queue.full()),
                    tuple(Config.DOMAIN_TO_CHANNEL_URL),
                )
                for durable_item in due_items:
                    item_id = int(durable_item["id"])
                    if item_id in bot_state._work_item_enqueued_ids:
                        continue
                    domain = str(durable_item.get("domain") or "")
                    if not domain:
                        continue
                    item = {
                        "work_item_id": item_id,
                        "inbox_id": int(durable_item["inbox_id"]),
                        "claim_token": durable_item.get("claim_token"),
                        "code": durable_item["code"],
                        "msg_ts": durable_item.get("message_date"),
                        "domain": domain,
                        "target_url": durable_item.get("target_url") or "",
                        "fanout": bool(int(durable_item.get("fanout") or 0)),
                        "fanout_index": int(durable_item.get("fanout_index") or 0),
                        "source_kind": str(durable_item.get("source_kind") or "unknown"),
                        "spoiler_count": int(durable_item.get("spoiler_count") or 0),
                        "sync_expected": max(1, int(durable_item.get("sync_expected") or 1)),
                    }
                    q = get_domain_queue(domain)
                    try:
                        q.put_nowait(item)
                        bot_state._work_item_enqueued_ids.add(item_id)
                        found_work = True  # PATCH_MARKER_2026-12-15-message-flow-p0
                    except asyncio.QueueFull:
                        continue
                if queue_has_capacity:
                    ids = await asyncio.get_running_loop().run_in_executor(
                        _INBOX_EXECUTOR,
                        inbox.pending_ids,
                        int(getattr(Config, "TELEGRAM_INBOX_DRAIN_BATCH", 250)),
                        tuple(Config.CHANNEL_CONFIG),
                    )
                    for row_id in ids:
                        if message_queue.full():
                            break
                        if int(row_id) in bot_state._inbox_enqueued_ids:
                            continue
                        try:
                            message_queue.put_nowait((time.perf_counter(), int(row_id)))
                            bot_state._inbox_enqueued_ids.add(int(row_id))
                            found_work = True
                        except asyncio.QueueFull:
                            break
            # Tin mới / item defer đánh thức ngay (0ms) qua _inbox_wakeup.
            # Khi rảnh dùng nhịp quét hồi phục 0.5s để tránh bắn 40 query SQLite/giây
            # gây tranh chấp GIL và kích hoạt Windows Defender quét liên tục.
            base_interval = max(0.05, float(getattr(Config, "TELEGRAM_INBOX_DRAIN_INTERVAL", 0.05)))
            interval = base_interval if found_work else max(0.50, base_interval)
            try:
                await asyncio.wait_for(_inbox_wakeup.wait(), timeout=interval)
                _inbox_wakeup.clear()
            except asyncio.TimeoutError:
                pass
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.debug("⚠️ [Inbox] drain lỗi: %s", exc)
            await asyncio.sleep(1.0)


def start_message_workers():
    global message_queue, _inbox_wakeup

    mx = int(getattr(Config, "MESSAGE_QUEUE_MAXSIZE", 2000))
    n = max(1, int(getattr(Config, "MESSAGE_WORKERS", 4)))

    if message_queue is None:
        message_queue = asyncio.Queue(maxsize=mx)
        qm = get_queue_manager()
        if qm is not None:
            qm.register("message", message_queue, on_drop=_on_message_queue_drop)

    if message_workers:
        return

    if _inbox_wakeup is None:
        _inbox_wakeup = asyncio.Event()

    for i in range(1, n + 1):
        task = asyncio.create_task(message_worker(i), name=f"worker-{i}")
        message_workers.append(task)

    global _inbox_drain_task
    if _inbox_drain_task is None or _inbox_drain_task.done():
        _inbox_drain_task = asyncio.create_task(_inbox_drain_loop(), name="inbox-drain")

    logger.info(f"🚀 {n} workers started")


def clear_old_message_queue() -> int:
    """
    Xóa các item đã nằm trong queue trước khi handler hoạt động.
    Không xóa tin trên Telegram.
    """
    if message_queue is None:
        return 0

    removed = 0
    while True:
        try:
            item = message_queue.get_nowait()
        except asyncio.QueueEmpty:
            break

        try:
            if isinstance(item, tuple) and len(item) == 2:
                bot_state._inbox_enqueued_ids.discard(int(item[1]))
                _inbox_message_cache.pop(int(item[1]), None)
        except (TypeError, ValueError):
            pass
        try:
            message_queue.task_done()
        except Exception:
            pass

        removed += 1

    if removed:
        logger.warning(
            "🧹 Đã xóa %s tin cũ khỏi message queue",
            removed,
        )

    return removed


async def _clear_runtime_state(**ctx) -> str:
    """Dọn queue/cache đang chạy, giữ nguyên code_history.db."""
    lines = ["🧹 DỌN DẸP RUNTIME"]

    mq_removed = clear_old_message_queue()
    lines.append(f"• Message queue: đã xoá {mq_removed} item")

    domain_removed_total = 0
    for domain, q in list(_domain_queues.items()):
        removed = 0
        while True:
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                break
            try:
                q.task_done()
            except Exception:
                pass
            removed += 1
        domain_removed_total += removed
        if removed:
            lines.append(f"  - domain '{domain}': {removed} item")
    lines.append(f"• Domain queues: đã xoá {domain_removed_total} item")

    counts = {
        "site_code_seen": len(bot_state._site_code_seen),
        "processed_hash": len(bot_state._processed_message_hashes),
        "inflight_codes": len(bot_state._inflight_codes),
        "inflight_accounts": len(bot_state._inflight_accounts),
        "inbox_ids": len(bot_state._inbox_enqueued_ids),
        "message_cache": len(_inbox_message_cache),
    }
    bot_state._site_code_seen.clear()
    bot_state._recent_domain_codes.clear()
    bot_state._account_no_tab_until.clear()
    bot_state._processed_message_hashes.clear()
    bot_state._inbox_enqueued_ids.clear()
    bot_state._work_item_enqueued_ids.clear()
    _inbox_message_cache.clear()
    _recent_messages_by_key.clear()
    lines.append(
        "• Cache RAM: " + ", ".join(f"{key}={value}" for key, value in counts.items())
    )

    if _durable_inbox is not None:
        n = await asyncio.get_running_loop().run_in_executor(
            _INBOX_EXECUTOR,
            _durable_inbox.discard_unfinished,
            "manual_clear_command",
        )
        lines.append(f"• Durable inbox: đã ignore {n} dòng pending/processing")
    else:
        lines.append("• Durable inbox: chưa sẵn sàng — bỏ qua")

    lines.append("✅ Xong — code_history.db được GIỮ NGUYÊN")
    return "\n".join(lines)



def _spoiler_ram_fast_lane_enabled() -> bool:
    return str(os.getenv("SPOILER_RAM_FAST_LANE", "true")).strip().lower() not in {
        "0", "false", "no", "off",
    }


# PATCH_MARKER_2026-12-15-spoiler-stagger: bắn nhiều mã cùng lúc làm server xx88
# phản hồi 7-9s + timeout/429. Giãn nhịp theo từng tài khoản thay vì bắn đồng loạt.
def _fast_lane_stagger_s() -> float:
    try:
        return max(0.0, float(os.getenv("SPOILER_FIRE_STAGGER_MS", "300"))) / 1000.0
    except (TypeError, ValueError):
        return 0.3


_FAST_LANE_ACCOUNT_SEMS: dict[tuple[str, str], asyncio.Semaphore] = {}


def _fast_lane_account_sem(domain: str, user: str) -> asyncio.Semaphore:
    key = (domain, user)
    sem = _FAST_LANE_ACCOUNT_SEMS.get(key)
    if sem is None:
        try:
            limit = max(1, int(os.getenv("SPOILER_ACCOUNT_MAX_INFLIGHT", "2")))
        except (TypeError, ValueError):
            limit = 2
        sem = asyncio.Semaphore(limit)
        _FAST_LANE_ACCOUNT_SEMS[key] = sem
    return sem


def _fast_lane_marked_channel_id(raw_id) -> int | None:
    if raw_id is None:
        return None
    try:
        cid = int(raw_id)
    except (TypeError, ValueError):
        return None
    if cid <= 0:
        return cid
    return -1000000000000 - cid


def _fast_lane_pick_active_accounts(domain: str) -> list[dict]:
    configured = _domain_accounts.get(domain) or _configured_accounts_for_domain(domain)
    if not configured:
        return []
    pair_limit = max(1, int(getattr(Config, "MAX_ACTIVE_ACCOUNTS_PER_DOMAIN", 2) or 2))
    active = [
        acc for acc in configured
        if acc.get("username") and not _is_account_done_today(domain, str(acc["username"]), "spoiler")
    ][:pair_limit]
    return active


async def _run_fast_lane_hybrid_submit(
    *,
    domain: str,
    target_url: str,
    user: str,
    code: str,
    channel_name: str,
    source_kind: str,
    msg_date,
    rx_perf: float,
    parse_ms: float | None = None,
    schedule_ms: float | None = None,
    fire_delay_s: float = 0.0,
) -> None:
    harvester = get_hybrid_harvester()
    if harvester is None or not harvester.is_running:
        _spoiler_latency.record(domain, source_kind, outcome="harvester_not_ready", parse_ms=parse_ms, schedule_ms=schedule_ms)
        _clear_site_code_duplicate(domain, user, code)
        bot_state._inflight_codes.discard((domain, code.upper()))
        await _enqueue_domain_item({
            "code": code,
            "channel_name": channel_name,
            "domain": domain,
            "target_url": target_url,
            "msg_ts": msg_date,
            "source_kind": source_kind,
            "source": source_kind,
            "fanout": False,
            "fanout_index": 0,
            "sync_expected": 1,
        })
        return

    # PATCH 2026-12-15 (429-gate): đường bắn nhanh trước đây bỏ qua cửa sổ phạt 429 của domain (chỉ hàng
    # đợi chuẩn mới chờ qua get_domain_rate_limiter().acquire()), nên cả loạt mã đến dồn đều bắn thẳng vào
    # site đang trả 429 (log 15/12: rate_limited chiếm ~32% lượt bắn nhanh; e39code.com 10/22 lượt 429).
    # Đang trong cửa sổ phạt -> trả mã về hàng đợi chuẩn (sẽ chờ hết phạt rồi mới bắn), không mất mã.
    _pen_left = _domain_penalty_remaining(domain)
    if _pen_left > 0.0:
        _spoiler_latency.record(domain, source_kind, outcome="rate_limit_window", parse_ms=parse_ms, schedule_ms=schedule_ms)
        _clear_site_code_duplicate(domain, user, code)
        bot_state._inflight_codes.discard((domain, code.upper()))
        logger.warning(
            "⏳ [FAST-SPOILER|%s|%s] %s domain đang trong cửa sổ phạt 429 (còn %.1fs) → chuyển hàng đợi chuẩn",
            domain, user, code, _pen_left,
        )
        await _enqueue_domain_item({
            "code": code,
            "channel_name": channel_name,
            "domain": domain,
            "target_url": target_url,
            "msg_ts": msg_date,
            "source_kind": source_kind,
            "source": source_kind,
            "fanout": False,
            "fanout_index": 0,
            "sync_expected": 1,
        })
        return

    site_tag = get_site_log_tag(target_url)
    log_tok = set_log_context(site_tag)
    current_task = asyncio.current_task()
    if current_task is not None:
        _active_submit_tasks.add(current_task)
    try:
        if fire_delay_s > 0:
            await asyncio.sleep(fire_delay_s)
        rx_to_fire_ms = (time.perf_counter() - rx_perf) * 1000.0
        tg_delay = measure_telegram_delay_fast(msg_date)
        # PATCH_MARKER_2026-12-14-telethon-dc-diag-metric: context metric riêng
        # cho fast lane, tránh kế thừa pickup/gate của task cha.
        _fast_metric_started = time.monotonic()
        _submit_wait_ctx.set({"pickup_mono": _fast_metric_started, "pickup_age_s": tg_delay})
        append_code_history(
            event_type="DETECTED",
            code=code,
            target_url=target_url,
            channel=channel_name,
            source=f"{source_kind}_fast",
            status="PENDING",
            telegram_delay=tg_delay,
        )
        logger.info(
            "⚡ [FAST-SPOILER|%s|%s] Bắn thẳng %s (rx_to_fire=%.1fms | tg_delay=%s)",
            domain,
            user,
            code,
            rx_to_fire_ms,
            f"{tg_delay:.2f}s" if tg_delay is not None else "-",
        )
        _submit_started_perf = time.perf_counter()
        async with _fast_lane_account_sem(domain, user):
            res = await harvester.submit_code(
                user=user,
                code=code,
                target_url=target_url,
                systems=_systems,
                sync_expected=1,
                batch_id="",
            )
        _submit_ms = (time.perf_counter() - _submit_started_perf) * 1000.0
        _spoiler_latency.record(
            domain,
            source_kind,
            outcome=(
                "fallback_no_token" if res is None else
                "rate_limited" if res.get("rate_limited") else
                "success" if res.get("success") else
                "wrong_code" if res.get("is_wrong_code") else
                "no_result"
            ),
            telegram_age_ms=(tg_delay * 1000.0 if tg_delay is not None else None),
            parse_ms=parse_ms,
            schedule_ms=schedule_ms,
            rx_to_fire_ms=rx_to_fire_ms,
            submit_ms=_submit_ms,
            rx_to_result_ms=(time.perf_counter() - rx_perf) * 1000.0,
        )
        if res is None:
            # Kho token vừa cạn giữa chừng hoặc dính WAF -> trả lại luồng thường để không mất mã
            _clear_site_code_duplicate(domain, user, code)
            bot_state._inflight_codes.discard((domain, code.upper()))
            logger.warning("↩️ [FAST-SPOILER|%s|%s] %s rơi về hàng đợi chuẩn (hết token/WAF)", domain, user, code)
            await _enqueue_domain_item({
                "code": code,
                "channel_name": channel_name,
                "domain": domain,
                "target_url": target_url,
                "msg_ts": msg_date,
                "source_kind": source_kind,
                "source": source_kind,
                "fanout": False,
                "fanout_index": 0,
                "sync_expected": 1,
            })
            return

        _log_submit_metric(domain, user, code, res, _fast_metric_started, "fast_spoiler")
        success = bool(res.get("success", False))
        has_pts = bool(res.get("has_points", False))
        wrong = bool(res.get("is_wrong_code", False))
        rate_limited = bool(res.get("rate_limited", False))
        msg = str(res.get("message", "") or "")[:120]
        result_code = str(res.get("code", "") or "").upper().strip()
        msg_upper = msg.upper()

        if rate_limited:
            retry_after = max(0.8, min(3.0, float(res.get("retry_after_seconds", 1.5) or 1.5)))
            age_now = measure_telegram_delay_fast(msg_date) or 0.0
            if age_now < 25.0 and harvester.has_ready_token(domain):
                # Bị 429 khi mã còn rất tươi (<25s) -> nghỉ ngắn rồi bắn lại 1 lần thay vì bỏ mất mã!
                logger.warning("🔁 [FAST-SPOILER|%s|%s] %s dính 429 — nghỉ %.1fs rồi bắn lại 1 lần", domain, user, code, retry_after)
                await asyncio.sleep(retry_after)
                res2 = await harvester.submit_code(
                    user=user, code=code, target_url=target_url, systems=_systems, sync_expected=1, batch_id="",
                )
                if isinstance(res2, dict):
                    _log_submit_metric(domain, user, code, res2, _fast_metric_started, "fast_spoiler_retry_429")
                if isinstance(res2, dict) and res2.get("success"):
                    st2 = "SUCCESS_POINTS" if res2.get("has_points") else "SUCCESS_NO_POINTS"
                    await _mark_account_done_today(domain, user, source_kind=source_kind)
                    await _mark_code_used_if_final(domain, code, st2)
                    append_code_history(
                        event_type="FINAL_RESULT", code=code, target_url=target_url,
                        account=user, status=st2, message="OK sau retry 429",
                    )
                    logger.info("✅ [FAST-SPOILER|%s|%s] %s → %s (sau retry 429)", domain, user, code, st2)
                    return
                if isinstance(res2, dict) and res2.get("is_wrong_code"):
                    await _mark_code_used_if_final(domain, code, "FAILED")
                    append_code_history(
                        event_type="FINAL_RESULT", code=code, target_url=target_url,
                        account=user, status="FAILED", message=str(res2.get("message", "") or "")[:120],
                    )
                    return
            _penalty = min(
                max(retry_after, float(getattr(Config, "RATE_LIMIT_DOMAIN_PENALTY_SECONDS", 6.0))),
                float(getattr(Config, "RATE_LIMIT_DOMAIN_PENALTY_MAX_SECONDS", 60.0)),
            )
            get_domain_rate_limiter(domain).penalize(_penalty)
            _account_cooldown.penalize(domain, user, _account_min_interval(domain))
            append_code_history(
                event_type="FINAL_RESULT", code=code, target_url=target_url,
                account=user, status="REVIEW_REQUIRED", message=f"FAST-SPOILER 429: {msg}",
            )
            return

        if success:
            st_label = "SUCCESS_POINTS" if has_pts else "SUCCESS_NO_POINTS"
            await _mark_account_done_today(domain, user, source_kind=source_kind)
            await _mark_code_used_if_final(domain, code, st_label)
            append_code_history(
                event_type="FINAL_RESULT", code=code, target_url=target_url,
                account=user, status=st_label, message="OK có điểm" if has_pts else "OK không điểm",
            )
            logger.info("✅ [FAST-SPOILER|%s|%s] %s → %s", domain, user, code, st_label)
            return

        terminal_failure = (
            wrong
            or result_code in {"CODE_NOT_USED", "CODE_USED", "INVALID_CODE"}
            or "CODE ĐÃ ĐƯỢC SỬ DỤNG" in msg_upper
            or "MÃ ĐÃ ĐƯỢC SỬ DỤNG" in msg_upper
            or "CODE NOT USED" in msg_upper
        )
        if terminal_failure:
            await _mark_code_used_if_final(domain, code, "FAILED")
            append_code_history(
                event_type="FINAL_RESULT", code=code, target_url=target_url,
                account=user, status="FAILED", message=msg or result_code or "Rejected code",
            )
            return

        if res.get("failure_kind") == "CAPTCHA_EXPIRED" or result_code == "CAPTCHA_EXPIRED":
            # Token hết hạn: chưa mất code -> nhả dedup đẩy vào hàng đợi chuẩn thử lại 1 lần
            _clear_site_code_duplicate(domain, user, code)
            bot_state._inflight_codes.discard((domain, code.upper()))
            await _enqueue_domain_item({
                "code": code,
                "channel_name": channel_name,
                "domain": domain,
                "target_url": target_url,
                "msg_ts": msg_date,
                "source_kind": source_kind,
                "source": source_kind,
                "fanout": False,
                "fanout_index": 0,
                "sync_expected": 1,
            })
            return

        append_code_history(
            event_type="FINAL_RESULT", code=code, target_url=target_url,
            account=user, status="NO_RESULT", message=msg or "FAST-SPOILER no decisive result",
        )
    except Exception as exc:
        logger.error("❌ [FAST-SPOILER|%s|%s] %s lỗi: %s", domain, user, code, exc)
    finally:
        bot_state._inflight_codes.discard((domain, code.upper()))
        if current_task is not None:
            _active_submit_tasks.discard(current_task)
        reset_log_context(log_tok)


def _try_spoiler_ram_fast_lane(update, receiver_ref=None) -> int:
    """Bắn thẳng mã Spoiler HybridV5 và đẩy nóng LLwin Spoiler/KT sang 2 tab song song ngay trên RAM (<1ms).

    Chạy đồng bộ trước receiver.on_raw_update(): bỏ qua hoàn toàn 8 bước SQLite/queue,
    sau khi đẩy xong đánh dấu ngay vào receiver.mark_fast_handled() để không xử lý lặp.
    """
    if not _spoiler_ram_fast_lane_enabled() or not _systems:
        return 0
    harvester = get_hybrid_harvester()
    harvester_ready = bool(harvester is not None and harvester.is_running)

    rx_perf = time.perf_counter()
    nested = getattr(update, "updates", None)
    items = nested if isinstance(nested, (list, tuple)) else (update,)
    db = _systems.get("db") if _systems else None
    known_dispatch = getattr(db, "_dispatch_known_codes", None) if db is not None else None
    used_cache = getattr(db, "_used_codes_cache", None) if db is not None else None
    max_age = float(getattr(Config, "CODE_MAX_AGE_SECONDS", 60.0))
    launched = 0

    for item in items:
        uname = type(item).__name__
        if uname not in ("UpdateNewChannelMessage", "UpdateEditChannelMessage"):
            continue
        msg = getattr(item, "message", None)
        if msg is None:
            continue
        peer = getattr(msg, "peer_id", None)
        cid = _fast_lane_marked_channel_id(getattr(peer, "channel_id", None))
        if cid is None or cid not in Config.CHANNEL_CONFIG:
            continue
        cfg = Config.CHANNEL_CONFIG[cid]
        if not cfg.get("enabled", True):
            continue
        if cfg.get("bot_code_lists", False) or cfg.get("f168_skip_if_spoiler", False):
            continue

        # Làn nóng riêng cho LLwin (Spoiler & giải đố KT): đẩy thẳng vào 2 worker song song (Tab Trái + Tab Phải)
        dom_cand = normalize_domain(cfg.get("url", ""))
        if dom_cand == "llwincode.com":
            if not is_domain_enabled("llwincode.com"):
                continue
            msg_date = telegram_message_time(msg)
            if msg_date is None or is_stale(msg_date, max_age)[0]:
                continue
            rich_text, rich_sp = extract_rich_message_text_and_spoilers(msg)
            raw_text = _canonical_message_text(msg, rich_text)
            entities = getattr(msg, "entities", None) or ()
            has_spoiler = bool(rich_sp) or any(isinstance(ent, MessageEntitySpoiler) for ent in entities)
            ll_codes: list[str] = []
            ll_src = "spoiler"
            if raw_text and cfg.get("llwin_kt_enabled", True):
                kt_codes, kt_handled, _kt_reason = extract_llwin_kt_codes_ex(raw_text, cfg)
                if kt_handled and kt_codes:
                    ll_codes = unique_keep_order([c for c in kt_codes if c.isascii() and c.isalnum()])
                    ll_src = "kt"
            if not ll_codes and has_spoiler:
                ev_stub_ll = SimpleNamespace(chat_id=cid, message=msg)
                ll_codes = unique_keep_order(extract_spoiler_codes(ev_stub_ll, cfg["url"]))
                ll_src = "spoiler"
            if not ll_codes:
                continue

            mark_urgent_spoiler_active(3.0)
            now_ts = time.time()
            ttl = max(10.0, float(getattr(Config, "SITE_CODE_DEDUP_TTL", 300.0)))
            fresh_ll: list[str] = []
            for c in ll_codes:
                cu = str(c or "").strip().upper()
                if not cu:
                    continue
                k_pair = ("llwincode.com", cu)
                if k_pair in bot_state._inflight_codes:
                    continue
                if isinstance(known_dispatch, set) and k_pair in known_dispatch:
                    continue
                if isinstance(used_cache, set) and k_pair in used_cache:
                    continue
                prev_recent = bot_state._recent_domain_codes.get(k_pair)
                if prev_recent is not None and (now_ts - prev_recent) < ttl:
                    continue
                bot_state._recent_domain_codes[k_pair] = now_ts
                fresh_ll.append(c)

            if fresh_ll:
                ll_q = get_domain_queue("llwincode.com")
                _ensure_domain_workers("llwincode.com", cfg["url"], _domain_slot_limit("llwincode.com"))
                tg_delay = measure_telegram_delay_fast(msg_date)
                batch_tag = f"llfast:{cid}:{getattr(msg, 'id', 0)}:{int(now_ts)}"
                pushed_ll = 0
                for c in fresh_ll:
                    append_code_history(
                        event_type="DETECTED",
                        code=c,
                        target_url=cfg["url"],
                        channel=str(cfg.get("name", "") or ""),
                        source=f"{ll_src}_fast",
                        status="PENDING",
                        telegram_delay=tg_delay,
                    )
                    try:
                        ll_q.put_nowait({
                            "code": c,
                            "channel_name": str(cfg.get("name", "") or ""),
                            "domain": "llwincode.com",
                            "target_url": cfg["url"],
                            "dispatch_batch": batch_tag,
                            "msg_ts": msg_date,
                            "source_kind": ll_src,
                            "source": ll_src,
                            "fanout": False,
                            "fanout_index": 0,
                            "sync_expected": 1,
                            # PATCH 2026-12-15 (llwin-queue-metric): mốc xếp hàng để đo enq_to_pickup_ms
                            "enq_mono": time.monotonic(),
                        })
                        pushed_ll += 1
                        launched += 1
                    except asyncio.QueueFull:
                        bot_state._recent_domain_codes.pop(("llwincode.com", c.upper()), None)
                if pushed_ll == len(fresh_ll):
                    logger.warning(
                        "⚡ [FAST-LLWIN|%s] Đẩy thẳng %s mã song song %s tab: %s (rx_to_queue=%.1fms)",
                        ll_src.upper(),
                        pushed_ll,
                        _domain_slot_limit("llwincode.com"),
                        ", ".join(fresh_ll),
                        (time.perf_counter() - rx_perf) * 1000.0,
                    )
                    # PATCH_MARKER_2026-12-15-message-flow-p0: fast lane không
                    # suppress durable path; crash sau fast submit vẫn còn inbox.
            continue

        if not harvester_ready:
            continue

        entities = getattr(msg, "entities", None) or ()
        has_spoiler = any(isinstance(ent, MessageEntitySpoiler) for ent in entities)
        if not has_spoiler:
            _, rich_sp = extract_rich_message_text_and_spoilers(msg)
            has_spoiler = bool(rich_sp)
        if not has_spoiler:
            continue

        msg_date = telegram_message_time(msg)
        if msg_date is None or is_stale(msg_date, max_age)[0]:
            continue

        mark_urgent_spoiler_active(3.0)
        ev_stub = SimpleNamespace(chat_id=cid, message=msg)
        channel_name = str(cfg.get("name", "") or "")
        by_domain: dict[str, tuple[str, list[str], str]] = {}

        if getattr(Config, "KJC_SPECIAL_MODE", True) and is_kjc_special_channel(cid):
            kjc_codes = unique_keep_order(extract_kjc_spoiler_codes(ev_stub))
            if not kjc_codes:
                continue
            rich_text, _ = extract_rich_message_text_and_spoilers(msg)
            raw_text = _canonical_message_text(msg, rich_text)
            labeled = detect_kjc_labeled_domains(ev_stub, raw_text)
            dom_list = labeled or _KJC_BROADCAST_DOMAINS
            for dom in dom_list:
                if is_domain_enabled(dom) and is_hybrid_harvester_domain(dom) and harvester.has_ready_token(dom):
                    by_domain[dom] = (_KJC_BROADCAST_URLS[dom], list(kjc_codes), "kjc_spoiler")
        else:
            target_url = cfg["url"]
            dom = normalize_domain(target_url)
            if not (is_domain_enabled(dom) and is_hybrid_harvester_domain(dom) and harvester.has_ready_token(dom)):
                if is_domain_enabled(dom) and is_hybrid_harvester_domain(dom):
                    _spoiler_latency.record(dom, "spoiler", outcome="token_not_ready")
                continue
            sp_codes = unique_keep_order(extract_spoiler_codes(ev_stub, target_url))
            if not sp_codes:
                continue
            by_domain[dom] = (target_url, sp_codes, "spoiler")

        now_ts = time.time()
        ttl = max(10.0, float(getattr(Config, "SITE_CODE_DEDUP_TTL", 300.0)))
        for dom, (t_url, codes, src_kind) in by_domain.items():
            active_accs = _fast_lane_pick_active_accounts(dom)
            if not active_accs:
                continue
            fresh_codes: list[str] = []
            for c in codes:
                cu = str(c or "").strip().upper()
                if not cu:
                    continue
                k_pair = (dom, cu)
                if k_pair in bot_state._inflight_codes:
                    continue
                prev_recent = bot_state._recent_domain_codes.get(k_pair)
                if prev_recent is not None and (now_ts - prev_recent) < ttl:
                    continue
                prev_seen = bot_state._site_code_seen.get(k_pair)
                if prev_seen is not None and (now_ts - prev_seen) < ttl:
                    continue
                if isinstance(known_dispatch, set) and k_pair in known_dispatch:
                    continue
                if isinstance(used_cache, set) and k_pair in used_cache:
                    continue
                # Khóa chống trùng ngay lập tức trước khi luồng thường kịp đọc
                bot_state._recent_domain_codes[k_pair] = now_ts
                bot_state._site_code_seen[k_pair] = now_ts
                bot_state._inflight_codes.add(k_pair)
                fresh_codes.append(c)

            if not fresh_codes:
                continue

            # Chia đều mã qua cặp 2 nick (nick lẻ mạng nhà, nick chẵn TMProxy) và bắn đồng loạt
            cursor = bot_state._domain_account_cursor.get(dom, 0) % len(active_accs)
            _stagger = _fast_lane_stagger_s()
            _acc_seq: dict[str, int] = {}
            for idx, c in enumerate(fresh_codes):
                acc_row = active_accs[(cursor + idx) % len(active_accs)]
                uname_acc = str(acc_row["username"])
                _seq = _acc_seq.get(uname_acc, 0)
                _acc_seq[uname_acc] = _seq + 1
                _parse_ms = (time.perf_counter() - rx_perf) * 1000.0
                schedule_tracked_task(
                    _run_fast_lane_hybrid_submit(
                        domain=dom,
                        target_url=t_url,
                        user=uname_acc,
                        code=c,
                        channel_name=channel_name,
                        source_kind=src_kind,
                        msg_date=msg_date,
                        rx_perf=rx_perf,
                        parse_ms=_parse_ms,
                        schedule_ms=0.0,
                        fire_delay_s=_seq * _stagger,
                    ),
                    bot_state.bg_tasks,
                    name=f"fast-spoiler-{dom}-{c}",
                )
                launched += 1
            bot_state._domain_account_cursor[dom] = (cursor + len(fresh_codes)) % len(active_accs)

        # PATCH_MARKER_2026-12-15-message-flow-p0: không mark_fast_handled.
        # Fast lane bắn trước, durable inbox vẫn ghi tin; dedupe theo domain+code
        # ngăn bắn trùng, còn crash/lỗi fast lane không làm mất tin.

    return launched

async def setup_telegram_handler():
    """Đăng ký đường nhận tin Telegram (xem ``tg_ingest``).

    Một ``TelegramReceiver`` duy nhất nhận cả push lẫn poll, loại trùng ở một
    chỗ, rồi ``IngressStage`` ghi hộp thư bền theo lô và đưa row vào
    ``message_queue`` như hợp đồng cũ (``(perf, inbox_id)`` + cache message).
    """
    global _receiver, _ingress_stage, _ingress_stage_task, _channel_poll_task

    if bot_state.handler_registered:
        return

    chats = []
    priority_chats = []
    for k, chat_cfg in Config.CHANNEL_CONFIG.items():
        if not chat_cfg.get("enabled", True):
            continue
        try:
            chat_id = int(k)
        except (TypeError, ValueError):
            continue
        chats.append(chat_id)
        if chat_cfg.get("bot_code_lists"):
            priority_chats.append(chat_id)

    if not chats:
        logger.error("❌ Không có chat nào trong CHANNEL_CONFIG")
        return
    source_filter = bool(getattr(Config, "TELEGRAM_FILTER_AT_SOURCE", True))

    # Dọn queue trước khi tạo worker để không có worker lấy nhầm event cũ.
    clear_old_message_queue()
    start_message_workers()

    await asyncio.sleep(0)

    live_only = Config.TELEGRAM_INBOX_RECOVERY_MODE == "live_only"
    grace_s = max(5.0, float(getattr(Config, "LIVE_START_GRACE_SECONDS", 10.0)))
    cutoff = BOT_START_TIME - timedelta(seconds=grace_s if live_only else 30.0)
    if getattr(Config, "TELEGRAM_CATCH_UP", False):
        cutoff = BOT_START_TIME - timedelta(minutes=5)
    max_age = float(Config.CODE_MAX_AGE_SECONDS)

    def accept(message) -> bool:
        revision_time = telegram_message_time(message)
        return revision_time is not None and revision_time >= cutoff and not is_stale(revision_time, max_age)[0]

    def accept_backfill(message) -> bool:
        if live_only:
            return accept(message)
        revision_time = telegram_message_time(message)
        return revision_time is not None and not is_stale(revision_time, max_age)[0]

    def build_row(env) -> tuple:
        msg = env.message
        mid = int(getattr(msg, "id", 0) or 0)
        if mid > 0:
            _recent_messages_by_key[(int(env.chat_id), mid)] = msg
            if len(_recent_messages_by_key) > _INBOX_MSG_CACHE_MAX:
                for old_k in list(_recent_messages_by_key)[: max(1, _INBOX_MSG_CACHE_MAX // 10)]:
                    _recent_messages_by_key.pop(old_k, None)
        _rtext, _ = extract_rich_message_text_and_spoilers(msg)
        text = str(getattr(msg, "text", None) or getattr(msg, "message", None) or _rtext or "")
        _rdoc, _rphoto = extract_rich_message_media(msg)
        has_media = bool(getattr(msg, "media", None) or _rdoc is not None or _rphoto is not None)
        content_hash = DurableInbox.content_hash(
            text, has_media, _spoiler_entity_signature(msg), telegram_attachment_key(msg),
        )
        return (
            env.chat_id,
            int(getattr(msg, "id", 0) or 0),
            telegram_message_time(msg),
            env.edited,
            text,
            has_media,
            content_hash,
        )

    def persist(rows: list) -> list:
        inbox = _durable_inbox
        if inbox is None:
            return [None] * len(rows)
        return inbox.enqueue_many(rows)

    def persist_checkpointed(rows: list, chat_id: int, message_id: int, edit_ts: int):
        inbox = _durable_inbox
        if inbox is None:
            return None
        return inbox.enqueue_many_and_checkpoint(
            rows,
            chat_id=chat_id,
            message_id=message_id,
            edit_ts=edit_ts,
        )

    def on_row(env, inbox_id: int) -> None:
        """Sau khi đã ghi bền: giao row cho message worker."""
        global _queue_full_counter
        msg = env.message
        # Giữ message object để worker không phải gọi lại get_messages qua mạng.
        _inbox_message_cache[inbox_id] = msg
        if len(_inbox_message_cache) > _INBOX_MSG_CACHE_MAX:
            for cache_id in list(_inbox_message_cache)[: max(1, _INBOX_MSG_CACHE_MAX // 10)]:
                _inbox_message_cache.pop(cache_id, None)
        try:
            # FIFO: nếu RAM queue đầy, row vẫn nằm trong DurableInbox và
            # _inbox_drain_loop sẽ đưa lại vào queue sau.
            message_queue.put_nowait((time.perf_counter(), inbox_id))
        except asyncio.QueueFull:
            _queue_full_counter += 1
            _inbox_message_cache.pop(inbox_id, None)
            if _inbox_wakeup is not None:
                _inbox_wakeup.set()
            logger.warning(
                "⚠️ Telegram message queue full %s lần | row=%s giữ trong durable inbox | qsize=%s/%s",
                _queue_full_counter, inbox_id, message_queue.qsize(), message_queue.maxsize,
            )
            return
        bot_state._inbox_enqueued_ids.add(inbox_id)
        if _inbox_wakeup is not None:
            _inbox_wakeup.set()
        _queue_full_counter = 0
        bot_state.last_accepted_message_at = time.monotonic()
        bot_state.accepted_message_count += 1
        cfg = Config.CHANNEL_CONFIG.get(env.chat_id, {})
        logger.info(
            "📨 [Telegram accepted] chat_id=%s name=%s message_id=%s media=%s source=%s edited=%s "
            "age=%.1fs ingress_to_durable_ms=%.1f queue=%s/%s",
            env.chat_id,
            cfg.get("name", ""),
            getattr(msg, "id", "?"),
            bool(getattr(msg, "media", None)),
            env.source,
            env.edited,
            env.age_s,
            (time.perf_counter() - env.seen_perf) * 1000.0,
            message_queue.qsize(),
            message_queue.maxsize,
        )

    stage = IngressStage(
        build_row=build_row,
        persist=persist,
        on_row=on_row,
        on_persisted=lambda env: receiver.acknowledge_persisted(env),
        persist_checkpointed=persist_checkpointed,
        executor=_INBOX_INGRESS_EXECUTOR,
        max_batch=128,  # PATCH_MARKER_2026-12-15-message-flow-p0
        retries=int(getattr(Config, "TELEGRAM_INBOX_ENQUEUE_RETRIES", 3) or 3),
        log=logger,
    )
    async def bootstrap_checkpoint(chat_id, message_id, edit_ts):
        return await asyncio.get_running_loop().run_in_executor(
            _INBOX_INGRESS_EXECUTOR, _durable_inbox.initialize_poll_checkpoint,
            chat_id, message_id, edit_ts,
        )

    def hot_chats_provider() -> list[int]:
        # PATCH_MARKER_2026-12-15-hot12-exact: danh sách nóng cố định theo
        # chat_id user chốt, không suy từ domain/tab/priority nữa.
        exact_hot = [
            int(cid) for cid in getattr(Config, "HOT_CHANNEL_IDS", ())
            if int(cid) in Config.CHANNEL_CONFIG
            and Config.CHANNEL_CONFIG[int(cid)].get("enabled", True)
        ]
        if exact_hot:
            return exact_hot
        raw_hot = os.getenv("TG_HOT_DOMAINS", "").strip()
        hot_domains: set[str] = set()
        if raw_hot:
            for part in raw_hot.split(","):
                d = normalize_domain(part.strip())
                if d:
                    hot_domains.add(d)
        if not hot_domains and browser_engine is not None:
            pool = getattr(browser_engine, "_tab_pool", None)
            domains_map = getattr(pool, "_domains", None) if pool is not None else None
            if isinstance(domains_map, dict):
                for dom, entries in domains_map.items():
                    if entries:
                        hot_domains.add(normalize_domain(dom))
            if not hot_domains:
                for dom in Config.DOMAIN_TO_CHANNEL_URL:
                    if _prefilled_accounts_for(dom):
                        hot_domains.add(dom)
        for tm_dom in tampermonkey_bridge_domains():
            if is_domain_enabled(tm_dom):
                hot_domains.add(normalize_domain(tm_dom))
        if not hot_domains:
            return []
        spoiler_priority = bool(getattr(Config, "SPOILER_PRIORITY_HOT", True))
        all_matching = [
            int(cid)
            for cid, ccfg in Config.CHANNEL_CONFIG.items()
            if ccfg.get("enabled", True) and normalize_domain(ccfg.get("url", "")) in hot_domains
        ]
        # PATCH_MARKER_2026-12-15-telegram-updates-p0: trần cứng 10 kênh short-poll.
        max_hot = max(1, min(10, int(os.getenv("TG_MAX_HOT_CHANNELS", "10") or "10")))
        if spoiler_priority and len(all_matching) > max_hot:
            # Luôn giữ tất cả kênh LLwin KT/spoiler và Chrome Bridge trong làn Nóng (không để priority=41..49 làm rớt!)
            always_hot = [
                int(cid)
                for cid in all_matching
                if Config.CHANNEL_CONFIG[cid].get("llwin_kt_enabled", False)
                or normalize_domain(Config.CHANNEL_CONFIG[cid].get("url", "")) == "llwincode.com"
                or is_chrome_bridge_domain(Config.CHANNEL_CONFIG[cid].get("url", ""))
            ]
            always_set = set(always_hot)
            others = [
                int(cid)
                for cid in all_matching
                if cid not in always_set
                and (
                    not Config.CHANNEL_CONFIG[cid].get("has_video", False)
                    or Config.CHANNEL_CONFIG[cid].get("spoiler_only", False)
                )
            ]
            others.sort(key=lambda cid: int(Config.CHANNEL_CONFIG[cid].get("priority", 999)))
            always_hot.sort(key=lambda cid: int(Config.CHANNEL_CONFIG[cid].get("priority", 999)))
            return (always_hot + others)[:max_hot]
        return all_matching[:max_hot]

    _hot_names = [
        str(Config.CHANNEL_CONFIG[cid].get("name", cid))
        for cid in hot_chats_provider()
    ]
    logger.info("[HOT] channels=%d window<=10 rotate=30s | %s", len(_hot_names), " | ".join(_hot_names))  # PATCH_MARKER_2026-12-15-hot12-exact
    receiver = TelegramReceiver(
        client,
        chats,
        stage.put,
        priority_chats=priority_chats,
        hot_chats_provider=hot_chats_provider,
        accept=accept,
        accept_backfill=accept_backfill,
        commit_backfill=stage.commit_backfill_batch,
        bootstrap_checkpoint=bootstrap_checkpoint if _durable_inbox is not None else None,
        cfg=ReceiverConfig.from_config(Config),
        durable_ack=True,
        log=logger,
    )
    if _durable_inbox is not None:
        checkpoints = await asyncio.get_running_loop().run_in_executor(
            _INBOX_INGRESS_EXECUTOR, _durable_inbox.load_poll_checkpoints
        )
        receiver.restore_checkpoints(checkpoints)
        logger.info("📍 [Poll] đã nạp checkpoint bền cho %s channel", len(checkpoints))

    global _rx_age_tracker
    _rx_age_tracker = RxAgeTracker(
        chats,
        log_interval=float(os.getenv("RX_AGE_LOG_INTERVAL", "60") or "60"),
        log=logger,
    )  # PATCH_MARKER_2026-12-15-rx-age-diag-p0

    async def h_new(ev):
        if bot_state.is_running:
            _learn_auto_urls_from_message(ev)
            receiver.on_push(ev, edited=False)

    async def h_edit(ev):
        if bot_state.is_running:
            _learn_auto_urls_from_message(ev)
            receiver.on_push(ev, edited=True)

    # --- CHẨN ĐOÁN TẠM THỜI: vì sao push NewMessage hiếm khi về (xoá sau khi có kết luận) ---
    _diag_monitored = {-c - 1000000000000 for c in chats if c < -1000000000000}
    _diag = {"types": {}, "log_left": 60}
    raw_diagnostics = bool(getattr(Config, "TELEGRAM_RAW_DIAGNOSTICS", False))

    async def h_raw(update):
        """Probe nhẹ cho heartbeat + đánh thức ngay UpdateChannelTooLong / Push."""
        if not bot_state.is_running:
            return
        bot_state.last_raw_update_at = time.monotonic()
        bot_state.raw_update_count += 1
        bot_state.raw_update_stats.observe(update)
        if _rx_age_tracker is not None:
            _rx_age_tracker.observe(update, telegram_message_time)
        # PATCH_MARKER_2026-12-15-telegram-push-p0: service notification qua
        # MTProto (tương đương ANNOUNCEMENT qua push) phải được ghi nhận và
        # chống trùng, không bị nuốt bởi handler tin kênh.
        if type(update).__name__ == "UpdateServiceNotification":
            _svc_type = str(getattr(update, "type", "") or "")
            _svc_msg = str(getattr(update, "message", "") or "")
            _svc_key = abs(hash((_svc_type, _svc_msg))) % (2**63)
            if not _announcement_dedup.seen_or_add(_svc_key):
                logger.warning(
                    "[PushP0] service notification type=%s popup=%s message=%s",
                    _svc_type,
                    bool(getattr(update, "popup", False)),
                    _svc_msg[:500],
                )
            return
        try:
            _try_spoiler_ram_fast_lane(update, receiver_ref=receiver)
        except Exception as _fl_exc:
            logger.debug("⚠️ [FAST-SPOILER] hook lỗi: %s", _fl_exc)
        receiver.on_raw_update(update)
        if not raw_diagnostics:
            return
        try:
            name = type(update).__name__
            _diag["types"][name] = _diag["types"].get(name, 0) + 1
            msg = getattr(update, "message", None)
            cid = getattr(getattr(msg, "peer_id", None), "channel_id", None) or getattr(update, "channel_id", None)
            if cid in _diag_monitored and _diag["log_left"] > 0:
                _diag["log_left"] -= 1
                mdate = telegram_message_time(msg)
                age = (time.time() - mdate.timestamp()) if mdate else -1.0
                logger.info("🔬 [PushDiag] %s channel_id=%s msg_id=%s age=%.1fs",
                            name, cid, getattr(msg, "id", None), age)
            if bot_state.raw_update_count % 500 == 0:
                logger.info("🔬 [PushDiag] loại update (cộng dồn): %s", _diag["types"])
        except Exception:
            pass

    # Lọc tại nguồn chỉ là tối ưu; whitelist thật nằm trong receiver.offer().
    # Fast push path: by default do not rely on Telethon's chats-filter.
    # receiver.offer() still enforces the exact CHANNEL_CONFIG whitelist, while
    # unfiltered NewMessage avoids peer-resolution/filter edge cases that can
    # otherwise leave all fresh messages to the 5s fallback poll.
    push_unfiltered = bool(getattr(Config, "TELEGRAM_PUSH_UNFILTERED", True))
    new_builder = events.NewMessage() if push_unfiltered else (
        events.NewMessage(chats=chats) if source_filter else events.NewMessage()
    )
    edit_builder = events.MessageEdited() if push_unfiltered else (
        events.MessageEdited(chats=chats) if source_filter else events.MessageEdited()
    )
    client.add_event_handler(h_new, new_builder)
    client.add_event_handler(h_edit, edit_builder)
    client.add_event_handler(h_raw, events.Raw())
    if raw_diagnostics:
        logger.info("🔬 Telegram Raw diagnostics đang bật")

    for old in (_channel_poll_task, _ingress_stage_task):
        if old is not None and not old.done():
            old.cancel()
    _receiver = receiver
    _ingress_stage = stage
    _ingress_stage_task = asyncio.create_task(stage.run(), name="ingress-stage")
    # PATCH_MARKER_2026-12-15-telegram-updates-p0: receiver luôn chạy để
    # giữ diff/ingress; GetPeerDialogs cold tối thiểu 60s.
    poll_interval = max(60.0, float(getattr(Config, "CHANNEL_POLL_INTERVAL", 60.0) or 60.0))
    _channel_poll_task = asyncio.create_task(receiver.run(), name="telegram-receiver")

    bot_state.handler_registered = True

    domain_counts = {}
    for _cid, _cfg in Config.CHANNEL_CONFIG.items():
        _d = normalize_domain(_cfg.get("url", ""))
        domain_counts[_d] = domain_counts.get(_d, 0) + 1

    logger.info(
        "✅ Handler ready | %s channels | QQ88=%s HI88=%s | OCR-only=%s | push filter=%s | "
        "poll=%s",
        len(chats),
        domain_counts.get("tangquaqq88.com", 0),
        domain_counts.get("hi88-freecode.pages.dev", 0),
        sorted(getattr(Config, "OCR_ALLOWED_CHANNEL_IDS", set())),
        (source_filter and not push_unfiltered),
f"cold mỗi {poll_interval:.0f}s, hot short-poll tối đa 10",
    )


# ═══════════════════════════════════════════════════════════════
# WATCHDOGS
# ═══════════════════════════════════════════════════════════════
def _cleanup_stale_ocr_tmp() -> int:
    base = Path(tempfile.gettempdir())
    mx = float(getattr(Config, "OCR_TEMP_DIR_MAX_AGE_SECONDS", 3600))
    n = 0
    now = time.time()
    try:
        entries = list(base.iterdir())
    except OSError:
        return 0
    for e in entries:
        try:
            if not e.is_dir() or not e.name.startswith("ocr_"):
                continue
            if now - e.stat().st_mtime <= mx:
                continue
            cleanup_stale_files(e, max_age_seconds=0)
            shutil.rmtree(e, ignore_errors=True)
            n += 1
        except Exception:
            continue
    return n


async def _cleanup_scheduler():
    last_media_cleanup = 0.0
    media_cleanup_interval = max(
        3600.0,
        float(getattr(Config, "MEDIA_CLEANUP_INTERVAL_SECONDS", 3 * 24 * 60 * 60)),
    )
    # ✅ FIX: quét dọn định kỳ các dòng inbox 'pending' bị kẹt quá lâu (lỗi
    # không xác định, crash giữa chừng, hoặc sót lại sau khi mark_failed
    # không được gọi đúng chỗ...) — dùng đúng DurableInbox.ignore_pending_before()
    # vốn đã được viết sẵn nhưng trước đây KHÔNG hề được gọi ở đâu cả.
    # Giftcode gần như luôn hết hạn rất nhanh nên an toàn khi bỏ qua sau
    # INBOX_MAX_PENDING_AGE_SECONDS (mặc định 15 phút).
    last_inbox_sweep = 0.0
    inbox_sweep_interval = max(
        30.0,
        float(getattr(Config, "INBOX_PENDING_SWEEP_INTERVAL_SECONDS", 300.0)),
    )
    inbox_max_pending_age = max(
        30.0,
        float(getattr(Config, "INBOX_MAX_PENDING_AGE_SECONDS", 900.0)),
    )
    while bot_state.is_running:
        try:
            await asyncio.sleep(float(getattr(Config, "INPUT_CACHE_CLEANUP_INTERVAL", 30)))
            _prune_site_code_seen()
            _prune_processed_message_hashes()
            now = time.monotonic()
            if now - last_media_cleanup >= media_cleanup_interval:
                loop = asyncio.get_running_loop()
                removed = await loop.run_in_executor(_MEDIA_EXECUTOR, _cleanup_stale_ocr_tmp)
                last_media_cleanup = now
                logger.info(
                    "🧹 [MEDIA CLEANUP] đã xóa %s thư mục OCR/media cũ (chu kỳ %.0f ngày)",
                    removed,
                    media_cleanup_interval / 86400.0,
                )
            if _durable_inbox is not None and now - last_inbox_sweep >= inbox_sweep_interval:
                cutoff = datetime.now(timezone.utc) - timedelta(seconds=inbox_max_pending_age)
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(_INBOX_EXECUTOR, _durable_inbox.reclaim_stale)
                purged = await loop.run_in_executor(
                    _INBOX_EXECUTOR,
                    _durable_inbox.ignore_pending_before,
                    cutoff,
                    "stale_pending_purge",
                )
                last_inbox_sweep = now
                if purged:
                    logger.warning(
                        "🧹 [Inbox-Sweep] Đã bỏ %s dòng 'pending' kẹt quá %.0f phút "
                        "(giftcode chắc chắn đã hết hạn)",
                        purged,
                        inbox_max_pending_age / 60.0,
                    )
        except asyncio.CancelledError:
            break
        except Exception:
            pass


async def _db_maintenance_loop():
    while bot_state.is_running:
        try:
            now = datetime.now()
            next_run = now.replace(hour=3, minute=0, second=0, microsecond=0)
            if next_run <= now:
                next_run += timedelta(days=1)
            await asyncio.sleep(max(1.0, (next_run - now).total_seconds()))
        except asyncio.CancelledError:
            break

        # ✅ FIX: mỗi bước chạy độc lập và LOG lỗi. Trước đây một
        # `except Exception: pass` duy nhất khiến vacuum lỗi làm bỏ qua luôn
        # bước purge inbox phía sau mà không có dấu vết nào trong log.
        loop = asyncio.get_running_loop()
        try:
            if _systems and _systems.get("db"):
                await loop.run_in_executor(_DB_EXECUTOR, _systems["db"].vacuum)
        except asyncio.CancelledError:
            break
        except Exception:
            logger.exception("❌ [DB-Maintenance] vacuum database chính lỗi")
        if _durable_inbox is not None:
            try:
                purged = await loop.run_in_executor(_INBOX_EXECUTOR, _durable_inbox.purge_completed, 7)
                if purged:
                    logger.info("🧹 [Inbox-Maintenance] Đã dọn %s row completed/ignored cũ (>7 ngày) cùng item con", purged)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("❌ [Inbox-Maintenance] purge_completed lỗi")
            try:
                stats = await loop.run_in_executor(_INBOX_EXECUTOR, _durable_inbox.maintenance)
                logger.info(
                    "🧹 [Inbox-Maintenance] checkpoint+VACUUM xong: %.1f KB → %.1f KB",
                    stats["before_bytes"] / 1024.0,
                    stats["after_bytes"] / 1024.0,
                )
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("❌ [Inbox-Maintenance] checkpoint/VACUUM inbox lỗi")


async def daily_reset_watchdog():
    while bot_state.is_running:
        try:
            await asyncio.sleep(60)
            _refresh_daily_state()
        except asyncio.CancelledError:
            break
        except Exception:
            pass


# ═══════════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════════
_main_active = False


async def main():
    global client, _main_active
    from instance_guard import InstanceGuard, process_guard_held, EXIT_ALREADY_RUNNING

    if _main_active:
        raise SystemExit(EXIT_ALREADY_RUNNING)
    # Direct entry / launcher already owns the process-lifetime lock.
    # Imported callers must also take the same lock before starting a runtime.
    local_guard = None
    if not process_guard_held():
        local_guard = InstanceGuard()
        if not local_guard.acquire():
            logger.error("[Instance] BLOCKED pid=%s: %s", os.getpid(), local_guard.error)
            raise SystemExit(EXIT_ALREADY_RUNNING)
    _main_active = True
    try:
        if not Config.API_ID or not Config.API_HASH.strip():
            raise RuntimeError("Thiếu API_ID hoặc API_HASH trong .env")
        if getattr(Config, "SESSION_NAME_WAS_PREFIXED", False):
            logger.warning(
                "[Config] SESSION_NAME trong .env bị lặp tiền tố 'SESSION_NAME='. Bot đã tự bỏ phần lặp và dùng session '%s'. Nên sửa .env thành một lần.",
                Config.SESSION_NAME,
            )
        with _telegram_session_lock(Config.SESSION_NAME) as acquired:
            if not acquired:
                logger.error("❌ [Telegram] Một bản bot khác đang dùng phiên này. Hãy giữ cửa sổ bot đang chạy.")
                raise SystemExit(EXIT_ALREADY_RUNNING)
            client = _create_telegram_client()
            register_telethon_diag_client(client)  # PATCH_MARKER_2026-12-14-telethon-dc-diag-metric
            await _run_bot()
    finally:
        _main_active = False
        if local_guard is not None:
            local_guard.release()


async def _run_bot():
    global _systems, BOT_START_TIME, _channel_poll_task, _ingress_stage_task

    try:
        run_id = uuid4().hex[:12]
        logger.info("[Instance] ACTIVE pid=%s run_id=%s", os.getpid(), run_id)
        logger.info("🚀 BOT v%s — BROWSER-ONLY", BOT_VERSION)
        logger.info("[Build] 2026-12-10-v4.7.8-fix10-rx5+diag-dc-metric-2026-12-14+telegram-updates-p0-2026-12-15+telegram-push-p0-2026-12-15+message-flow-p0-2026-12-15+spoiler-latency-p0-2026-12-15+rx-age-diag-p0-2026-12-15+hot12-exact-2026-12-15 (base v4.7.8-fix10) | sites=%s | QQ88=%s | browser=existing-only",
                    sorted(Config.DOMAIN_TO_CHANNEL_URL), Config.QQ88_ENABLED)

        BOT_START_TIME = datetime.now(timezone.utc)
        try:
            import cryptg  # noqa: F401
            logger.info("[Crypto] cryptg OK — Telethon dùng AES native")
        except ImportError:
            logger.warning(
                "⚠️ [Crypto] Chưa cài cryptg — Telethon dùng AES thuần Python trên event loop "
                "(gây lag 2-5s khi tải video/OCR). Chạy: pip install cryptg"
            )
        logger.info("[RuntimeConfig] env_file=%s auto_reconnect=%s catch_up=%s poll_interval=%s keepalive_interval=%s token_domains_empty=%s",
                    Path(__file__).resolve().parent / ".env", Config.TELEGRAM_AUTO_RECONNECT,
                    Config.TELEGRAM_CATCH_UP, Config.CHANNEL_POLL_INTERVAL,
                    Config.TAB_KEEPALIVE_INTERVAL_SECONDS, not bool(os.getenv("TOKEN_POOL_DOMAINS", "").strip()))

        logger.info(
            f"⏰ START: "
            f"{datetime.now().strftime('%H:%M:%S %d/%m/%Y')}"
        )
        logger.info(
            f"🆕 New-message-only mode | cutoff={BOT_START_TIME.isoformat()} | "
            f"catch_up={getattr(Config, 'TELEGRAM_CATCH_UP', False)} | "
            f"inbox_recovery={getattr(Config, 'TELEGRAM_INBOX_RECOVERY_MODE', 'at_least_once')}"
        )

        # Gắn handler tắt êm NGAY ĐẦU khởi động để bấm Ctrl+C bất kỳ lúc nào cũng dừng gọn không treo.
        _shutdown_event = asyncio.Event()
        _main_task = asyncio.current_task()
        _startup_in_progress = True

        async def _request_graceful_stop() -> None:
            _shutdown_event.set()
            try:
                if client is not None and client.is_connected():
                    await asyncio.wait_for(client.disconnect(), timeout=2.5)
            except Exception:
                pass
            if _startup_in_progress and _main_task is not None and not _main_task.done():
                _main_task.cancel()

        get_shutdown_handler().setup(bot_state)
        get_shutdown_handler().set_stop_callback(_request_graceful_stop)

        # Nạp RapidOCR chạy NỀN để không chặn 3s lúc khởi động.
        _ocr_warmup_task: asyncio.Task | None = None
        if getattr(Config, "MAX_CONCURRENT_OCR", 0) > 0:
            async def _bg_ocr_warmup() -> None:
                try:
                    await asyncio.sleep(1.5)
                    if not bot_state.is_running:
                        return
                    await asyncio.get_running_loop().run_in_executor(
                        _OCR_EXECUTOR,
                        warmup_image_extractor,
                    )
                    logger.info("✅ OCR warm-up model + ONNX inference hoàn tất (nền)")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("⚠️ OCR warm-up thất bại, sẽ thử lại khi có ảnh: %s", exc)

            _ocr_warmup_task = asyncio.create_task(_bg_ocr_warmup(), name="ocr-legacy-warmup")

        # Mở sớm 2 cổng HTTP cục bộ (:1942 TM-Bridge và :5000 HybridV5) trước khi nạp Edge/Telegram
        # để Tampermonkey kết nối và đào sẵn 8/8 token ngay trong lúc bot khởi động.
        try:
            await start_tampermonkey_bridge()
        except Exception as tm_err:
            logger.error("❌ [TM-Bridge] Không khởi động được HTTP bridge: %s", tm_err)

        try:
            await start_hybrid_harvester()
        except Exception as hv_err:
            logger.error("❌ [HybridV5] Không khởi động được máy chủ thu hoạch token :5000: %s", hv_err)

        # PATCH_MARKER_2026-12-15-telegram-updates-p0: handler/receiver phải
        # sẵn sàng TRƯỚC client.start(). Update đến trong lúc dialog sync,
        # preload browser hoặc catch-up sẽ vào durable inbox thay vì bị
        # MessageBox áp dụng khi chưa có handler.
        _systems = await init_systems()
        get_shutdown_handler().set_stop_callback(_request_graceful_stop)
        if Config.DASHBOARD_ENABLED:
            start_dashboard()
            disable_console_logging()

        qm = init_queue_manager(
            soft_pct=float(
                getattr(
                    Config,
                    "QUEUE_SOFT_LIMIT_PCT",
                    0.75,
                )
            ),
            hard_pct=float(
                getattr(
                    Config,
                    "QUEUE_HARD_LIMIT_PCT",
                    0.95,
                )
            ),
            check_interval=float(
                getattr(
                    Config,
                    "QUEUE_CHECK_INTERVAL",
                    5.0,
                )
            ),
            cleanup_on_soft_limit=bool(
                getattr(
                    Config,
                    "QUEUE_CLEANUP_ON_SOFT_LIMIT",
                    False,
                )
            ),
            cleanup_target_pct=float(
                getattr(
                    Config,
                    "QUEUE_CLEANUP_TARGET_PCT",
                    0.50,
                )
            ),
        )

        await qm.start()

        logger.info(
            f"🧹 Queue manager ready "
            f"(soft={qm.soft_pct * 100:.0f}%, "
            f"hard={qm.hard_pct * 100:.0f}%, "
            f"interval={qm.check_interval:.0f}s)"
        )

        start_domain_workers()
        await setup_telegram_handler()
        logger.warning("[TelegramP0] handler ready before client.start() | catch_up=%s", bool(getattr(Config, "TELEGRAM_CATCH_UP", True)))

        logger.warning("🔥 client.start()...")
        for _attempt in range(1, 4):
            if _shutdown_event.is_set() or not bot_state.is_running:
                return
            try:
                await client.start()
                break
            except sqlite3.OperationalError as exc:
                if "database is locked" not in str(exc).lower():
                    raise
                logger.error("❌ [Telegram] Tệp phiên đang bị khóa. Kiểm tra bot cũ trước khi chạy lại.")
                raise SystemExit(1) from None
            except asyncio.IncompleteReadError as e:
                if _attempt == 3:
                    raise
                logger.warning(
                    "⚠️ client.start() socket đọc dở (%s) — reset kết nối và thử lại %s/3",
                    e,
                    _attempt,
                )
                try:
                    await client.disconnect()
                except Exception:
                    pass
                await asyncio.sleep(3 * _attempt)
            except (asyncio.TimeoutError, ConnectionError, OSError, EOFError) as e:
                if _attempt == 3:
                    raise
                logger.warning("⚠️ client.start() lỗi (%s) — thử lại %s/3", e, _attempt)
                await asyncio.sleep(3 * _attempt)
        logger.warning("🔥 OK")
        register_telethon_diag_client(client)  # PATCH_MARKER_2026-12-14-telethon-dc-diag-metric
        # PATCH_MARKER_2026-12-15-telegram-push-p0: chỉ registerDevice khi
        # có token thật; mặc định log tắt và dùng MTProto Updates.
        global _push_registrar, _push_registrar_task
        _push_registrar = PushDeviceRegistrar(
            client, PushDeviceConfig.from_config(Config), log=logger
        )
        _push_registrar_task = asyncio.create_task(
            _push_registrar.run(_shutdown_event), name="telegram-push-register"
        )
        bot_state.bg_tasks.add(_push_registrar_task)
        # PATCH_MARKER_2026-12-15-telegram-updates-p0: không gọi GetState
        # rồi bỏ kết quả; Telethon catch_up/MessageBox sở hữu update state.

        # Chạy SONG SONG nhánh kiểm tra Telegram và nhánh Preload Edge CDP để giảm mạnh thời gian khởi động.
        async def _init_telegram_phase() -> None:
            global _channel_recovery, _channel_recovery_task
            dialogs_synced = await sync_telegram_dialogs()
            if not dialogs_synced:
                logger.warning(
                    "⚠️ Telegram dialog sync không hoàn tất; tiếp tục bằng "
                    "verify_channels_and_get_ids() để kiểm tra quyền truy cập thực tế"
                )
            if not await verify_telegram_session():
                raise RuntimeError("Telegram session verification failed")

            verified_channels = await verify_channels_and_get_ids()
            enabled_ids = {
                cid for cid, cfg in Config.CHANNEL_CONFIG.items() if cfg.get("enabled", True)
            }
            missing_channels = sorted(enabled_ids - set(verified_channels))
            # PATCH_MARKER_2026-12-15-channel-recovery-p0: session mới/cache rỗng
            # (log 15/12 07:28: 22/53 kênh "Could not find the input entity") —
            # làm nóng entity cache 1 lần rồi verify lại thay vì loại ngay.
            recovery_on = _recovery_env_flag("TELEGRAM_CHANNEL_RECOVERY", True)
            if missing_channels and recovery_on:
                warm_timeout = _recovery_env_float("TELEGRAM_RECOVERY_WARMUP_TIMEOUT", 25.0)
                logger.warning(
                    "⚠️ [ChannelRecovery] %s/%s kênh chưa resolve được — làm nóng entity cache "
                    "(get_dialogs, tối đa %.0fs) rồi verify lại",
                    len(missing_channels), len(enabled_ids), warm_timeout,
                )
                await _warm_telegram_entity_cache(warm_timeout)
                retried = await verify_channels_and_get_ids(only=missing_channels)
                verified_channels.update(retried)
                missing_channels = sorted(enabled_ids - set(verified_channels))
                logger.warning(
                    "[ChannelRecovery] sau làm nóng: +%s kênh hợp lệ, còn thiếu %s",
                    len(retried), len(missing_channels),
                )
            if not verified_channels:
                raise RuntimeError(
                    "No configured Telegram channels are accessible: "
                    + ", ".join(str(chat_id) for chat_id in missing_channels)
                )
            if missing_channels:
                strict_verify = str(os.getenv("TELEGRAM_STRICT_CHANNEL_VERIFY", "false")).strip().lower() in {
                    "1", "true", "yes", "on",
                }
                if strict_verify:
                    raise RuntimeError(
                        "Configured Telegram channels are inaccessible: "
                        + ", ".join(str(chat_id) for chat_id in missing_channels)
                    )
                logger.warning(
                    "⚠️ Bỏ qua %s kênh không truy cập được để tiếp tục chạy %s kênh hợp lệ: %s",
                    len(missing_channels),
                    len(verified_channels),
                    ", ".join(str(chat_id) for chat_id in missing_channels),
                )
                for dead_cid in missing_channels:
                    dead_cfg = Config.CHANNEL_CONFIG.pop(dead_cid, None)
                    if recovery_on and dead_cfg is not None:
                        if _channel_recovery is None:
                            _channel_recovery = DeferredChannelRecovery(
                                config_map=Config.CHANNEL_CONFIG,
                                resolve=_resolve_channel_for_recovery,
                                warm_cache=lambda: _warm_telegram_entity_cache(
                                    float(getattr(Config, "TELEGRAM_DIALOG_SYNC_TIMEOUT", 120.0))
                                ),
                                fatal=(AuthKeyDuplicatedError,),
                                log=logger,
                                resolve_timeout=float(
                                    getattr(Config, "TELEGRAM_CHANNEL_TIMEOUT", 10.0)
                                ),
                                on_recovered=_on_channel_recovered,
                            )
                        _channel_recovery.defer(dead_cid, dead_cfg)
                if (
                    recovery_on
                    and _channel_recovery is not None
                    and _channel_recovery.pending
                    and (_channel_recovery_task is None or _channel_recovery_task.done())
                ):
                    _channel_recovery_task = asyncio.create_task(
                        _channel_recovery.run(_shutdown_event),
                        name="telegram-channel-recovery",
                    )
                    bot_state.bg_tasks.add(_channel_recovery_task)
                    logger.warning(
                        "🔁 [ChannelRecovery] sẽ tự thử lại %s kênh ở nền (backoff 15s→300s)",
                        len(_channel_recovery.pending),
                    )

        async def _init_browser_phase() -> None:
            if not _BROWSER_ENGINE_OK:
                return
            browser_targets = [
                t for t in build_unique_account_targets()
                if t["domain"] in browser_engine.BROWSER_DOMAINS
                and not is_tampermonkey_bridge_domain(t["domain"])
            ]
            try:
                await browser_engine.preload_browsers_and_accounts(browser_targets)
            except Exception as e:
                logger.error(
                    f"❌ [Browser] preload lỗi ({e}) — submit sẽ được đánh dấu lỗi hạ tầng"
                )

        await asyncio.gather(_init_telegram_phase(), _init_browser_phase())

        logger.warning("⭐ Init channels/accounts (browser-only)...")
        await init_channels_and_accounts()

        try:
            await _start_streaming_ocr_service()
        except Exception as exc:
            logger.warning(
                "⚠️ OCR streaming không khởi động được (%s) — dùng pipeline cũ",
                exc,
            )

        # PATCH_MARKER_2026-12-15-telegram-updates-p0: handler đã gắn trước
        # connect. Telethon tự catch-up khi update loop bắt đầu; gọi thêm
        # một lần sau dialog sync để các kênh vừa seed access_hash/pts cũng
        # được kiểm tra difference. catch_up() chỉ enqueue UpdatesTooLong,
        # không chờ toàn bộ difference hoàn tất.
        if getattr(Config, "TELEGRAM_CATCH_UP", True):
            try:
                await client.catch_up()
                logger.info("[TelegramP0] startup catch-up enqueued sau dialog sync")
                # PATCH_MARKER_2026-12-15-rx-age-diag-p0: đo lệch đồng hồ máy
                # so với Telegram server để không kết luận nhầm tuổi tin.
                try:
                    from telethon.tl import functions as _tg_functions
                    _before = time.time()
                    _state = await client(_tg_functions.updates.GetStateRequest())
                    _after = time.time()
                    _server_ts = _state.date.timestamp()
                    _offset = ((_before + _after) / 2.0) - _server_ts
                    if _rx_age_tracker is not None:
                        _rx_age_tracker.clock_offset_s = _offset
                    logger.info("[RxAge] clock_offset_local_minus_server=%+.2fs", _offset)
                except Exception as _clock_err:
                    logger.warning("[RxAge] không đo được lệch đồng hồ: %s", _clock_err)
            except Exception as catch_up_err:
                logger.warning("⚠️ Startup catch_up lỗi (tiếp tục chạy): %s", catch_up_err)
        else:
            logger.warning("[TelegramP0] TELEGRAM_CATCH_UP=false — gap offline/reconnect có thể mất tin/edit")

        _startup_in_progress = False
        register_default_commands()
        command_registry.register("clear", _clear_runtime_state, timeout=15.0)

        setup_admin_commands(
            client,
            admin_id=Config.TELEGRAM_ADMIN_ID,
            context_provider=lambda: {
                "bot_state": bot_state,
                "systems": _systems,
            },
        )

        logger.info(
            f"✅ BOT READY! "
            f"{datetime.now().strftime('%H:%M:%S')}"
        )

        async def heartbeat():
            """Ghi số liệu nhận tin; vòng reconnect kiểm tra phản hồi MTProto."""
            while bot_state.is_running:
                try:
                    await asyncio.sleep(
                        float(
                            getattr(
                                Config,
                                "HEARTBEAT_INTERVAL",
                                300.0,
                            )
                        )
                    )

                    now_mono = time.monotonic()
                    raw_age = (
                        "-" if bot_state.last_raw_update_at is None
                        else f"{now_mono - bot_state.last_raw_update_at:.0f}s"
                    )
                    accepted_age = (
                        "-" if bot_state.last_accepted_message_at is None
                        else f"{now_mono - bot_state.last_accepted_message_at:.0f}s"
                    )
                    logger.info(
                        f"💓 {datetime.now().strftime('%H:%M:%S')} "
                        f"| connected={client.is_connected()} "
                        f"| raw_updates={bot_state.raw_update_count} "
                        f"(last={raw_age}) "
                        f"| accepted={bot_state.accepted_message_count} "
                        f"(last={accepted_age}) "
                        f"| loop_lag={bot_state.event_loop_lag_ms:.0f}ms "
                        f"| tasks={len(_active_submit_tasks)} "
                        f"| q={message_queue.qsize() if message_queue else 0}"
                        f" | ingress_pending={_ingress_stage.pending if _ingress_stage else 0}"
                        f" | inbox_written={_ingress_stage.rows_written if _ingress_stage else 0}"
                        f" | ingress_failed={_ingress_stage.failed if _ingress_stage else False}"
                        f" | pid={os.getpid()} | run_id={run_id}"
                    )

                except asyncio.CancelledError:
                    break

                except Exception as e:
                    logger.warning(
                        f"⚠️ [Heartbeat] Lỗi không mong muốn: {e}"
                    )

        async def event_loop_probe():
            await LoopDiagnostics(logger, bot_state, bot_state.raw_update_stats).run()

        _bg = {
            asyncio.create_task(
                heartbeat(),
                name="hb",
            ),
            asyncio.create_task(
                event_loop_probe(),
                name="event-loop-probe",
            ),
            asyncio.create_task(
                _cleanup_scheduler(),
                name="cleanup",
            ),
            asyncio.create_task(
                daily_reset_watchdog(),
                name="daily",
            ),
            asyncio.create_task(
                _db_maintenance_loop(),
                name="db",
            ),
        }

        if _ocr_warmup_task is not None and not _ocr_warmup_task.done():
            _bg.add(_ocr_warmup_task)

        if _BROWSER_ENGINE_OK and getattr(Config, "USE_BROWSER_FOR_MULTI_SITE", True):
            _bg.add(asyncio.create_task(browser_engine.browser_watchdog(), name="browser-watchdog"))
            if hasattr(browser_engine, "tab_keepalive_loop"):
                _bg.add(asyncio.create_task(browser_engine.tab_keepalive_loop(), name="tab-keepalive-loop"))

        reconnect_attempts = 0
        max_reconnect_attempts = max(
            0,
            int(getattr(Config, "TELEGRAM_MAX_RECONNECT_ATTEMPTS", 5)),
        )
        reconnect_base_delay = max(
            0.5,
            float(getattr(Config, "TELEGRAM_RECONNECT_BASE_DELAY", 2.0)),
        )
        reconnect_max_delay = max(
            reconnect_base_delay,
            float(getattr(Config, "TELEGRAM_RECONNECT_MAX_DELAY", 60.0)),
        )
        reconnect_jitter = max(
            0.0,
            float(getattr(Config, "TELEGRAM_RECONNECT_JITTER", 1.0)),
        )
        stable_connection_seconds = max(
            0.0,
            float(getattr(Config, "TELEGRAM_STABLE_CONNECTION_SECONDS", 30.0)),
        )
        connect_timeout = max(
            1.0,
            float(getattr(Config, "TELEGRAM_CONNECT_TIMEOUT", 15.0)),
        )
        ping_timeout = max(1.0, float(getattr(Config, "TELEGRAM_HEARTBEAT_TIMEOUT", 8.0)))
        needs_connect = not client.is_connected()

        def record_healthy_connection(seconds: float) -> None:
            nonlocal reconnect_attempts
            if seconds >= stable_connection_seconds and reconnect_attempts:
                logger.info("✅ [Telegram] Kết nối ổn định sau %s lần thử", reconnect_attempts)
                reconnect_attempts = 0

        def reconnect_delay(attempt: int) -> float:
            exponential = min(
                reconnect_max_delay,
                reconnect_base_delay * (2 ** max(0, attempt - 1)),
            )
            return exponential + random.uniform(0.0, reconnect_jitter)

        while bot_state.is_running:
            try:
                if needs_connect:
                    if reconnect_attempts >= max_reconnect_attempts:
                        logger.critical(
                            "🛑 [Telegram] Hết giới hạn reconnect (%s lần)",
                            max_reconnect_attempts,
                        )
                        bot_state.is_running = False
                        return

                    reconnect_attempts += 1
                    delay = reconnect_delay(reconnect_attempts)
                    logger.warning(
                        "🔄 [Telegram] Mất kết nối — thử lần %s/%s sau %.1fs",
                        reconnect_attempts,
                        max_reconnect_attempts,
                        delay,
                    )
                    try:
                        await asyncio.wait_for(_shutdown_event.wait(), timeout=delay)
                    except asyncio.TimeoutError:
                        pass
                    if not bot_state.is_running or _shutdown_event.is_set():
                        break
                    if client.is_connected():
                        await asyncio.wait_for(client.disconnect(), timeout=connect_timeout)
                    await asyncio.wait_for(
                        client.connect(),
                        timeout=connect_timeout,
                    )
                    # PATCH_MARKER_2026-12-15-telegram-updates-p0: reconnect
                    # xong phải lấy difference cho khoảng mất kết nối.
                    if getattr(Config, "TELEGRAM_CATCH_UP", True):
                        await client.catch_up()
                        logger.info("[TelegramP0] reconnect catch-up enqueued")

                await wait_for_telegram_connection(
                    client, ping_timeout=ping_timeout, on_healthy=record_healthy_connection,
                    critical_tasks=[t for t in (_ingress_stage_task, _channel_poll_task) if t is not None],
                    shutdown_event=_shutdown_event,
                )
                needs_connect = True

            except asyncio.CancelledError:
                raise

            except AuthKeyDuplicatedError as e:
                logger.critical(
                    "🚨 [Telegram] AuthKeyDuplicated — dừng retry ngay: %s",
                    e,
                )
                bot_state.is_running = False
                try:
                    await client.disconnect()
                except Exception:
                    pass
                backup_corrupt_telegram_session()
                await send_auth_key_alert(e)
                raise SystemExit(78)

            except (TimeoutError, EOFError, OSError) as e:
                needs_connect = True
                if bot_state.is_running:
                    logger.warning("⚠️ [Telegram] Lỗi kết nối: %s: %s", type(e).__name__, e)

            except (AuthKeyUnregisteredError, SessionRevokedError, SessionExpiredError) as e:
                # FIX4: trước đây rơi vào nhánh "Lỗi không mong muốn" chung, không cảnh báo,
                # không sao lưu session. Dừng có chủ đích và chỉ rõ cách xử lý.
                logger.critical(
                    "🚨 [Telegram] Phiên bot đã bị Telegram huỷ/hết hạn (%s): %s. "
                    "Kiểm tra Telegram > Cài đặt > Thiết bị đang hoạt động; "
                    "nếu phiên bot không còn, xoá file .session và đăng nhập lại (SĐT + OTP).",
                    type(e).__name__, e,
                )
                bot_state.is_running = False
                try:
                    await client.disconnect()
                except Exception:
                    pass
                backup_corrupt_telegram_session()
                await send_auth_key_alert(e)
                raise SystemExit(78)

            except Exception as e:
                if get_shutdown_handler().shutdown_initiated:
                    # Ctrl+C / đóng cửa sổ CMD: receiver bị huỷ là bình thường, không
                    # phải lỗi. Thoát êm để mã thoát = 0 (run.bat không tự restart).
                    logger.info("🛑 [Telegram] Receiver dừng theo yêu cầu tắt bot (%s)", e)
                    bot_state.is_running = False
                    break
                logger.exception(
                    "❌ [Telegram] Lỗi không mong muốn — dừng bot, không retry: %s",
                    e,
                )
                bot_state.is_running = False
                raise SystemExit(1)

    except asyncio.CancelledError:
        if get_shutdown_handler().shutdown_initiated or not bot_state.is_running:
            logger.info("🛑 Đã hủy khởi động/chờ theo yêu cầu tắt bot")
            return
        raise

    except AuthKeyDuplicatedError as e:
        logger.critical(
            "🚨 [Telegram] AuthKeyDuplicated — dừng bot, không retry: %s",
            e,
        )
        bot_state.is_running = False
        try:
            await client.disconnect()
        except Exception:
            pass
        backup_corrupt_telegram_session()
        await send_auth_key_alert(e)
        # Giữ mã lỗi sau khi finally hoàn tất để run.bat/supervisor biết
        # đây là lỗi session cần xử lý thủ công, không phải shutdown bình thường.
        raise SystemExit(78)

    except Exception as e:
        logger.critical(f"❌ Critical: {e}\n{traceback.format_exc()}")
        raise SystemExit(1)
    finally:
        logger.info("\n🛑 Shutting down...")
        bot_state.is_running = False
        _ev_sd = locals().get("_shutdown_event")
        if _ev_sd is not None:
            _ev_sd.set()

        async def _cancel_and_wait(tasks, timeout_s: float = 2.0) -> None:
            alive = [t for t in tasks if t is not None and not t.done()]
            for t in alive:
                t.cancel()
            if alive:
                try:
                    await asyncio.wait_for(asyncio.gather(*alive, return_exceptions=True), timeout=timeout_s)
                except asyncio.TimeoutError:
                    pass

        # 1. Ngừng nguồn nhận tin mới (poll + Telethon socket) và xả nốt ingress vào SQLite.
        if _channel_poll_task is not None:
            await _cancel_and_wait([_channel_poll_task], timeout_s=2.0)
            _channel_poll_task = None
        # PATCH_MARKER_2026-12-15-telegram-push-p0
        if _push_registrar_task is not None and not _push_registrar_task.done():
            _push_registrar_task.cancel()
            await asyncio.gather(_push_registrar_task, return_exceptions=True)
            _push_registrar_task = None
        if _push_registrar is not None:
            try:
                await _push_registrar.unregister()
            except Exception as _push_exc:
                logger.warning("[PushP0] unregisterDevice lỗi: %s", type(_push_exc).__name__)
        if client is not None:
            try:
                if client.is_connected():
                    await asyncio.wait_for(client.disconnect(), timeout=3.0)
            except Exception as disc_err:
                logger.debug("⚠️ [Telegram] disconnect khi tắt lỗi (bỏ qua): %s", disc_err)
        if _ingress_stage is not None:
            try:
                drained = await _ingress_stage.drain(timeout=2.5)
                if not drained:
                    logger.warning("[Ingress] shutdown: còn %s events chưa xả hết", _ingress_stage.pending)
            except Exception:
                logger.exception("[Ingress] shutdown drain failed")
        if _ingress_stage_task is not None:
            await _cancel_and_wait([_ingress_stage_task], timeout_s=2.0)
            _ingress_stage_task = None

        # 2. Xả ngắn các queue đang xử lý dở (mọi timeout đều có trần cứng để không bao giờ treo).
        msg_drain_s = min(3.0, max(0.5, float(getattr(Config, "SHUTDOWN_MESSAGE_DRAIN_TIMEOUT", 3.0))))
        if message_queue is not None and not message_queue.empty():
            try:
                await asyncio.wait_for(message_queue.join(), timeout=msg_drain_s)
            except asyncio.TimeoutError:
                logger.warning(
                    "⚠️ Shutdown: message queue chưa drain hết (q=%s); giữ lại trong DurableInbox",
                    message_queue.qsize(),
                )
            except Exception as exc:
                logger.warning("⚠️ Shutdown: lỗi drain message queue: %s", exc)

        if _ocr_media_queues and any(not q.empty() for q in _ocr_media_queues.values()):
            try:
                await asyncio.wait_for(
                    asyncio.gather(*(queue.join() for queue in _ocr_media_queues.values())),
                    timeout=2.0,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "⚠️ Shutdown: OCR/media queue chưa drain hết (q=%s)",
                    sum(queue.qsize() for queue in _ocr_media_queues.values()),
                )
            except Exception as exc:
                logger.warning("⚠️ Shutdown: lỗi drain OCR/media queue: %s", exc)

        if _active_submit_tasks:
            submit_drain_s = min(
                8.0,
                max(1.0, float(getattr(Config, "SHUTDOWN_SUBMIT_DRAIN_TIMEOUT", 5.0))),
            )
            try:
                await asyncio.wait_for(
                    asyncio.gather(*list(_active_submit_tasks), return_exceptions=True),
                    timeout=submit_drain_s,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "⚠️ Shutdown: còn %s submit chưa xong sau %.1fs — hủy ngay để không treo",
                    len(_active_submit_tasks),
                    submit_drain_s,
                )
                await _cancel_and_wait(list(_active_submit_tasks), timeout_s=1.5)

        # 3. Hủy toàn bộ worker và tác vụ nền.
        global _inbox_drain_task
        domain_worker_tasks = [t for ws in _domain_workers.values() for t in ws]
        background_tasks = list(locals().get("_bg", set()))
        warmup_t = locals().get("_ocr_warmup_task")
        if warmup_t is not None:
            background_tasks.append(warmup_t)
        all_workers = (
            list(message_workers)
            + list(_ocr_media_workers)
            + ([_inbox_drain_task] if _inbox_drain_task is not None else [])
            + domain_worker_tasks
            + background_tasks
            + list(bot_state.bg_tasks)
        )
        await _cancel_and_wait(all_workers, timeout_s=2.5)
        _inbox_drain_task = None
        bot_state.bg_tasks.clear()

        try:
            await asyncio.wait_for(_stop_streaming_ocr_service(), timeout=3.0)
        except Exception as exc:
            logger.debug("⚠️ [OCR-STREAM] shutdown lỗi (bỏ qua): %s", exc)

        try:
            qm = get_queue_manager()
            if qm is not None:
                await asyncio.wait_for(qm.stop(), timeout=2.0)
        except Exception:
            pass

        # 4. Đóng các máy chủ HTTP cục bộ và kết nối Playwright/CDP (có timeout cứng).
        try:
            await asyncio.wait_for(stop_tampermonkey_bridge(), timeout=2.5)
        except Exception as tm_stop_err:
            logger.debug("⚠️ [TM-Bridge] shutdown lỗi (bỏ qua): %s", tm_stop_err)

        try:
            await asyncio.wait_for(stop_hybrid_harvester(), timeout=2.5)
        except Exception as hv_stop_err:
            logger.debug("⚠️ [HybridV5] shutdown lỗi (bỏ qua): %s", hv_stop_err)

        if _BROWSER_ENGINE_OK:
            browser_engine.shutdown()
            try:
                await asyncio.wait_for(browser_engine.cleanup_browsers(), timeout=3.5)
            except Exception as e:
                logger.debug(f"⚠️ [Browser] cleanup lỗi (bỏ qua): {e}")

        # 5. Xả nốt hàng đợi lịch sử, đóng SQLite rồi mới nhả ThreadPoolExecutor (wait=False chống treo).
        if _history_queue is not None and _history_writer_task is not None:
            try:
                await asyncio.wait_for(_history_queue.join(), timeout=3.0)
            except asyncio.TimeoutError:
                logger.warning("[History] Shutdown timeout; còn %s dòng chưa ghi hết", _history_queue.qsize())
            await _cancel_and_wait([_history_writer_task], timeout_s=1.5)

        global _durable_inbox
        if _durable_inbox is not None:
            try:
                _durable_inbox.close()
            except Exception:
                pass
            _durable_inbox = None

        if _systems and _systems.get("db"):
            try:
                _systems["db"].close()
            except Exception as exc:
                logger.debug("⚠️ [DB] cleanup lỗi (bỏ qua): %s", exc)

        try:
            shutdown_ocr_executor(wait=False, cancel_futures=True)
        except Exception as e:
            logger.debug(f"⚠️ [OCR] shutdown executor lỗi (bỏ qua): {e}")

        for executor_name, executor in (
            ("media", _MEDIA_EXECUTOR),
            ("db", _DB_EXECUTOR),
            ("inbox-ingress", _INBOX_INGRESS_EXECUTOR),
            ("inbox-state", _INBOX_STATE_EXECUTOR),
        ):
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except Exception as exc:
                logger.debug("⚠️ [%s executor] cleanup lỗi (bỏ qua): %s", executor_name, exc)

        try:
            build_daily_summary()
            build_final_summary()
        except Exception as sum_err:
            logger.debug("⚠️ [Summary] lỗi (bỏ qua): %s", sum_err)
        try:
            stop_monitoring()
        except Exception as e:
            logger.debug(f"⚠️ [Health] shutdown monitor lỗi (bỏ qua): {e}")
        stop_dashboard()
        get_shutdown_handler().notify_cleanup_done()
        logger.info("[Instance] SHUTDOWN_COMPLETE pid=%s run_id=%s", os.getpid(), run_id)
        logger.info("✅ Done")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n🛑 Stopped")