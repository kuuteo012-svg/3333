#!/usr/bin/env python3
"""
Logger setup cho Bot v11.0 - Gọn, sạch kiểu v7.5 + Làm mới log định kỳ mỗi 4-5 giờ (không tách file khi tắt/mở bot)
"""

import gzip
import logging
import logging.handlers
import os
import re
import sys
import shutil
import unicodedata
import threading
import time
from uuid import uuid4
from collections import OrderedDict
from contextvars import ContextVar
from dotenv import load_dotenv
from pathlib import Path

load_dotenv(Path(__file__).resolve().parent / ".env")

# ============================================================
# NHÃN NGỮ CẢNH (giữ tương thích đầy đủ với main_script.py v11.0)
# ============================================================
_log_context: ContextVar[str] = ContextVar("log_context", default="SYSTEM")


def set_log_context(tag: str):
    return _log_context.set(tag or "SYSTEM")


def reset_log_context(token) -> None:
    try:
        _log_context.reset(token)
    except Exception:
        pass


# PATCH_MARKER_2026-12-14-telethon-dc-diag-metric
_telethon_diag_client = None


def register_telethon_diag_client(client) -> None:
    """Đăng ký client để gắn nhãn DC vào cảnh báo đóng kết nối của Telethon.

    Chỉ đọc trạng thái đồng bộ (is_connected/session.dc_id/_borrowed_senders)
    tại thời điểm log; không gọi mạng, không đổi hành vi reconnect.
    """
    global _telethon_diag_client
    _telethon_diag_client = client


def _diag_connected(obj):
    try:
        fn = getattr(obj, "is_connected", None)
        return bool(fn()) if callable(fn) else None
    except Exception:
        return None


def _telethon_diag_snapshot() -> str:
    client = _telethon_diag_client
    if client is None:
        return "suspect=unknown_no_client main_dc=? main=? borrowed=-"
    try:
        main_dc = getattr(getattr(client, "session", None), "dc_id", None)
    except Exception:
        main_dc = None
    main_up = _diag_connected(client)
    if main_up is None:
        main_up = _diag_connected(getattr(client, "_sender", None))
    borrowed_parts = []
    borrowed_down = []
    try:
        borrowed = getattr(client, "_borrowed_senders", None) or {}
        items = list(borrowed.items()) if isinstance(borrowed, dict) else []
    except Exception:
        items = []
    for dc_id, pair in sorted(items, key=lambda kv: str(kv[0])):
        sender = pair[1] if isinstance(pair, (tuple, list)) and len(pair) > 1 else pair
        up = _diag_connected(sender)
        state = "up" if up is True else "down" if up is False else "?"
        borrowed_parts.append(f"{dc_id}:{state}")
        if up is False:
            borrowed_down.append(str(dc_id))
    if main_up is True and len(borrowed_down) == 1:
        suspect = f"borrowed_dc{borrowed_down[0]}"
    elif main_up is False and not borrowed_down:
        suspect = f"main_dc{main_dc}" if main_dc is not None else "main"
    elif borrowed_down:
        suspect = "ambiguous_down_" + ",".join(borrowed_down)
    elif main_up is True:
        suspect = "unknown_all_up"
    else:
        suspect = "unknown"
    main_state = "up" if main_up is True else "down" if main_up is False else "?"
    return (
        f"suspect={suspect} main_dc={main_dc if main_dc is not None else '?'} "
        f"main={main_state} borrowed={','.join(borrowed_parts) if borrowed_parts else '-'}"
    )


class TelethonConnectionDiagFilter(logging.Filter):
    """Gắn logger/DC nghi phạm vào cảnh báo đóng kết nối của Telethon.

    Telethon không đưa sender/DC vào LogRecord. Snapshot trạng thái main và
    borrowed sender ngay lúc cảnh báo giúp phân biệt kết nối chính với
    exported sender của media/DC phụ mà không cần bật DEBUG toàn cục.
    """

    _NEEDLES = ("Server closed the connection", "connection was closed")

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if not str(record.name).startswith("telethon"):
                return True
            msg = record.getMessage()
            if "[TelethonDiag " in msg:
                return True
            if not any(needle in msg for needle in self._NEEDLES):
                return True
            label = (
                f"[TelethonDiag logger={record.name} {_telethon_diag_snapshot()} "
                f"thread={record.threadName}] "
            )
            record.msg = label + msg
            record.args = ()
        except Exception:
            pass
        return True


def _install_telethon_diag_filter(handlers) -> None:
    for handler in handlers:
        if not any(isinstance(f, TelethonConnectionDiagFilter) for f in handler.filters):
            handler.addFilter(TelethonConnectionDiagFilter())


class ContextTagFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "RapidOCR":
            record.context_tag = "RAPIDOCR"
        else:
            record.context_tag = getattr(record, "site_tag", None) or _log_context.get()
        return True


def _slugify_for_filename(text: str) -> str:
    text = (text or "").replace("Đ", "D").replace("đ", "d")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^a-zA-Z0-9_.-]+", "_", text).strip("_")
    return text or "misc"


class PerChannelFileHandler(logging.Handler):
    def __init__(self, base_dir: str = "logs/channels", encoding: str = "utf-8", max_handlers: int = 64):
        super().__init__()
        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.encoding = encoding
        self._handlers: OrderedDict[str, logging.FileHandler] = OrderedDict()
        self._max_handlers = max(1, int(max_handlers))
        self._formatter = logging.Formatter(
            "[%(asctime)s] [%(levelname)s] %(message)s", datefmt="%d/%m/%Y %H:%M:%S"
        )

    def _get_file_handler(self, tag: str) -> logging.FileHandler:
        safe_tag = _slugify_for_filename(tag)
        handler = self._handlers.get(safe_tag)
        if handler is not None:
            self._handlers.move_to_end(safe_tag)
            return handler
        handler = logging.FileHandler(
            self.base_dir / f"{safe_tag}.log", encoding=self.encoding
        )
        handler.setFormatter(self._formatter)
        self._handlers[safe_tag] = handler
        while len(self._handlers) > self._max_handlers:
            _, old_handler = self._handlers.popitem(last=False)
            try:
                old_handler.close()
            except Exception:
                pass
        return handler

    def emit(self, record: logging.LogRecord) -> None:
        tag = getattr(record, "context_tag", "SYSTEM")
        if not tag or tag == "SYSTEM":
            return
        try:
            self._get_file_handler(tag).emit(record)
        except Exception:
            self.handleError(record)

    def close(self) -> None:
        for handler in self._handlers.values():
            try:
                handler.close()
            except Exception:
                pass
        super().close()


# Ép UTF-8 trên Windows CMD
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def _get_int_env(key: str, default: int) -> int:
    try:
        v = os.getenv(key)
        return int(v) if v is not None and str(v).strip() != "" else default
    except Exception:
        return default


def _get_bool_env(key: str, default: bool) -> bool:
    v = os.getenv(key)
    if v is None or str(v).strip() == "":
        return default
    return str(v).strip().lower() in ("true", "1", "yes", "y", "on")


DEBUG_VERBOSE_MODE = os.getenv("DEBUG_VERBOSE_MODE", "false").lower() == "true"
LOG_FILE = os.getenv("LOG_FILE", "logs/bot_activity.log")
LOG_DIR = os.getenv("LOG_DIR", "logs")
LOG_ROTATION_BACKUP_COUNT = _get_int_env("LOG_ROTATION_BACKUP_COUNT", 1)
LOG_USE_UTC = _get_bool_env("LOG_USE_UTC", False)
CONSOLE_LOG_LEVEL = os.getenv("CONSOLE_LOG_LEVEL", "INFO").upper()
FILE_LOG_LEVEL = os.getenv("FILE_LOG_LEVEL", "INFO").upper()
LOG_ROTATION_MAX_BYTES = _get_int_env("LOG_ROTATION_MAX_BYTES", 10 * 1024 * 1024)
LOG_ROTATION_BACKUP_COUNT_SIZE = _get_int_env("LOG_ROTATION_BACKUP_COUNT", 1)
CONSOLE_COLOR = _get_bool_env("CONSOLE_COLOR", True)
CONSOLE_SUMMARY_ONLY = _get_bool_env("CONSOLE_SUMMARY_ONLY", True)
PER_CHANNEL_LOGS_ENABLED = _get_bool_env("PER_CHANNEL_LOGS_ENABLED", False)
CLEAN_FILE_LOG = _get_bool_env("CLEAN_FILE_LOG", True)
# Tắt hẳn việc tách file log mỗi lần tắt/mở bot; chỉ làm mới định kỳ theo LOG_REFRESH_HOURS
FRESH_LOG_ON_START = _get_bool_env("FRESH_LOG_ON_START", False)
LOG_REFRESH_HOURS = max(1, _get_int_env("LOG_REFRESH_HOURS", 4))
LOG_MAX_LINES = _get_int_env("LOG_MAX_LINES", 0)


def _enable_windows_ansi() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except Exception:
        pass


def _archive_previous_log_on_start(log_file: str) -> None:
    """Chỉ chạy nếu người dùng chủ động bật FRESH_LOG_ON_START=true (mặc định tắt)."""
    if not FRESH_LOG_ON_START:
        return
    try:
        src = Path(log_file)
        if not src.exists() or src.stat().st_size == 0:
            return
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(src.stat().st_mtime))
        prev = src.with_name(f"{src.stem}_session_{stamp}_{uuid4().hex[:8]}{src.suffix}")
        src.rename(prev)
    except Exception:
        pass


CONSOLE_SKIP_PHRASES = [
    "Error processing line",
    "Remainder of file ignored",
    "protobuf",
    "NoneType",
    "loader",
    "MESSAGE RAW",
    "text_len=",
    "Stealth JS loaded",
    "add_init_script",
    "Cannot setup route",
    "TabPool:",
    "tab riêng (persistent)",
    "Chat ",
    " not in config",
    "Cleanup done",
    "Cleanup error",
    "browser_minimize error",
    "notify_admin",
    "history_writer",
    "Cannot write code history",
    "Cannot enqueue",
    "History queue",
    "⚠️ auto_solve error",
    "⚠️ Error finding input",
    "popup không mong đợi",
    "Đóng 0 popup",
    "TASK CANCELLED",
    "⏭️ Chat",
    "nspkg",
    "[HANDLER]",
    "[HANDLER-EDIT]",
    "🔔",
    "Browser-Watchdog] Tất cả tab OK",
    "Telegram session OK",
    "Đã kết nối — dùng context hiện có",
    "🗂️ Tab-",
    "Worker #",
    "Edge restored",
    "Scrolled to input fields",
    "Clicked domain-specific button",
    "✅ [Telegram channel]",
    "[Telegram accepted]",
    "[Domain-Worker#",
    "[Startup]",
    "[TabPool-Memory]",
    "[Heartbeat]",
    "[EXTRACT]",
    "[SUBMIT_STAGE]",
    "[HI88-LINK]",
    "[SPOILER]",
    "[PLAIN-TEXT]",
    "[EXTRACT-MERGED]",
    "[MARKER]",
    "⌨️ Đang nhập |",
    "⚡ [DirectAPI|",
    "[METRIC] submit",
    "— không retry",
    "────────────────",
]


class CleanFileFilter(logging.Filter):
    """Giữ đúng các dòng quan trọng (nhận tin, bóc mã, submit, kết quả), ẩn spam."""

    SKIP_EXACT = (
        "💓 ",
        "[Telegram accepted]",
        # [METRIC] submit KHÔNG được ẩn: đây là nguồn số đo baseline (baseline_report.py).
        "⌨️ Đang nhập |",
        "🚀 [Browser|",
        "⚡ [DirectAPI|",
        "📥 Đã phân luồng |",
        "📥 [IMG] 1 code |",
        "👷 OCR/media worker",
        "🔒 Spoiler:",
        "🎯 Plain-text:",
        "🎯 [PLAIN-TEXT]",
        "🎯 [EXTRACT-MERGED]",
        "🎯 [BOT-LIST]",
        "⚡ [OCR-STREAM] phát ngay",
        "📥 [Rx] backfill hoàn tất",
        "— không retry",
        "⏭️ [KJC] Không phát hiện code",
        "media/OCR không được phép",
        "[TabPool] ",
        "☀️ [DirectAPI-Keepalive]",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        if DEBUG_VERBOSE_MODE or not CLEAN_FILE_LOG:
            return True
        if record.name == "RapidOCR" and record.levelno < logging.ERROR:
            return False
        try:
            msg = record.getMessage()
        except Exception:
            return True
        # PATCH_MARKER_2026-12-14-telethon-dc-diag-metric: metric là nguồn số đo,
        # không để bất kỳ quy tắc lọc spam nào nuốt mất dòng này.
        if "[METRIC] submit" in msg or "[TelethonDiag " in msg:
            return True
        if msg.startswith(("[S8-SpoilerDiag]", "[SpoilerDiag]")):
            return True
        if ("[Rx-Stat]" in msg and "timeout=0 lỗi=0 flood=0" in msg
                and "push_seen=0 push_accepted=0 poll_accepted=0(fast=0) channel_diff=0 trùng=0" in msg):
            return False
        if any(p in msg for p in self.SKIP_EXACT):
            return False
        if ("→ FAILED" in msg or "→ SUCCESS" in msg or "→ NO_RESULT" in msg) and "#" in msg and "]" in msg:
            return False
        return True


class BatchSeparatorFormatter(logging.Formatter):
    """Chèn 1 đường kẻ mỏng gọn mắt trước mỗi đợt tin nhắn mới."""

    _START_MARKERS = ("📨 Nhận tin |", "🎞️ OCR nhận ")

    def __init__(self, fmt: str, datefmt: str | None = None):
        super().__init__(fmt, datefmt=datefmt)
        self._last_batch_at: float = 0.0
        self._last_batch_tag: str = ""
        self._lock = threading.Lock()

    def format(self, record: logging.LogRecord) -> str:
        line = super().format(record)
        try:
            msg = record.getMessage()
        except Exception:
            return line
        if any(m in msg for m in self._START_MARKERS):
            now = time.monotonic()
            tag = getattr(record, "context_tag", "SYSTEM")
            with self._lock:
                need_sep = (tag != self._last_batch_tag) or (now - self._last_batch_at >= 2.0)
                self._last_batch_at = now
                self._last_batch_tag = tag
            if need_sep:
                return f"\n{'─' * 60}\n{line}"
        return line


class CleanConsoleFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        if ("→ FAILED" in msg or "→ SUCCESS" in msg or "→ NO_RESULT" in msg) and "#" in msg and "]" in msg:
            return False
        for phrase in CONSOLE_SKIP_PHRASES:
            if phrase in msg:
                return False
        return True


class ConsoleSummaryFilter(logging.Filter):
    INFO_SIGNALS = (
        "[S8-SpoilerDiag]",
        "[SpoilerDiag]",
        "[LLWIN-KT]",
        "[TM-Bridge]",
        # PATCH_MARKER_2026-12-15-console-diag-visibility: các dòng INFO
        # chẩn đoán phải hiện trên console, không chỉ nằm trong file log.
        "[HOT]",
        "[RxAge]",
        "[RxAgeChannel]",
        "[Rx-Stat]",
        "[PushP0]",
        "[TelegramP0]",
        "[SpoilerLatency]",
        "[URL-AUTO",  # PATCH_MARKER_2026-12-15-url-auto-learn
        "✅ BOT READY",
        "workers started",
        "[RX-IGNORE]",
        "🤖 BOT RUNNING",
        "🗓️ Ngày mới",
        "📨 Nhận tin |",
        "🎞️ OCR nhận ",
        "⚡ OCR bắn ngay",
        "✅ Đã nhận code",
        "🚀 [Browser] SUBMIT",
        "SUCCESS",
        "FAILED",
        "NO_RESULT",
        "NO RESULT",
        "PENDING_VERIFICATION",
        "SITE_UI_CHANGED",
        "INFRA_FAILURE",
        "ACCOUNT_BLOCKED",
        "RATE_LIMIT",
        "Cloudflare=passed",
        "Cloudflare=pending",
        "đã bấm nút Xác thực",
        "✅ Session:",
        "[TabPool] Đã gán",
        "domain workers",
        "TẮT BOT AN TOÀN",
        "TAT BOT AN TOAN",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        if not CONSOLE_SUMMARY_ONLY or record.levelno >= logging.WARNING:
            return True
        try:
            message = record.getMessage()
        except Exception:
            return True
        return any(signal in message for signal in self.INFO_SIGNALS)


class ConsoleRepeatFilter(logging.Filter):
    WINDOW_SECONDS = 5.0

    def __init__(self) -> None:
        super().__init__()
        self._last_seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno != logging.WARNING:
            return True
        try:
            message = record.getMessage()
        except Exception:
            return True
        if not any(marker in message for marker in ("Turnstile", "PENDING_VERIFICATION")):
            return True
        now = time.monotonic()
        with self._lock:
            previous = self._last_seen.get(message, 0.0)
            self._last_seen[message] = now
            if len(self._last_seen) > 256:
                cutoff = now - self.WINDOW_SECONDS
                self._last_seen = {k: v for k, v in self._last_seen.items() if v >= cutoff}
        return now - previous >= self.WINDOW_SECONDS


class ColoredFormatter(logging.Formatter):
    LEVEL_COLORS = {
        'DEBUG':    '\033[90m',
        'INFO':     '\033[32m',
        'WARNING':  '\033[33m',
        'ERROR':    '\033[31m',
        'CRITICAL': '\033[1;97;41m',
    }
    RESET = '\033[0m'
    ICONS = {
        'DEBUG':    '·',
        'INFO':     '✓',
        'WARNING':  '!',
        'ERROR':    '✗',
        'CRITICAL': '!!',
    }
    IMPORTANT_STYLES = [
        ("SUCCESS", '\033[1;30;42m'),
        ("FAILED", '\033[1;97;41m'),
        ("Too Many Requests", '\033[1;30;43m'),
    ]

    def format(self, record: logging.LogRecord) -> str:
        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg)

        color = self.LEVEL_COLORS.get(record.levelname, "") if record.levelname in ("WARNING", "ERROR", "CRITICAL") else ""
        for keyword, style in self.IMPORTANT_STYLES:
            if keyword in msg:
                color = style
                break

        icon = self.ICONS.get(record.levelname, ' ')
        rec = logging.makeLogRecord(record.__dict__)
        rec.levelname = icon
        line = super().format(rec)

        if not CONSOLE_COLOR or not color:
            return line
        return f"{color}{line}{self.RESET}"


class LineLimitTimedRotatingFileHandler(logging.handlers.TimedRotatingFileHandler):
    """Tự làm mới file log định kỳ mỗi LOG_REFRESH_HOURS giờ (chỉ giữ 1 bản *_prev.log cho nhẹ, không tách file khi shutdown)."""

    def __init__(self, *args, max_lines: int = 0, refresh_hours: int = 4, **kwargs):
        self.max_lines = max(0, int(max_lines))
        self.refresh_hours = max(1, int(refresh_hours))
        super().__init__(*args, **kwargs)
        self._line_count = self._count_existing_lines()

    def _count_existing_lines(self) -> int:
        try:
            p = Path(self.baseFilename)
            if not p.exists() or p.stat().st_size == 0:
                return 0
            with p.open("rb") as f:
                return sum(chunk.count(b"\n") for chunk in iter(lambda: f.read(65536), b""))
        except Exception:
            return 0

    def _open_truncate(self):
        return open(
            self.baseFilename,
            "w",
            encoding=self.encoding,
            errors=getattr(self, "errors", None),
        )

    def _archive_previous_log(self, prev: Path) -> None:
        """Nén bản _prev.log sắp bị ghi đè vào <thư mục log>/archive/ và xoá bản nén
        cũ hơn LOG_ARCHIVE_KEEP_DAYS ngày (mặc định 7; đặt 0 để tắt). Không bao giờ ném lỗi."""
        try:
            keep_days = _get_int_env("LOG_ARCHIVE_KEEP_DAYS", 7)
            if keep_days <= 0:
                return
            arch_dir = prev.parent / "archive"
            base = prev.stem[:-5] if prev.stem.endswith("_prev") else prev.stem
            if prev.exists() and prev.stat().st_size > 0:
                mtime = prev.stat().st_mtime
                arch_dir.mkdir(parents=True, exist_ok=True)
                stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(mtime))
                dest = arch_dir / f"{base}_{stamp}.log.gz"
                n = 1
                while dest.exists():
                    dest = arch_dir / f"{base}_{stamp}_{n}.log.gz"
                    n += 1
                tmp = dest.with_name(dest.name + ".tmp")
                with prev.open("rb") as fin, gzip.open(tmp, "wb", compresslevel=6) as fout:
                    shutil.copyfileobj(fin, fout)
                os.replace(tmp, dest)
                os.utime(dest, (mtime, mtime))  # tuổi bản nén = thời điểm đoạn log kết thúc
            if arch_dir.exists():
                cutoff = time.time() - keep_days * 86400
                for old in arch_dir.glob(f"{base}_*.log.gz"):
                    try:
                        if old.stat().st_mtime < cutoff:
                            old.unlink()
                    except OSError:
                        pass
        except Exception:
            pass

    def _refresh_log_file(self, reason: str) -> None:
        if self.stream:
            try:
                self.stream.flush()
            except Exception:
                pass
            try:
                self.stream.close()
            except Exception:
                pass
            self.stream = None

        src = Path(self.baseFilename)
        prev = src.with_name(f"{src.stem}_prev{src.suffix}")
        archived_name = ""
        truncated_in_place = False
        self._archive_previous_log(prev)  # lưu đoạn cũ trước khi bị ghi đè

        try:
            if src.exists() and src.stat().st_size > 0:
                os.replace(src, prev)
                archived_name = prev.name
        except OSError:
            try:
                shutil.copy2(src, prev)
                archived_name = prev.name
            except Exception:
                pass
            truncated_in_place = True

        self.stream = self._open_truncate() if truncated_in_place else self._open()
        self._line_count = 0

        ts = time.strftime("%d/%m/%Y %H:%M:%S", time.gmtime() if self.utc else time.localtime())
        note = (
            f"[{ts}] [INFO] 🔄 Đã làm mới file log ({reason})"
            + (f" — bản cũ: {archived_name}" if archived_name else "")
            + self.terminator
        )
        try:
            self.stream.write(note)
            self.stream.flush()
            self._line_count = note.count("\n")
        except Exception:
            pass

    def doRollover(self) -> None:
        current_time = int(time.time())
        self._refresh_log_file(f"định kỳ mỗi {self.refresh_hours} giờ")
        new_rollover_at = self.computeRollover(current_time)
        while new_rollover_at <= current_time:
            new_rollover_at += self.interval
        self.rolloverAt = new_rollover_at

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if self.shouldRollover(record):
                self.doRollover()
            msg = self.format(record)
            added_lines = msg.count("\n") + 1
            if self.max_lines > 0 and self._line_count > 0 and (self._line_count + added_lines) > self.max_lines:
                self._refresh_log_file(f"đạt {self.max_lines} dòng")
            if self.stream is None:
                self.stream = self._open()
            self.stream.write(msg + self.terminator)
            self.flush()
            self._line_count += added_lines
            if self.max_lines > 0 and self._line_count >= self.max_lines:
                self._refresh_log_file(f"đạt {self.max_lines} dòng")
        except Exception:
            self.handleError(record)


def _ensure_log_dir(path: str):
    try:
        Path(path).mkdir(parents=True, exist_ok=True)
    except Exception:
        pass


def setup_logger() -> logging.Logger:
    _ensure_log_dir(LOG_DIR)
    log_parent = str(Path(LOG_FILE).expanduser().parent)
    if log_parent not in ("", "."):
        _ensure_log_dir(log_parent)

    _archive_previous_log_on_start(LOG_FILE)

    if CONSOLE_COLOR:
        _enable_windows_ansi()

    logger = logging.getLogger("bot_logger")
    if logger.handlers:
        _install_telethon_diag_filter(logger.handlers)
        return logger

    logger.setLevel(logging.DEBUG)

    # Console handler — gọn kiểu v7.5: [HH:MM:SS] icon message
    console_handler = logging.StreamHandler()
    try:
        console_level = getattr(logging, CONSOLE_LOG_LEVEL, logging.INFO)
    except Exception:
        console_level = logging.INFO

    if DEBUG_VERBOSE_MODE:
        console_handler.setLevel(logging.DEBUG)
        console_handler.setFormatter(ColoredFormatter('[%(asctime)s] [%(levelname)s] %(message)s', datefmt='%H:%M:%S'))
        logger.warning("🔊 DEBUG_VERBOSE_MODE=true — console filter TẮT, hiện mọi log")
    else:
        console_handler.setLevel(console_level)
        console_handler.addFilter(CleanConsoleFilter())
        console_handler.addFilter(ConsoleSummaryFilter())
        console_handler.addFilter(ConsoleRepeatFilter())
        console_handler.setFormatter(ColoredFormatter('[%(asctime)s] %(levelname)s %(message)s', datefmt='%H:%M:%S'))

    console_handler.addFilter(ContextTagFilter())
    logger.addHandler(console_handler)

    # File handler — chỉ làm mới định kỳ mỗi LOG_REFRESH_HOURS giờ (mặc định 4h), không tách file khi shutdown
    file_fmt = BatchSeparatorFormatter(
        '[%(asctime)s] [%(levelname)s] %(message)s',
        datefmt='%d/%m/%Y %H:%M:%S',
    )
    try:
        file_handler = LineLimitTimedRotatingFileHandler(
            filename=LOG_FILE,
            when="H",
            interval=LOG_REFRESH_HOURS,
            backupCount=LOG_ROTATION_BACKUP_COUNT,
            encoding="utf-8",
            utc=LOG_USE_UTC,
            max_lines=LOG_MAX_LINES,
            refresh_hours=LOG_REFRESH_HOURS,
        )
        file_handler.setLevel(getattr(logging, FILE_LOG_LEVEL, logging.INFO))
        file_handler.setFormatter(file_fmt)
        file_handler.addFilter(ContextTagFilter())
        file_handler.addFilter(CleanFileFilter())
        logger.addHandler(file_handler)
    except Exception:
        rf = logging.handlers.RotatingFileHandler(
            LOG_FILE,
            maxBytes=LOG_ROTATION_MAX_BYTES,
            backupCount=LOG_ROTATION_BACKUP_COUNT_SIZE,
            encoding="utf-8",
        )
        rf.setLevel(getattr(logging, FILE_LOG_LEVEL, logging.INFO))
        rf.setFormatter(file_fmt)
        rf.addFilter(ContextTagFilter())
        rf.addFilter(CleanFileFilter())
        logger.addHandler(rf)

    if PER_CHANNEL_LOGS_ENABLED:
        try:
            channel_handler = PerChannelFileHandler(base_dir=os.path.join(LOG_DIR, "channels"))
            channel_handler.setLevel(logging.INFO)
            channel_handler.addFilter(ContextTagFilter())
            channel_handler.addFilter(CleanConsoleFilter())
            logger.addHandler(channel_handler)
        except Exception as e:
            logger.warning(f"⚠️ Không khởi tạo được log riêng theo kênh: {e}")

    _install_telethon_diag_filter(logger.handlers)
    telethon_logger = logging.getLogger("telethon")
    for handler in logger.handlers:
        if isinstance(handler, logging.FileHandler):
            telethon_logger.addHandler(handler)
    telethon_logger.propagate = False
    if not DEBUG_VERBOSE_MODE:
        try:
            _tl = getattr(logging, os.getenv("TELETHON_LOG_LEVEL", "WARNING").strip().upper(), logging.WARNING)
            telethon_logger.setLevel(_tl if isinstance(_tl, int) else logging.WARNING)
            logging.getLogger("asyncio").setLevel(logging.WARNING)
            logging.getLogger("urllib3").setLevel(logging.WARNING)
            logging.getLogger("playwright").setLevel(logging.WARNING)
        except Exception:
            pass

    try:
        class _TelethonFloodForwarder(logging.Handler):
            def emit(self, record):
                try:
                    msg = record.getMessage()
                    if "flood wait" in msg.lower():
                        logger.warning("⏳ [Telethon] %s", msg)
                    elif record.levelno >= telethon_logger.level:
                        telethon_logger.handle(record)
                except Exception:
                    pass

        _flood_log = logging.getLogger("telethon.client.users")
        _flood_log.setLevel(logging.INFO)
        _flood_log.propagate = False
        _flood_log.addHandler(_TelethonFloodForwarder(level=logging.INFO))
    except Exception:
        pass

    logger.propagate = False
    return logger


logger = setup_logger()

_rapidocr_logger = logging.getLogger("RapidOCR")
_rapidocr_file_handlers = [handler for handler in logger.handlers if isinstance(handler, logging.FileHandler)]
if _rapidocr_file_handlers:
    for _handler in tuple(_rapidocr_logger.handlers):
        if isinstance(_handler, logging.StreamHandler) and not isinstance(_handler, logging.FileHandler):
            _rapidocr_logger.removeHandler(_handler)
    for _handler in _rapidocr_file_handlers:
        _rapidocr_logger.addHandler(_handler)
    _rapidocr_logger.propagate = False
if not DEBUG_VERBOSE_MODE:
    _rapidocr_logger.setLevel(logging.ERROR)


class _RapidOCRQuietFilter(logging.Filter):
    """Chỉ cho RapidOCR ghi từ ERROR trở lên khi không bật DEBUG_VERBOSE_MODE.

    `setLevel(ERROR)` ở trên bị RapidOCR ghi đè về INFO khi thư viện được import muộn
    (lần tạo engine OCR đầu tiên, sau khi logger_setup đã chạy). Bộ lọc gắn vào logger
    thì không bị `setLevel` làm mất, nên thông báo 'The text detection result is empty'
    (ảnh không có chữ - bình thường) không còn tràn vào log.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return DEBUG_VERBOSE_MODE or record.levelno >= logging.ERROR


class _TelethonOldMessageFilter(logging.Filter):
    """Bỏ thông báo 'Server sent a very old message ... ignoring' của Telethon.

    Đây là cảnh báo vô hại khi Telegram gửi lại tin cũ (Telethon tự bỏ qua). Chỉ lọc đúng
    câu này; mọi cảnh báo khác của Telethon vẫn được ghi.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if DEBUG_VERBOSE_MODE:
            return True
        try:
            return "very old message" not in record.getMessage()
        except Exception:
            return True


if not any(isinstance(f, _RapidOCRQuietFilter) for f in _rapidocr_logger.filters):
    _rapidocr_logger.addFilter(_RapidOCRQuietFilter())
_telethon_state_logger = logging.getLogger("telethon.network.mtprotostate")
if not any(isinstance(f, _TelethonOldMessageFilter) for f in _telethon_state_logger.filters):
    _telethon_state_logger.addFilter(_TelethonOldMessageFilter())