"""
⚙️ CẤU HÌNH BOT — BROWSER-ONLY
Browser là route duy nhất; không gửi code qua HTTP API.
"""

import logging
import os
from pathlib import Path
from dotenv import load_dotenv
from instance_guard import DEFAULT_PORT
from urllib.parse import urlparse
from functools import lru_cache

load_dotenv(Path(__file__).resolve().parent / ".env")


def get_int_env(key: str, default: int) -> int:
    value = os.getenv(key)
    if value is None or str(value).strip() == "":
        return default
    try:
        return int(value)
    except Exception:
        return default


def get_float_env(key: str, default: float) -> float:
    value = os.getenv(key)
    if value is None or str(value).strip() == "":
        return default
    try:
        return float(value)
    except Exception:
        return default


def get_bool_env(key: str, default: bool) -> bool:
    value = os.getenv(key)
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() in ("true", "1", "yes", "y", "on")


def get_int_list_env(key: str, default: tuple[int, ...]) -> tuple[int, ...]:
    """Read comma-separated Telegram chat IDs, ignoring malformed values."""
    value = os.getenv(key)
    if value is None or not str(value).strip():
        return tuple(default)
    result = []
    for item in str(value).split(","):
        try:
            result.append(int(item.strip()))
        except (TypeError, ValueError):
            continue
    return tuple(dict.fromkeys(result)) or tuple(default)


_SESSION_PREFIX = "SESSION_NAME="


def normalize_session_name(raw) -> tuple[str, bool]:
    """Bỏ tiền tố "SESSION_NAME=" bị ghi lặp trong .env (vd SESSION_NAME=SESSION_NAME=abc).

    Trả về (tên session đã làm sạch, có bị lặp tiền tố hay không).
    """
    value = str(raw or "").strip().strip("\"'").strip()
    prefixed = False
    while value.upper().startswith(_SESSION_PREFIX):
        value = value[len(_SESSION_PREFIX):].strip().strip("\"'").strip()
        prefixed = True
    return (value or "session_bot"), prefixed


class Config:
    # Plain console logging is the default display while the live UI is disabled.
    DASHBOARD_ENABLED = get_bool_env("DASHBOARD_ENABLED", False)
    # QQ88 is paused by default; change QQ88_ENABLED=true and restart to resume.
    QQ88_ENABLED = get_bool_env("QQ88_ENABLED", False)
    # QQ88 chạy song song trên nhiều tab cùng tangquaqq88.com.
    # Mỗi tab giữ watcher xác minh riêng; bot không tự giải CAPTCHA.
    QQ88_PARALLEL_SLOTS = max(1, min(4, get_int_env("QQ88_PARALLEL_SLOTS", 2)))
    # v4.3 full-parity: hai tab QQ88 phải fill xong cùng mã trước khi cùng submit.
    QQ88_SYNC_BARRIER = get_bool_env("QQ88_SYNC_BARRIER", True)
    QQ88_SYNC_BARRIER_TIMEOUT_SECONDS = max(1.0, get_float_env("QQ88_SYNC_BARRIER_TIMEOUT_SECONDS", 5.0))

    # Tampermonkey Bridge (phục vụ QQ88, 78WIN, F168, FLY88, F8BET qua http://127.0.0.1:1942)
    TAMPERMONKEY_BRIDGE_ENABLED = get_bool_env("TAMPERMONKEY_BRIDGE_ENABLED", True)
    TAMPERMONKEY_BRIDGE_HOST = os.getenv("TAMPERMONKEY_BRIDGE_HOST", "127.0.0.1").strip() or "127.0.0.1"
    TAMPERMONKEY_BRIDGE_PORT = get_int_env("TAMPERMONKEY_BRIDGE_PORT", 1942)
    TAMPERMONKEY_BRIDGE_KEY = os.getenv("TAMPERMONKEY_BRIDGE_KEY", "").strip()
    TAMPERMONKEY_BRIDGE_DOMAINS = tuple(
        item.strip().lower()
        for item in os.getenv(
            "TAMPERMONKEY_BRIDGE_DOMAINS",
            "tangquaqq88.com,code78k.online,f168km.info,fly88code.com,f8bet9.co",
        ).split(",")
        if item.strip()
    )

    # ==========================================
    # 🌐 CHROME 2 PROFILE SÁT NHAU CHO NHÓM TAMPERMONKEY BRIDGE (78WIN, F168, FLY88, F8BET)
    # ==========================================
    SEVEN8WIN_ENABLED = get_bool_env("SEVEN8WIN_ENABLED", True)
    F168_ENABLED = get_bool_env("F168_ENABLED", True)
    FLY88_ENABLED = get_bool_env("FLY88_ENABLED", True)
    F8BET_ENABLED = get_bool_env("F8BET_ENABLED", True)

    CHROME_BRIDGE_AUTO_OPEN_ON_CODE = get_bool_env(
        "CHROME_BRIDGE_AUTO_OPEN_ON_CODE",
        get_bool_env("SEVEN8WIN_AUTO_OPEN_CHROME_ON_CODE", True),
    )
    CHROME_BRIDGE_DOMAINS = tuple(
        item.strip().lower()
        for item in os.getenv(
            "CHROME_BRIDGE_DOMAINS",
            "code78k.online,f168km.info,fly88code.com,f8bet9.co",
        ).split(",")
        if item.strip()
    )
    CHROME_BRIDGE_EXE = os.getenv(
        "CHROME_BRIDGE_EXE",
        os.getenv("SEVEN8WIN_CHROME_EXE", r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    ).strip()
    CHROME_BRIDGE_USER_DATA_DIR = os.getenv(
        "CHROME_BRIDGE_USER_DATA_DIR",
        os.getenv("SEVEN8WIN_CHROME_USER_DATA_DIR", r"C:\Users\PC\AppData\Local\Google\Chrome\User Data"),
    ).strip()
    # 2 profile Chrome riêng biệt mở sát nhau (cột 1 = cửa sổ Trái, cột 2 = cửa sổ Phải)
    CHROME_BRIDGE_PROFILES = tuple(
        item.strip()
        for item in os.getenv("CHROME_BRIDGE_PROFILES", "Profile 3,Profile 4").split(",")
        if item.strip()
    )
    CHROME_BRIDGE_WINDOW_GEOMETRY = (
        os.getenv("CHROME_BRIDGE_WINDOW_GEOMETRY", os.getenv("SEVEN8WIN_WINDOW_GEOMETRY", "520x620")).strip()
        or "520x620"
    )
    CHROME_BRIDGE_CONNECT_WAIT_SECONDS = max(
        5.0,
        get_float_env(
            "CHROME_BRIDGE_CONNECT_WAIT_SECONDS",
            get_float_env("SEVEN8WIN_CHROME_CONNECT_WAIT_SECONDS", 18.0),
        ),
    )
    # Tùy chọn gán cứng profile riêng theo từng site (để trống = dùng chung CHROME_BRIDGE_PROFILES theo thứ tự tài khoản)
    SEVEN8WIN_ACCOUNT_PROFILES = os.getenv("SEVEN8WIN_ACCOUNT_PROFILES", "").strip()
    F168_ACCOUNT_PROFILES = os.getenv("F168_ACCOUNT_PROFILES", "").strip()
    FLY88_ACCOUNT_PROFILES = os.getenv("FLY88_ACCOUNT_PROFILES", "").strip()
    F8BET_ACCOUNT_PROFILES = os.getenv("F8BET_ACCOUNT_PROFILES", "").strip()

    # Tùy chỉnh lọc mã 78WIN (2 ký tự đặc biệt)
    SEVEN8WIN_STRIP_SPECIAL_CHARS = get_bool_env("SEVEN8WIN_STRIP_SPECIAL_CHARS", True)
    SEVEN8WIN_OCR_MIN_SPECIAL_CHARS = max(1, get_int_env("SEVEN8WIN_OCR_MIN_SPECIAL_CHARS", 2))
    SEVEN8WIN_OCR_MIN_LENGTH = max(4, get_int_env("SEVEN8WIN_OCR_MIN_LENGTH", 6))
    SEVEN8WIN_OCR_MAX_LENGTH = max(6, get_int_env("SEVEN8WIN_OCR_MAX_LENGTH", 15))
    SEVEN8WIN_MAX_OCR_VIDEO_MB = get_float_env("SEVEN8WIN_MAX_OCR_VIDEO_MB", 50.0)
    TAMPERMONKEY_BRIDGE_PICKUP_TIMEOUT_SECONDS = get_float_env(
        "TAMPERMONKEY_BRIDGE_PICKUP_TIMEOUT_SECONDS", 5.0
    )
    TAMPERMONKEY_BRIDGE_JOB_TIMEOUT_SECONDS = get_float_env(
        "TAMPERMONKEY_BRIDGE_JOB_TIMEOUT_SECONDS", 110.0
    )

    # ==========================================
    # ⚡ HYBRID v5.2 TURNSTILE HARVESTER & COOKIE SYNC (7 sites × 8 tokens)
    # Đồng bộ bắn song song RIÊNG các mã của cùng 1 tin nhắn (không chờ chéo kênh)
    # ==========================================
    HYBRID_HARVESTER_ENABLED = get_bool_env("HYBRID_HARVESTER_ENABLED", True)
    HYBRID_HARVESTER_HOST = os.getenv("HYBRID_HARVESTER_HOST", "127.0.0.1").strip() or "127.0.0.1"
    HYBRID_HARVESTER_PORT = get_int_env("HYBRID_HARVESTER_PORT", 5000)
    HYBRID_HARVESTER_TARGET_TOKENS = max(1, get_int_env("HYBRID_HARVESTER_TARGET_TOKENS", 8))
    HYBRID_HARVESTER_TOKEN_TTL_SECONDS = max(60.0, get_float_env("HYBRID_HARVESTER_TOKEN_TTL_SECONDS", 150.0))
    HYBRID_HARVESTER_HTTP_TIMEOUT_SECONDS = max(3.0, get_float_env("HYBRID_HARVESTER_HTTP_TIMEOUT_SECONDS", 8.5))
    HYBRID_HARVESTER_MAX_CONCURRENT_PER_DOMAIN = max(1, get_int_env("HYBRID_HARVESTER_MAX_CONCURRENT_PER_DOMAIN", 2))
    # Gioi han so ma ban dong thoi tren CUNG 1 tai khoan HybridV5 (1 = khong ban chong nick truoc khi biet SUCCESS)
    HYBRID_MAX_CONCURRENT_PER_ACCOUNT = max(1, get_int_env("HYBRID_MAX_CONCURRENT_PER_ACCOUNT", 1))
    HYBRID_MESSAGE_SYNC_TIMEOUT_SECONDS = max(0.05, get_float_env("HYBRID_MESSAGE_SYNC_TIMEOUT_SECONDS", 0.35))
    # Giãn nhịp bắn gối đầu (ms) giữa 2 lệnh liên tiếp trên cùng site để tránh 429 / CODE_USE_DELAY_ACTION
    HYBRID_DOMAIN_STAGGER_MS = os.getenv(
        "HYBRID_DOMAIN_STAGGER_MS",
        "e39code.com:1500,v79code.com:1200,b33code.net:700,xx88code.com:350,gg88live.tv:350,livemm88.net:350",
    ).strip()
    # Khoảng cách tối thiểu (ms) giữa 2 lệnh liên tiếp trên CÙNG 1 tài khoản (tránh bắn trùng nick cùng lúc)
    HYBRID_ACCOUNT_MIN_GAP_MS = max(0.0, get_float_env("HYBRID_ACCOUNT_MIN_GAP_MS", 1200.0))

    # ==========================================
    # 🌐 TMPROXY ROTATING IPv4 & CHIA TAI 2 IP (MANG NHA + PROXY)
    # ==========================================
    # Mode:
    # - "second_account" (khuyên dùng): Acc 1 bắn thẳng mạng nhà, Acc 2 bắn qua TMProxy -> 2 IP song song
    # - "round_robin": luân phiên mạng nhà <-> TMProxy
    # - "all": toàn bộ qua TMProxy
    # - "off": tắt proxy
    HYBRID_PROXY_ENABLED = get_bool_env("HYBRID_PROXY_ENABLED", False)
    HYBRID_PROXY_MODE = os.getenv("HYBRID_PROXY_MODE", "second_account").strip().lower() or "second_account"
    # Các site áp dụng chia tải proxy (để trống = toàn bộ HYBRID_HARVESTER_DOMAINS)
    HYBRID_PROXY_DOMAINS = tuple(
        item.strip().lower()
        for item in os.getenv(
            "HYBRID_PROXY_DOMAINS",
            "e39code.com,v79code.com,b33code.net,xx88code.com,gg88live.tv,livemm88.net",
        ).split(",")
        if item.strip()
    )
    # Tùy chọn điền sẵn proxy tĩnh (vd http://user:pass@115.77.134.42:12723) nếu không dùng API xoay
    HYBRID_STATIC_PROXY = os.getenv("HYBRID_STATIC_PROXY", "").strip()
    # Cấu hình API TMProxy (tự gọi get-current-proxy & get-new-proxy)
    TMPROXY_API_KEY = os.getenv("TMPROXY_API_KEY", "").strip()
    TMPROXY_API_BASE = os.getenv("TMPROXY_API_BASE", "https://tmproxy.com/api/proxy").strip().rstrip("/")
    TMPROXY_USERNAME = os.getenv("TMPROXY_USERNAME", "").strip()
    TMPROXY_PASSWORD = os.getenv("TMPROXY_PASSWORD", "").strip()
    TMPROXY_USE_AUTH = get_bool_env("TMPROXY_USE_AUTH", True)
    # "smart" = giữ IP đang sống (đến khi còn <90s hoặc dính 429 mới xoay sau 5 phút)
    # "interval" = tự xoay định kỳ mỗi TMPROXY_ROTATE_INTERVAL_SECONDS giây
    TMPROXY_ROTATE_MODE = os.getenv("TMPROXY_ROTATE_MODE", "smart").strip().lower() or "smart"
    TMPROXY_MIN_ROTATE_SECONDS = max(60.0, get_float_env("TMPROXY_MIN_ROTATE_SECONDS", 310.0))
    TMPROXY_ROTATE_INTERVAL_SECONDS = max(60.0, get_float_env("TMPROXY_ROTATE_INTERVAL_SECONDS", 310.0))
    TMPROXY_REFRESH_BEFORE_EXPIRE_SECONDS = max(30.0, get_float_env("TMPROXY_REFRESH_BEFORE_EXPIRE_SECONDS", 90.0))
    TMPROXY_ROTATE_ON_429_STREAK = max(1, get_int_env("TMPROXY_ROTATE_ON_429_STREAK", 2))
    TMPROXY_CAPTCHA_BYPASS_SECONDS = max(60.0, get_float_env("TMPROXY_CAPTCHA_BYPASS_SECONDS", 600.0))
    TMPROXY_ID_LOCATION = get_int_env("TMPROXY_ID_LOCATION", 0)
    # Tùy chọn gán cứng tài khoản đi mạng nhà / đi TMProxy (để trống = tự chia lẻ=mạng nhà, chẵn=proxy):
    # Ví dụ: HYBRID_DIRECT_ACCOUNTS=e39code.com:kaoboy012,v79code.com:kaoboy012
    #        HYBRID_PROXY_ACCOUNTS=e39code.com:kaoboy,v79code.com:conve99sau
    HYBRID_DIRECT_ACCOUNTS = os.getenv("HYBRID_DIRECT_ACCOUNTS", "").strip()
    HYBRID_PROXY_ACCOUNTS = os.getenv("HYBRID_PROXY_ACCOUNTS", "").strip()
    HYBRID_HARVESTER_DOMAINS = tuple(
        item.strip().lower()
        for item in os.getenv(
            "HYBRID_HARVESTER_DOMAINS",
            "rr88live02.com,xx88code.com,gg88live.tv,livemm88.net,b33code.net,e39code.com,v79code.com",
        ).split(",")
        if item.strip()
    )
    # Chỉ Telegram spoiler mới được fanout một mã sang nhiều account.

    # ==========================================
    # 🔐 TELEGRAM
    # ==========================================
    API_ID       = get_int_env("API_ID", 0)
    API_HASH     = os.getenv("API_HASH", "")
    SESSION_NAME, SESSION_NAME_WAS_PREFIXED = normalize_session_name(
        os.getenv("SESSION_NAME", "session_bot")
    )
    # Mandatory machine-wide lock; legacy env overrides are intentionally ignored.
    BOT_INSTANCE_GUARD_ENABLED = True
    BOT_INSTANCE_GUARD_PORT = DEFAULT_PORT

    # Bot API độc lập để cảnh báo khi session Telethon mất kết nối.
    # Không dùng chung với SESSION_NAME hoặc client Telethon chính.
    ALERT_BOT_TOKEN = os.getenv("ALERT_BOT_TOKEN", "").strip()
    ALERT_CHAT_ID = get_int_env(
        "ALERT_CHAT_ID",
        get_int_env("TELEGRAM_ADMIN_ID", 0),
    )
    ALERT_HTTP_TIMEOUT = get_float_env("ALERT_HTTP_TIMEOUT", 10.0)
    SUBMIT_SUCCESS_NOTIFY = get_bool_env("SUBMIT_SUCCESS_NOTIFY", True)
    SUBMIT_SUCCESS_CHAT_ID = get_int_env(
        "SUBMIT_SUCCESS_CHAT_ID",
        ALERT_CHAT_ID,
    )

    # Session recovery: backup first; deletion is opt-in and disabled by default.
    SESSION_AUTO_BACKUP = get_bool_env("SESSION_AUTO_BACKUP", True)
    SESSION_DELETE_AFTER_BACKUP = get_bool_env(
        "SESSION_DELETE_AFTER_BACKUP",
        False,
    )
    SESSION_BACKUP_DIR = os.getenv(
        "SESSION_BACKUP_DIR",
        "backups/sessions",
    ).strip()
    TELEGRAM_AUTO_RECONNECT = get_bool_env(
        "TELEGRAM_AUTO_RECONNECT",
        True,
    )
    TELEGRAM_CONNECTION_RETRIES = get_int_env(
        "TELEGRAM_CONNECTION_RETRIES",
        5,
    )
    TELEGRAM_MAX_RECONNECT_ATTEMPTS = get_int_env(
        "TELEGRAM_MAX_RECONNECT_ATTEMPTS",
        5,
    )
    # Kept as a compatibility key; Telethon does not expose a generic
    # per-request timeout through TelegramClient(timeout=...).
    TELEGRAM_REQUEST_TIMEOUT = get_float_env(
        "TELEGRAM_REQUEST_TIMEOUT",
        20.0,
    )
    TELEGRAM_CONNECT_TIMEOUT = get_float_env(
        "TELEGRAM_CONNECT_TIMEOUT",
        TELEGRAM_REQUEST_TIMEOUT,
    )
    TELEGRAM_HEARTBEAT_TIMEOUT = get_float_env(
        "TELEGRAM_HEARTBEAT_TIMEOUT",
        8.0,
    )
    TELEGRAM_CHANNEL_TIMEOUT = get_float_env(
        "TELEGRAM_CHANNEL_TIMEOUT",
        10.0,
    )
    # Nạp toàn bộ dialog để Telethon cache entity/access_hash và nhận update
    # realtime ổn định kể cả với channel ít hoạt động.
    TELEGRAM_SYNC_DIALOGS = get_bool_env("TELEGRAM_SYNC_DIALOGS", True)
    TELEGRAM_DIALOG_SYNC_TIMEOUT = get_float_env(
        "TELEGRAM_DIALOG_SYNC_TIMEOUT",
        120.0,
    )
    TELEGRAM_RECONNECT_BASE_DELAY = get_float_env(
        "TELEGRAM_RECONNECT_BASE_DELAY",
        2.0,
    )
    TELEGRAM_RECONNECT_MAX_DELAY = get_float_env(
        "TELEGRAM_RECONNECT_MAX_DELAY",
        60.0,
    )
    TELEGRAM_RECONNECT_JITTER = get_float_env(
        "TELEGRAM_RECONNECT_JITTER",
        1.0,
    )
    TELEGRAM_STABLE_CONNECTION_SECONDS = get_float_env(
        "TELEGRAM_STABLE_CONNECTION_SECONDS",
        30.0,
    )

    # ==========================================
    # 📝 LOG / DATABASE
    # ==========================================
    LOG_LEVEL    = os.getenv("LOG_LEVEL", "INFO")
    LOG_FILE     = os.getenv("LOG_FILE", "logs/bot_activity.log")
    MAX_LOG_SIZE = get_int_env("MAX_LOG_SIZE", 10485760)
    BACKUP_COUNT = get_int_env("BACKUP_COUNT", 5)

    DATABASE_PATH = os.getenv("DATABASE_PATH", "data/code_history.db")

    # ==========================================
    # 🔎 CODE FILTER
    # ==========================================
    CODE_MIN_LENGTH = 6
    CODE_MAX_LENGTH = 15

    SPECIAL_CODE_CHARS_30 = r"""~!@#$%^&*()_+{}|:\"<>?`=[]\\;',./»«"""

    CODE_FILTER_GROUPS = {
        "multi_site_strict": {
            "description": "Dùng chung cho XX88, RR88, GG88",
            "url_keywords": ["xx88", "rr88", "gg88"],
            "allowed_sites": ["xx88", "rr88", "gg88"],
            "allow_numeric": False,
            "allow_random_mix": False,
            "require_uppercase": True,
            "force_uppercase": True,
            "remove_spaces": True,
            "prefer_spoiler": True,
            "marker_scan_lines": 3,
            "allow_fallback": False,
            "special_chars_group": "SPECIAL_CODE_CHARS_30",
            "special_chars": SPECIAL_CODE_CHARS_30,
            "min_special_chars": 0,
            "min_entropy": 2.0,
            "uppercase_min_entropy": 2.1,
            "soft_blacklist": ["CODE", "GAME", "FREE", "VIP", "NAP", "RUT"],
            "min_clean_length": 6,
            "max_clean_length": 8,
        },
        "mm88": {
            "description": "Nhóm riêng cho MM88",
            "url_keywords": ["mm88"],
            "allowed_sites": ["mm88"],
            "allow_numeric": False,
            "allow_random_mix": False,
            "require_uppercase": True,
            "force_uppercase": True,
            "remove_spaces": True,
            "prefer_spoiler": True,
            "marker_scan_lines": 3,
            "allow_fallback": False,
            "special_chars_group": "SPECIAL_CODE_CHARS_30",
            "special_chars": SPECIAL_CODE_CHARS_30,
            "min_special_chars": 0,
            "min_entropy": 2.0,
            "uppercase_min_entropy": 2.1,
            "soft_blacklist": ["CODE", "GAME", "FREE", "VIP", "NAP", "RUT"],
            "min_clean_length": 6,
            "max_clean_length": 8,
        },
        # PATCH_MARKER_2026-12-03-fullparity-v3-config: nhóm CM88 port từ Hybrid V3
        "cm88": {
            "description": "CM88: spoiler only, exact case, no media OCR",
            "url_keywords": ["codecm88.com"], "allowed_sites": ["cm88"],
            "prefer_spoiler": True, "force_uppercase": False,
            "allow_numeric": False, "allow_random_mix": True,
            "min_clean_length": 10, "max_clean_length": 10,
            "min_entropy": 2.0, "uppercase_min_entropy": 2.1,
            "special_chars": "", "min_special_chars": 0,
        },
        "qq88": {
            "description": "Nhóm riêng cho QQ88 (tangquaqq88.com)",
            "url_keywords": ["qq88", "tangquaqq88"],
            "allowed_sites": ["qq88"],
            "allow_numeric": False,
            "allow_random_mix": True,
            "require_uppercase": False,
            "force_uppercase": False,
            "remove_spaces": False,
            "prefer_spoiler": True,
            "marker_scan_lines": 3,
            "allow_fallback": False,
            "special_chars_group": "SPECIAL_CODE_CHARS_30",
            "special_chars": "",
            "min_special_chars": 0,
            "min_entropy": 2.0,
            "uppercase_min_entropy": 2.1,
            "soft_blacklist": ["CODE", "GAME", "FREE", "VIP", "NAP", "RUT"],
        },
        "hi88": {
            "description": "Nhóm riêng cho HI88 (hi88-freecode.pages.dev)",
            "url_keywords": ["hi88", "hi88code"],
            "allowed_sites": ["hi88"],
            "allow_numeric": False,
            "allow_random_mix": True,
            "require_uppercase": False,
            "force_uppercase": False,
            "remove_spaces": False,
            "prefer_spoiler": True,
            "marker_scan_lines": 3,
            "allow_fallback": False,
            "special_chars_group": "SPECIAL_CODE_CHARS_30",
            "special_chars": "",
            "min_special_chars": 0,
            "min_entropy": 2.0,
            "uppercase_min_entropy": 2.1,
            "soft_blacklist": ["CODE", "GAME", "FREE", "VIP", "NAP", "RUT"],
        },
        "s8": {
            "description": "Nhóm riêng cho S8 (s8.codes) - luật tạm sao từ default, chỉnh sau khi chốt định dạng code",
            "url_keywords": ["s8.codes", "s8code"],
            "allowed_sites": [],
            "allow_numeric": True,
            "allow_random_mix": True,
            "require_uppercase": False,
            "force_uppercase": False,
            "remove_spaces": False,
            "prefer_spoiler": True,
            "min_entropy": 2.0,
            "uppercase_min_entropy": 2.1,
            "soft_blacklist": ["CODE", "GAME", "FREE", "VIP", "NAP", "RUT"],
        },
        "llwin": {
            "description": "Nhóm riêng cho LLwin (llwincode.com) - luật tạm sao từ default, chỉnh sau khi chốt định dạng code",
            "url_keywords": ["llwin"],
            # PATCH_MARKER_2026-12-09-llwin-code-len: log 09/12 toàn bộ mã LLwin đều 6 ký tự; chặn biến thể OCR 7 ký tự (VD NHAN128)
            "min_clean_length": get_int_env("LLWIN_MIN_CODE_LENGTH", 6),
            "max_clean_length": get_int_env("LLWIN_MAX_CODE_LENGTH", 6),
            "allowed_sites": [],
            "allow_numeric": True,
            "allow_random_mix": True,
            "require_uppercase": False,
            "force_uppercase": False,
            "remove_spaces": False,
            "prefer_spoiler": True,
            "min_entropy": 2.0,
            "uppercase_min_entropy": 2.1,
            "soft_blacklist": ["CODE", "GAME", "FREE", "VIP", "NAP", "RUT"],
        },
        "xx8": {
            "description": "Nhóm riêng cho XX8 (getcodexx8bonus.pages.dev) - luật tạm sao từ default, chỉnh sau khi chốt định dạng code",
            "url_keywords": ["getcodexx8", "xx8bonus"],
            "allowed_sites": [],
            "allow_numeric": True,
            "allow_random_mix": True,
            "require_uppercase": False,
            "force_uppercase": False,
            "remove_spaces": False,
            "prefer_spoiler": True,
            "min_entropy": 2.0,
            "uppercase_min_entropy": 2.1,
            "soft_blacklist": ["CODE", "GAME", "FREE", "VIP", "NAP", "RUT"],
        },
        "v79": {
            "description": "Nhóm riêng cho V79 (v79code.com) - luật tạm sao từ default, chỉnh sau khi chốt định dạng code",
            "url_keywords": ["v79"],
            "allowed_sites": [],
            "allow_numeric": True,
            "allow_random_mix": True,
            "require_uppercase": False,
            "force_uppercase": False,
            "remove_spaces": False,
            "prefer_spoiler": True,
            "min_entropy": 2.0,
            "uppercase_min_entropy": 2.1,
            "soft_blacklist": ["CODE", "GAME", "FREE", "VIP", "NAP", "RUT"],
        },
        "e39": {
            "description": "Nhóm riêng cho E39 (e39code.com) - luật tạm sao từ default, chỉnh sau khi chốt định dạng code",
            "url_keywords": ["e39"],
            "allowed_sites": [],
            "allow_numeric": True,
            "allow_random_mix": True,
            "require_uppercase": False,
            "force_uppercase": False,
            "remove_spaces": False,
            "prefer_spoiler": True,
            "min_entropy": 2.0,
            "uppercase_min_entropy": 2.1,
            "soft_blacklist": ["CODE", "GAME", "FREE", "VIP", "NAP", "RUT"],
        },
        "b33": {
            "description": "Nhóm riêng cho B33 (b33code.net) - luật tạm sao từ default, chỉnh sau khi chốt định dạng code",
            "url_keywords": ["b33"],
            "allowed_sites": [],
            "allow_numeric": True,
            "allow_random_mix": True,
            "require_uppercase": False,
            "force_uppercase": False,
            "remove_spaces": False,
            "prefer_spoiler": True,
            "min_entropy": 2.0,
            "uppercase_min_entropy": 2.1,
            "soft_blacklist": ["CODE", "GAME", "FREE", "VIP", "NAP", "RUT"],
        },
        "78win": {
            "description": "Nhóm riêng cho 78WIN (code78k.online) — mã thường kèm 2 ký tự đặc biệt",
            "url_keywords": ["code78k", "78win"],
            "allowed_sites": [],
            "allow_numeric": False,
            "allow_random_mix": True,
            "require_uppercase": False,
            "force_uppercase": False,
            "remove_spaces": True,
            "prefer_spoiler": True,
            "marker_scan_lines": 3,
            "allow_fallback": False,
            "special_chars_group": "SPECIAL_CODE_CHARS_30",
            "special_chars": SPECIAL_CODE_CHARS_30,
            "min_special_chars": 0,
            "min_clean_length": 6,
            "max_clean_length": 15,
            "min_entropy": 2.0,
            "uppercase_min_entropy": 2.1,
            "soft_blacklist": ["CODE", "GAME", "FREE", "VIP", "NAP", "RUT", "78WIN"],
        },
        "f168": {
            "description": "Nhóm riêng cho F168 (f168km.info) — mã sau 'Mã CODE:', bỏ tin nếu có spoiler",
            "url_keywords": ["f168km", "f168"],
            "allowed_sites": [],
            "allow_numeric": False,
            "allow_random_mix": True,
            "require_uppercase": False,
            "force_uppercase": False,
            "remove_spaces": False,
            "prefer_spoiler": False,
            "marker_scan_lines": 1,
            "allow_fallback": False,
            "special_chars": "",
            "min_special_chars": 0,
            "min_clean_length": 6,
            "max_clean_length": 15,
            "min_entropy": 2.0,
            "uppercase_min_entropy": 2.1,
            "soft_blacklist": ["CODE", "GAME", "FREE", "VIP", "NAP", "RUT", "F168"],
        },
        "fly88": {
            "description": "Nhóm riêng cho FLY88 (fly88code.com) — OCR ảnh kèm link fly88code.com, mã 9 ký tự hoa+thường",
            "url_keywords": ["fly88code", "fly88"],
            "allowed_sites": [],
            "allow_numeric": False,
            "allow_random_mix": True,
            "require_uppercase": False,
            "force_uppercase": False,
            "remove_spaces": False,
            "prefer_spoiler": False,
            "marker_scan_lines": 1,
            "allow_fallback": False,
            "special_chars": "",
            "min_special_chars": 0,
            "min_clean_length": 9,
            "max_clean_length": 9,
            "min_entropy": 2.0,
            "uppercase_min_entropy": 2.1,
            "soft_blacklist": ["CODE", "GAME", "FREE", "VIP", "NAP", "RUT", "FLY88"],
        },
        "f8bet": {
            "description": "Nhóm riêng cho F8BET (f8bet9.co/CODE) — mã nằm trong < ... > cuối tin",
            "url_keywords": ["f8bet9", "f8bet"],
            "allowed_sites": [],
            "allow_numeric": False,
            "allow_random_mix": True,
            "require_uppercase": False,
            "force_uppercase": False,
            "remove_spaces": False,
            "prefer_spoiler": False,
            "marker_scan_lines": 2,
            "allow_fallback": False,
            "special_chars": "",
            "min_special_chars": 0,
            "min_clean_length": 6,
            "max_clean_length": 15,
            "min_entropy": 2.0,
            "uppercase_min_entropy": 2.1,
            "soft_blacklist": ["CODE", "GAME", "FREE", "VIP", "NAP", "RUT", "F8BET"],
        },
        "default": {
            "description": "Fallback nếu URL chưa thuộc nhóm nào",
            "url_keywords": [],
            "allowed_sites": [],
            "allow_numeric": True,
            "allow_random_mix": True,
            "require_uppercase": False,
            "force_uppercase": False,
            "remove_spaces": False,
            "prefer_spoiler": True,
            "min_entropy": 2.0,
            "uppercase_min_entropy": 2.1,
            "soft_blacklist": ["CODE", "GAME", "FREE", "VIP", "NAP", "RUT"],
        },
    }

    # ==========================================
    # 📡 TELEGRAM CHANNEL CONFIG
    # ==========================================
    KJC_SPECIAL_CHANNEL_IDS = {
        -1002528908352,  # KJC GÁI XINH
        -1003503954906,  # KJC - ĐỒNG HÀNH THỂ THAO
    }

    KJC_SPECIAL_MODE = get_bool_env("KJC_SPECIAL_MODE", True)

    # PATCH_MARKER_2026-12-15-hot12-exact: đúng 12 kênh nóng user chốt.
    # Receiver short-poll tối đa 10 kênh tại một thời điểm và xoay cửa sổ
    # 10/12 mỗi 30 giây; push vẫn nhận mọi kênh trong CHANNEL_CONFIG.
    HOT_CHANNEL_IDS = (
        -1004473886860,  # E39 PHÁT CODE NỔ HŨ - BẮN CÁ
        -1002022766330,  # 🎖V79 | Phát Code Tri Ân🎖
        -1003503954906,  # ĐỒNG HÀNH THỂ THAO
        -1002768264448,  # XX88 THỂ THAO ESPORT
        -1003731231345,  # GG88 DỊCH VỤ GIAI NHÂN
        -1002386905514,  # RR88 DỊCH VỤ GIAI NHÂN
        -1004352437280,  # SOI KÈO CÙNG XX88
        -1002730903277,  # XX88 DỊCH VỤ GIAI NHÂN
        -1002528908352,  # GÁI XINH
        -1004406362195,  # RR88 SOI KÈO
        -1003903971775,  # LLwin GIẢI TRÍ 24H
        -1003506071961,  # LLwin DỊCH VỤ GIAI NHÂN
    )

    # OCR allowlist is derived from active channel policy after class construction.
    OCR_ALLOWED_CHANNEL_IDS = set()
    OCR_MEDIA_ONLY_CHANNEL_IDS = ()
    OCR_MEDIA_FALLBACK_CHANNEL_IDS = ()
    OCR_FALLBACK_ALL_MEDIA = False

    # OCR chỉ dành cho kênh được phép; các domain tắt OCR vẫn nhận spoiler/text.

    KJC_BROADCAST_DOMAINS = (
        "xx88code.com",
        "livemm88.net",
        "gg88live.tv",
        "rr88live02.com",
    )

    # PATCH_MARKER_2026-12-09-mm88-fallback: link dự phòng theo domain.
    # PATCH_MARKER_2026-12-15-url-auto-learn: RR88/MM88 tự học URL từ
    # Telegram + redirect. Canonical domain nội bộ không đổi; URL đang dùng
    # được lưu ở data/site_active_urls.json. Seed dưới đây chỉ là điểm bắt
    # đầu kiểm tra, không được coi là URL tốt trước khi qua fingerprint.
    DOMAIN_FALLBACK_URLS = {
        "livemm88.net": [
            u.strip()
            for u in os.getenv(
                "MM88_FALLBACK_URLS",
                "https://mm88live.live/nhap-code",
            ).split(",")
            if u.strip()
        ],
        "rr88live02.com": [
            u.strip()
            for u in os.getenv(
                "RR88_FALLBACK_URLS",
                "https://rr88live.live/nhap-code,"
                "https://liverr88.net/nhap-code,"
                "https://rr88live01.com/nhap-code",
            ).split(",")
            if u.strip()
        ],
    }
    FALLBACK_URL_RECHECK_SECONDS = get_float_env("FALLBACK_URL_RECHECK_SECONDS", 600.0)
    AUTO_URL_LEARN_ENABLED = get_bool_env("AUTO_URL_LEARN_ENABLED", True)
    AUTO_URL_LEARN_DOMAINS = tuple(
        d.strip().lower()
        for d in os.getenv(
            "AUTO_URL_LEARN_DOMAINS",
            "rr88live02.com,livemm88.net",
        ).split(",")
        if d.strip()
    )
    AUTO_URL_STATE_FILE = os.getenv(
        "AUTO_URL_STATE_FILE",
        "data/site_active_urls.json",
    ).strip() or "data/site_active_urls.json"
    AUTO_URL_CANDIDATE_COOLDOWN_SECONDS = get_float_env(
        "AUTO_URL_CANDIDATE_COOLDOWN_SECONDS",
        900.0,
    )
    AUTO_URL_FINGERPRINT_TIMEOUT_SECONDS = get_float_env(
        "AUTO_URL_FINGERPRINT_TIMEOUT_SECONDS",
        4.0,
    )

    KJC_BROADCAST_URLS = {
        "xx88code.com": "https://xx88code.com",
        "livemm88.net": "https://livemm88.net/nhap-code",
        "gg88live.tv": "https://gg88live.tv/nhap-code",
        "rr88live02.com": "https://rr88live02.com/nhap-code",
    }

    # Canonical account order per site (nguồn cấu hình V3: KENH_TELEGRAM).
    # Override này áp dụng sau cấu hình từng channel nên mọi channel cùng site dùng một danh sách.
    # Số tab thực tế = min(số tài khoản, tab_slots trong browser_site_profiles.py).
    DOMAIN_ACCOUNT_OVERRIDES = {
        "tangquaqq88.com": [
            {"username": "kaoboy012", "priority": 1},
            {"username": "kuuteo012", "priority": 2},
            {"username": "dad131", "priority": 3},
        ],
        "xx88code.com": [
            {"username": "anmi00", "priority": 1},
            {"username": "hugolan0123", "priority": 2},
        ],
        "gg88live.tv": [
            {"username": "kaoboy012", "priority": 1},
            {"username": "conve99sau", "priority": 2},
            {"username": "hugolan012", "priority": 3},
        ],
        "livemm88.net": [
            {"username": "kaoboy012", "priority": 1},
            {"username": "dad131", "priority": 2},
            {"username": "ola12", "priority": 3},
            {"username": "dad123", "priority": 4},
        ],
        "rr88live02.com": [
            {"username": "kaoboy012", "priority": 1},
            {"username": "miniichan", "priority": 2},
            {"username": "hugolan012", "priority": 3},
        ],
        "llwincode.com": [
            {"username": "kaoboy012", "priority": 1},
            {"username": "Atm20063", "priority": 2},
            {"username": "kaoboy0123", "priority": 3},
        ],
        "s8.codes": [
            {"username": "kaoboy012", "priority": 1},
            {"username": "conve99sau", "priority": 2},
        ],
        "getcodexx8bonus.pages.dev": [
            {"username": "kaoboy012", "priority": 1},
            {"username": "conve99sau", "priority": 2},
            {"username": "minichan011", "priority": 3},
        ],
        "v79code.com": [
            {"username": "kaoboy012", "priority": 1},
            {"username": "conve99sau", "priority": 2},
            {"username": "minichan012", "priority": 3},
            {"username": "anmi11", "priority": 4},
        ],
        "e39code.com": [
            {"username": "kaoboy012", "priority": 1},
            {"username": "kaoboy", "priority": 2},
            {"username": "anmi11", "priority": 3},
        ],
        "b33code.net": [
            {"username": "kaoboy012", "priority": 1},
            {"username": "conve99sau", "priority": 2},
            {"username": "toansien", "priority": 3},
            {"username": "anmi11", "priority": 4},
        ],
        "codecm88.com": [
            {"username": "kaoboy02", "priority": 1},
            {"username": "conve99sau", "priority": 2},
            {"username": "minichan012", "priority": 3},
        ],
        "code78k.online": [
            {"username": "okletgo12", "priority": 1},
            {"username": "dad123", "priority": 2},
        ],
        "f168km.info": [
            {"username": "hugolan0123", "priority": 1},
            {"username": "kuuteo0123", "priority": 2},
            {"username": "ola12", "priority": 3},
        ],
        "fly88code.com": [
            {"username": "kaoboy012", "priority": 1},
            {"username": "conve99sau", "priority": 2},
        ],
        "f8bet9.co": [
            {"username": "kaoboy012", "priority": 1},
            {"username": "conve99sau", "priority": 2},
        ],
    }

    CHANNEL_CONFIG = {
        -1002278162941: {
            "name": "QQ88 - TIN HOT 24/7",
            "username": "qq88tinhot247",
            "url": "https://tangquaqq88.com/",
            "filter_group": "qq88",
            "priority": 30,
            "has_video": False,
            "enabled": QQ88_ENABLED,
            "spoiler_only": True,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "ocr_code_lengths": [10, 11, 12],
            "strict_code_shape": True,
            "ocr_single_code_mode": False,
            "max_ocr_codes_per_batch": 4,
            "max_codes_per_message": 32,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["tangquaqq88.com"],
            "domain": "tangquaqq88.com",
            "content_mode": 'spoiler_only',
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1002325212717: {
            "name": "QQ88 - REVIEW PHIM HAY",
            "username": "qq88reviewphim",
            "url": "https://tangquaqq88.com/",
            "filter_group": "qq88",
            "priority": 30,
            "has_video": False,
            "enabled": QQ88_ENABLED,
            "spoiler_only": True,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "ocr_code_lengths": [10, 11, 12],
            "strict_code_shape": True,
            "ocr_single_code_mode": False,
            "max_ocr_codes_per_batch": 4,
            "max_codes_per_message": 32,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["tangquaqq88.com"],
            "domain": "tangquaqq88.com",
            "content_mode": 'spoiler_only',
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1002421765170: {
            "name": "QQ88 - KHO GIF",
            "username": "qq88khogif",
            "url": "https://tangquaqq88.com/",
            "filter_group": "qq88",
            "priority": 30,
            "has_video": False,
            "enabled": QQ88_ENABLED,
            "spoiler_only": True,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "ocr_code_lengths": [10, 11, 12],
            "strict_code_shape": True,
            "ocr_single_code_mode": False,
            "max_ocr_codes_per_batch": 4,
            "max_codes_per_message": 32,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["tangquaqq88.com"],
            "domain": "tangquaqq88.com",
            "content_mode": 'spoiler_only',
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1002324210129: {
            "name": "QQ88 - GIẢI TRÍ",
            "username": "qq88giaitrimoingay",
            "url": "https://tangquaqq88.com/",
            "filter_group": "qq88",
            "priority": 30,
            "has_video": False,
            "enabled": QQ88_ENABLED,
            "spoiler_only": True,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "ocr_code_lengths": [10, 11, 12],
            "strict_code_shape": True,
            "ocr_single_code_mode": False,
            "max_ocr_codes_per_batch": 4,
            "max_codes_per_message": 32,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["tangquaqq88.com"],
            "domain": "tangquaqq88.com",
            "content_mode": 'spoiler_only',
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1002377579866: {
            "name": "QQ88 - TIN TỨC MỖI NGÀY",
            "username": "qq88tintucmoingay",
            "url": "https://tangquaqq88.com/",
            "filter_group": "qq88",
            "priority": 30,
            "has_video": False,
            "enabled": QQ88_ENABLED,
            "spoiler_only": True,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "ocr_code_lengths": [10, 11, 12],
            "strict_code_shape": True,
            "ocr_single_code_mode": False,
            "max_ocr_codes_per_batch": 4,
            "max_codes_per_message": 32,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["tangquaqq88.com"],
            "domain": "tangquaqq88.com",
            "content_mode": 'spoiler_only',
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1002446066378: {
            "name": "QQ88 - PHÁT CODE MIỄN PHÍ",
            "username": "codemienphiqq88",
            "url": "https://tangquaqq88.com/",
            "filter_group": "qq88",
            "priority": 30,
            "has_video": False,
            "enabled": QQ88_ENABLED,
            "spoiler_only": False,
            "ocr_enabled": True,
            "ocr_video_enabled": False,
            "ocr_code_lengths": [10, 11, 12],
            "strict_code_shape": True,
            "ocr_single_code_mode": False,
            "max_ocr_codes_per_batch": 4,
            "max_codes_per_message": 32,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["tangquaqq88.com"],
            "domain": "tangquaqq88.com",
            "content_mode": 'spoiler_link_image',
            "qq88_image_link_required": True,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1002272716520: {
            "name": "QQ88 DỄ CHƠI, DỄ PHÁT TÀI",
            "username": "dechoidephattaiqq88",
            "url": "https://tangquaqq88.com/",
            "filter_group": "qq88",
            "priority": 30,
            "has_video": False,
            "enabled": QQ88_ENABLED,
            "spoiler_only": False,
            "ocr_enabled": True,
            "ocr_video_enabled": False,
            "ocr_code_lengths": [10, 11, 12],
            "strict_code_shape": True,
            "ocr_single_code_mode": False,
            "max_ocr_codes_per_batch": 4,
            "max_codes_per_message": 32,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["tangquaqq88.com"],
            "domain": "tangquaqq88.com",
            "content_mode": 'spoiler_link_image',
            "qq88_image_link_required": True,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1003955186985: {
            "name": "S8 | PHÁT CODE",
            "username": "s8codekhuyenmai",
            "url": "https://s8.codes/",
            "filter_group": "s8",
            "priority": 46,
            "has_video": False,
            "enabled": True,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["s8.codes"],
            "domain": "s8.codes",
            "content_mode": 'spoiler_only',
            "spoiler_only": True,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1003873843218: {
            "name": "LLwin PHÁT CODE MIỄN PHÍ",
            "username": "llwincodefree",
            "url": "https://llwincode.com/",
            "filter_group": "llwin",
            "priority": 41,
            "has_video": True,
            "enabled": True,
            "ocr_enabled": True,
            "ocr_video_enabled": True,
            "ocr_crops": [None],
            "max_ocr_codes_per_batch": 10,
            "max_codes_per_message": 10,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["llwincode.com"],
            "domain": "llwincode.com",
            "content_mode": 'spoiler_text_media',
            "spoiler_only": False,
            "ocr_video_priority": False,
            "llwin_kt_enabled": True,
        },
        -1003506071961: {
            "name": "LLwin DỊCH VỤ GIAI NHÂN",
            "username": "LLWINDICHVUGIAINHAN",
            "url": "https://llwincode.com/",
            "filter_group": "llwin",
            "priority": 42,
            "has_video": False,
            "enabled": True,
            "max_codes_per_message": 10,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["llwincode.com"],
            "domain": "llwincode.com",
            "content_mode": 'kt',
            "spoiler_only": False,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "ocr_video_priority": False,
            "llwin_kt_enabled": True,
        },
        -1003903971775: {
            "name": "LLwin GIẢI TRÍ 24H",
            "username": "LLwingiaitri24h",
            "url": "https://llwincode.com/",
            "filter_group": "llwin",
            "priority": 43,
            "has_video": False,
            "enabled": True,
            "max_codes_per_message": 10,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["llwincode.com"],
            "domain": "llwincode.com",
            "content_mode": 'kt',
            "spoiler_only": False,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "ocr_video_priority": False,
            "llwin_kt_enabled": True,
        },
        -1004395536862: {
            "name": "XX8 - PHÁT CODE MỖI NGÀY",
            "url": "https://getcodexx8bonus.pages.dev/",
            "filter_group": "xx8",
            "priority": 5,
            "has_video": True,
            "ocr_video_enabled": True,
            "ocr_crops": [[0.0, 1.0, 0.0, 1.0]],
            "ocr_single_code_mode": False,
            "ocr_require_consensus": False,
            "max_ocr_codes_per_batch": 20,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["getcodexx8bonus.pages.dev"],
            "domain": "getcodexx8bonus.pages.dev",
            "content_mode": 'spoiler_text_media',
            "spoiler_only": False,
            "ocr_enabled": True,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
            "enabled": True,
        },
        -1002528908352: {
            "name": "KJC GÁI XINH",
            "url": "https://xx88code.com",
            "filter_group": "multi_site_strict",
            "priority": 100,
            "has_video": False,
            "enabled": True,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["xx88code.com"],
            "domain": "xx88code.com",
            "content_mode": 'spoiler_only',
            "spoiler_only": True,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1003503954906: {
            "name": "KJC - ĐỒNG HÀNH THỂ THAO",
            "url": "https://xx88code.com",
            "filter_group": "multi_site_strict",
            "priority": 101,
            "has_video": False,
            "enabled": True,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["xx88code.com"],
            "domain": "xx88code.com",
            "content_mode": 'spoiler_only',
            "spoiler_only": True,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1002765399935: {
            "name": "XX88 - CÙNG BẠN CHINH PHỤC ĐỈNH CAO",
            "username": "GIAITRIXX88_official",
            "url": "https://xx88code.com/",
            "filter_group": "multi_site_strict",
            "priority": 10,
            "has_video": False,
            "enabled": True,
            "spoiler_only": True,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["xx88code.com"],
            "domain": "xx88code.com",
            "content_mode": 'spoiler_only',
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1002817093108: {
            "name": "PHÁT CODE XX88",
            "url": "https://xx88code.com/",
            "filter_group": "multi_site_strict",
            "priority": 6,
            "has_video": True,
            "ocr_crops": [None],
            "ocr_frame_seconds": [7, 8, 9, 10, 11],
            "ocr_debug_save_failed_frame": False,
            "ocr_single_code_mode": False,
            "ocr_require_consensus": False,
            "max_ocr_codes_per_batch": 10,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["xx88code.com"],
            "domain": "xx88code.com",
            "ocr_enabled": True,
            "ocr_video_enabled": True,
            "content_mode": 'spoiler_text_media',
            "spoiler_only": False,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
            "enabled": True,
        },
        -1002768264448: {
            "name": "XX88 THỂ THAO ESPORT",
            "url": "https://xx88code.com/",
            "filter_group": "multi_site_strict",
            "priority": 8,
            "has_video": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["xx88code.com"],
            "domain": "xx88code.com",
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "content_mode": 'spoiler_only',
            "spoiler_only": True,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
            "enabled": True,
        },
        -1002730903277: {
            "name": "XX88 DỊCH VỤ GIAI NHÂN",
            "url": "https://xx88code.com/",
            "filter_group": "multi_site_strict",
            "priority": 9,
            "has_video": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["xx88code.com"],
            "domain": "xx88code.com",
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "content_mode": 'spoiler_only',
            "spoiler_only": True,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
            "enabled": True,
        },
        -1003731231345: {
            "name": "GG88 DỊCH VỤ GIAI NHÂN",
            "url": "https://gg88live.tv/nhap-code",
            "filter_group": "multi_site_strict",
            "priority": 10,
            "has_video": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["gg88live.tv"],
            "domain": "gg88live.tv",
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "content_mode": 'spoiler_only',
            "spoiler_only": True,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
            "enabled": True,
        },
        -1003134541072: {
            "name": "MM88VIP Dịch Vụ Giai Nhân",
            "url": "https://livemm88.net/nhap-code",
            "filter_group": "mm88",
            "priority": 13,
            "has_video": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["livemm88.net"],
            "domain": "livemm88.net",
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "content_mode": 'spoiler_only',
            "spoiler_only": True,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
            "enabled": True,
        },
        -1002386905514: {
            "name": "RR88 DỊCH VỤ GIAI NHÂN",
            "url": "https://rr88live02.com/nhap-code",
            "filter_group": "multi_site_strict",
            "priority": 21,
            "has_video": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["rr88live02.com"],
            "domain": "rr88live02.com",
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "content_mode": 'spoiler_only',
            "spoiler_only": True,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
            "enabled": True,
        },
        -1003936595246: {
            "name": "GÁI 18+",
            "url": "https://livemm88.net/nhap-code",
            "filter_group": "mm88",
            "priority": 31,
            "has_video": False,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["livemm88.net"],
            "domain": "livemm88.net",
            "content_mode": 'spoiler_only',
            "spoiler_only": True,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
            "enabled": True,
        },
        -1003939163957: {
            "name": "MM88 GIRL DANCE",
            "url": "https://livemm88.net/nhap-code",
            "filter_group": "mm88",
            "priority": 32,
            "has_video": False,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["livemm88.net"],
            "domain": "livemm88.net",
            "content_mode": 'spoiler_only',
            "spoiler_only": True,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
            "enabled": True,
        },
        -1004411105242: {
            "name": "KÈO BÓNG GG88",
            "url": "https://gg88live.tv/nhap-code",
            "filter_group": "multi_site_strict",
            "priority": 36,
            "has_video": False,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["gg88live.tv"],
            "domain": "gg88live.tv",
            "content_mode": 'spoiler_only',
            "spoiler_only": True,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
            "enabled": True,
        },
        -1003912975699: {
            "name": "SOI KÈO MM88",
            "url": "https://livemm88.net/nhap-code",
            "filter_group": "mm88",
            "priority": 37,
            "has_video": False,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["livemm88.net"],
            "domain": "livemm88.net",
            "content_mode": 'spoiler_only',
            "spoiler_only": True,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
            "enabled": True,
        },
        -1004406362195: {
            "name": "RR88 SOI KÈO",
            "url": "https://rr88live02.com/nhap-code",
            "filter_group": "multi_site_strict",
            "priority": 38,
            "has_video": False,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["rr88live02.com"],
            "domain": "rr88live02.com",
            "content_mode": 'spoiler_only',
            "spoiler_only": True,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
            "enabled": True,
        },
        -1004352437280: {
            "name": "SOI KÈO CÙNG XX88",
            "url": "https://xx88code.com",
            "filter_group": "multi_site_strict",
            "priority": 39,
            "has_video": False,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["xx88code.com"],
            "domain": "xx88code.com",
            "content_mode": 'spoiler_only',
            "spoiler_only": True,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
            "enabled": True,
        },
        -1004326598269: {
            "name": "V79 PHÁT CODE NỔ HŨ - BẮN CÁ",
            "url": "https://v79code.com/",
            "filter_group": "v79",
            "priority": 40,
            "has_video": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["v79code.com"],
            "domain": "v79code.com",
            "content_mode": 'spoiler_only',
            "spoiler_only": True,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
            "enabled": True,
        },
        # Thêm 09/12/2026: kênh phát code Tri Ân của V79 (@sankeonhacaimoi).
        # Khuôn giống kênh V79 ngay trên: cùng domain/nhóm lọc/danh sách tài khoản.
        -1002022766330: {
            "name": "V79 | Phát Code Tri Ân",
            "username": "sankeonhacaimoi",
            "url": "https://v79code.com/",
            "filter_group": "v79",
            "priority": 40,
            "has_video": False,
            "enabled": True,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["v79code.com"],
            "domain": "v79code.com",
            "content_mode": 'spoiler_only',
            "spoiler_only": True,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1004473886860: {
            "name": "E39 PHÁT CODE NỔ HŨ - BẮN CÁ",
            "username": "phatcode_e39",
            "url": "https://e39code.com/",
            "filter_group": "e39",
            "priority": 44,
            "has_video": False,
            "enabled": True,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["e39code.com"],
            "domain": "e39code.com",
            "content_mode": 'spoiler_only',
            "spoiler_only": True,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1004479071733: {
            "name": "SAN CODE MOI NGAY B33",
            "username": "sancodemoingay_33",
            "url": "https://b33code.net/",
            "filter_group": "b33",
            "priority": 44,
            "has_video": False,
            "enabled": True,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["b33code.net"],
            "domain": "b33code.net",
            "content_mode": 'spoiler_only',
            "spoiler_only": True,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1002909602359: {
            "name": "CODE FREE MM88",
            "username": "code_mm88",
            "url": "https://livemm88.net/nhap-code",
            "filter_group": "mm88",
            "priority": 33,
            "has_video": False,
            "enabled": True,
            "spoiler_only": True,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["livemm88.net"],
            "domain": "livemm88.net",
            "content_mode": 'spoiler_only',
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1002816071152: {
            "name": "GG88 KHUYẾN MÃI HOT",
            "username": "GG88MINIGAME",
            "url": "https://gg88live.tv/nhap-code",
            "filter_group": "multi_site_strict",
            "priority": 1,
            "has_video": False,
            "enabled": True,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "ocr_video_priority": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["gg88live.tv"],
            "domain": "gg88live.tv",
            "content_mode": 'spoiler_only',
            "spoiler_only": True,
            "llwin_kt_enabled": False,
        },
        -1003282310886: {
            "name": "SĂN CODE GG88 MỖI NGÀY",
            "username": "CODEFREEGG88",
            "url": "https://gg88live.tv/nhap-code",
            "filter_group": "multi_site_strict",
            "priority": 35,
            "has_video": False,
            "enabled": True,
            "spoiler_only": True,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["gg88live.tv"],
            "domain": "gg88live.tv",
            "content_mode": 'spoiler_only',
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1004448038957: {
            "name": "LLwin CODE FREE MỖI NGÀY",
            "username": "LLwincodefreemoingay",
            "url": "https://llwincode.com/",
            "filter_group": "llwin",
            "priority": 47,
            "has_video": True,
            "enabled": True,
            "ocr_enabled": True,
            "ocr_video_enabled": True,
            "ocr_crops": [None],
            "max_ocr_codes_per_batch": 10,
            "max_codes_per_message": 10,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["llwincode.com"],
            "domain": "llwincode.com",
            "content_mode": 'spoiler_text_media',
            "spoiler_only": False,
            "ocr_video_priority": False,
            "llwin_kt_enabled": True,
        },
        -1004471820437: {
            "name": "LLwin SĂN CODE MỖI NGÀY",
            "username": "llwinsancodemoingay",
            "url": "https://llwincode.com/",
            "filter_group": "llwin",
            "priority": 48,
            "has_video": True,
            "enabled": True,
            "ocr_enabled": True,
            "ocr_video_enabled": True,
            "ocr_crops": [None],
            "max_ocr_codes_per_batch": 10,
            "max_codes_per_message": 10,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["llwincode.com"],
            "domain": "llwincode.com",
            "content_mode": 'spoiler_text_media',
            "spoiler_only": False,
            "ocr_video_priority": False,
            "llwin_kt_enabled": True,
        },
        -1004318381871: {
            "name": "LLwin KHO CODE KHỦNG",
            "username": "LLwinkhocodekhung",
            "url": "https://llwincode.com/",
            "filter_group": "llwin",
            "priority": 49,
            "has_video": True,
            "enabled": True,
            "ocr_enabled": True,
            "ocr_video_enabled": True,
            "ocr_crops": [None],
            "max_ocr_codes_per_batch": 10,
            "max_codes_per_message": 10,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["llwincode.com"],
            "domain": "llwincode.com",
            "content_mode": 'spoiler_text_media',
            "spoiler_only": False,
            "ocr_video_priority": False,
            "llwin_kt_enabled": True,
        },
        -1004403900587: {
            "name": "XX88 KHO CODE KHỦNG",
            "username": "xx88khocodekhung",
            "url": "https://xx88code.com/",
            "filter_group": "multi_site_strict",
            "priority": 11,
            "has_video": True,
            "enabled": True,
            "ocr_enabled": True,
            "ocr_video_enabled": True,
            "ocr_crops": [None],
            "ocr_single_code_mode": False,
            "ocr_require_consensus": False,
            "max_ocr_codes_per_batch": 10,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["xx88code.com"],
            "domain": "xx88code.com",
            "content_mode": 'spoiler_text_media',
            "spoiler_only": False,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1003981356594: {
            "name": "XX88 LỘC CODE MIỄN PHÍ",
            "username": "xx88loccodemienphi",
            "url": "https://xx88code.com/",
            "filter_group": "multi_site_strict",
            "priority": 12,
            "has_video": True,
            "enabled": True,
            "ocr_enabled": True,
            "ocr_video_enabled": True,
            "ocr_crops": [None],
            "ocr_single_code_mode": False,
            "ocr_require_consensus": False,
            "max_ocr_codes_per_batch": 10,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["xx88code.com"],
            "domain": "xx88code.com",
            "content_mode": 'spoiler_text_media',
            "spoiler_only": False,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1003900050950: {
            "name": "XX88 SĂN CODE MIỄN PHÍ",
            "username": "XX88SANCODEMIENPHI",
            "url": "https://xx88code.com/",
            "filter_group": "multi_site_strict",
            "priority": 14,
            "has_video": True,
            "enabled": True,
            "ocr_enabled": True,
            "ocr_video_enabled": True,
            "ocr_crops": [None],
            "ocr_single_code_mode": False,
            "ocr_require_consensus": False,
            "max_ocr_codes_per_batch": 10,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["xx88code.com"],
            "domain": "xx88code.com",
            "content_mode": 'spoiler_text_media',
            "spoiler_only": False,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1004359997070: {
            "name": "XX88 ĐẠI TIỆC CODE",
            "username": "xx88daitieccode",
            "url": "https://xx88code.com/",
            "filter_group": "multi_site_strict",
            "priority": 15,
            "has_video": True,
            "enabled": True,
            "ocr_enabled": True,
            "ocr_video_enabled": True,
            "ocr_crops": [None],
            "ocr_single_code_mode": False,
            "ocr_require_consensus": False,
            "max_ocr_codes_per_batch": 10,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["xx88code.com"],
            "domain": "xx88code.com",
            "content_mode": 'spoiler_text_media',
            "spoiler_only": False,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1002642564627: {
            "name": "RR88 PHÁT CODE NỔ HŨ - BẮN CÁ",
            "username": "CODEFREERR88",
            "url": "https://rr88live02.com/nhap-code",
            "filter_group": "multi_site_strict",
            "priority": 22,
            "has_video": False,
            "enabled": True,
            "spoiler_only": False,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["rr88live02.com"],
            "domain": "rr88live02.com",
            "content_mode": 'spoiler_text',
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        # PATCH_MARKER_2026-12-03-fullparity-v3-config: 10 kênh còn thiếu so với Hybrid V3 (52 kênh)
        -1003434310892: {
            "name": "CM88 | PHÁT CODE FREE",
            "username": "cm88tangcode",
            "url": "https://codecm88.com/",
            "filter_group": "cm88",
            "priority": 18,
            "has_video": False,
            "enabled": True,
            "spoiler_only": False,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["codecm88.com"],
            "domain": "codecm88.com",
            "content_mode": 'spoiler_text',
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1003329372175: {
            "name": "CM88 | Góp Ý Hay - Quà Trao Tay",
            "username": "gopycm88",
            "url": "https://codecm88.com/",
            "filter_group": "cm88",
            "priority": 19,
            "has_video": False,
            "enabled": True,
            "spoiler_only": False,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["codecm88.com"],
            "domain": "codecm88.com",
            "content_mode": 'spoiler_text',
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        8757206865: {
            "name": "supportmm88_bot",
            "username": "mm88_bot_bot",
            "url": "https://livemm88.net/nhap-code",
            "filter_group": "mm88",
            "priority": 50,
            "has_video": False,
            "enabled": True,
            "bot_code_lists": True,
            "cskh_tail9": True,  # PATCH_MARKER_2026-12-15-cskh-tail9
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["livemm88.net"],
            "domain": "livemm88.net",
            "content_mode": 'spoiler_text',
            "spoiler_only": False,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        8702768946: {
            "name": "RR88 CSKH 24/7",
            "username": "RR88CSKH247_BOT",
            "url": "https://rr88live02.com/nhap-code",
            "filter_group": "multi_site_strict",
            "priority": 51,
            "has_video": False,
            "enabled": True,
            "bot_code_lists": True,
            "cskh_tail9": True,  # PATCH_MARKER_2026-12-15-cskh-tail9
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["rr88live02.com"],
            "domain": "rr88live02.com",
            "content_mode": 'spoiler_text',
            "spoiler_only": False,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        9189498294: {
            "name": "GG88 CSKH 24/7",
            "username": "GG88CSKH24Bot",
            "url": "https://gg88live.tv/nhap-code",
            "filter_group": "multi_site_strict",
            "priority": 52,
            "has_video": False,
            "enabled": True,
            "bot_code_lists": True,
            "cskh_tail9": True,  # PATCH_MARKER_2026-12-15-cskh-tail9
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["gg88live.tv"],
            "domain": "gg88live.tv",
            "content_mode": 'spoiler_text',
            "spoiler_only": False,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        8578324624: {
            "name": "CSKH GG88 BOT",
            "username": "gg88support_bot",
            "url": "https://gg88live.tv/nhap-code",
            "filter_group": "multi_site_strict",
            "priority": 53,
            "has_video": False,
            "enabled": True,
            "bot_code_lists": True,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["gg88live.tv"],
            "domain": "gg88live.tv",
            "content_mode": 'spoiler_text',
            "spoiler_only": False,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1002673982744: {
            "name": "78win - PHÁT CODE MỖI NGÀY",
            "username": "FreeCode_78win",
            "url": "https://code78k.online/",
            "filter_group": "78win",
            "priority": 25,
            "has_video": True,
            "enabled": SEVEN8WIN_ENABLED,
            "spoiler_only": False,
            "ocr_enabled": True,
            "ocr_video_enabled": True,
            "ocr_crops": [None],
            "ocr_single_code_mode": False,
            "ocr_require_consensus": False,
            "max_ocr_codes_per_batch": 20,
            "max_codes_per_message": 20,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["code78k.online"],
            "domain": "code78k.online",
            "content_mode": 'spoiler_text_media',
            "ocr_video_priority": True,
            "llwin_kt_enabled": False,
            "require_two_special_chars": True,
        },
        -1002681803405: {
            "name": "78win - KÊNH CHÍNH THỨC",
            "username": "official78wins",
            "url": "https://code78k.online/",
            "filter_group": "78win",
            "priority": 26,
            "has_video": False,
            "enabled": SEVEN8WIN_ENABLED,
            "spoiler_only": False,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "max_codes_per_message": 20,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["code78k.online"],
            "domain": "code78k.online",
            "content_mode": 'spoiler_text',
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
            "require_two_special_chars": True,
        },
        -1002402298595: {
            "name": "F168 | Kênh Chính Thức",
            "username": "f168",
            "url": "https://www.f168km.info/",
            "filter_group": "f168",
            "priority": 27,
            "has_video": False,
            "enabled": F168_ENABLED,
            "spoiler_only": False,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "max_codes_per_message": 10,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["f168km.info"],
            "domain": "f168km.info",
            "content_mode": 'f168_no_spoiler',
            "f168_skip_if_spoiler": True,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        -1003039269677: {
            "name": "FLY88 | Kênh Chính Thức",
            "username": "fly88",
            "url": "https://fly88code.com/",
            "filter_group": "fly88",
            "priority": 28,
            "has_video": False,
            "enabled": FLY88_ENABLED,
            "spoiler_only": False,
            "ocr_enabled": True,
            "ocr_video_enabled": False,
            "ocr_code_lengths": [9],
            "strict_code_shape": True,
            "ocr_single_code_mode": False,
            "max_ocr_codes_per_batch": 4,
            "max_codes_per_message": 10,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["fly88code.com"],
            "domain": "fly88code.com",
            "content_mode": 'fly88_link_image',
            "fly88_image_link_required": True,
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
        7782419371: {
            "name": "F8BET - TRANG CHÍNH THỨC",
            "username": "F8BETCHINHTHUC_BOT",
            "url": "https://f8bet9.co/CODE",
            "filter_group": "f8bet",
            "priority": 29,
            "has_video": False,
            "enabled": F8BET_ENABLED,
            "spoiler_only": False,
            "ocr_enabled": False,
            "ocr_video_enabled": False,
            "max_codes_per_message": 10,
            "accounts": DOMAIN_ACCOUNT_OVERRIDES["f8bet9.co"],
            "domain": "f8bet9.co",
            "content_mode": 'f8bet_angle_brackets',
            "ocr_video_priority": False,
            "llwin_kt_enabled": False,
        },
    }

    # Nếu không có env override, các nhóm được derive sau khi class hoàn tất
    # từ filter_group trong CHANNEL_CONFIG để không bị lệch khi thêm/bớt chat.
    QQ88_CHAT_IDS = get_int_list_env("QQ88_CHAT_IDS", ())
    HI88_CHAT_IDS = get_int_list_env("HI88_CHAT_IDS", ())

    # ==========================================
    # 🚫 BLACKLIST
    # ==========================================
    CODE_BLACKLIST = [
        "COM", "HTTP", "HTTPS", "WWW",
        "FACEBOOK", "TELEGRAM",
        "CHECK", "CLIP", "VUI", "BOT",
        "DAILY", "TRUYCAP", "BANCA", "NOHU",
        "ONLINE", "FREE", "CODE", "GIFTCODE",
        "MINIGAME", "GAME", "THETHAO",
        "O8THETHAO", "BONGDA", "TROLL",
        "LIVERR88", "LIVEMM88", "LIVEXX88", "LIVEGG88",
    ]

    # ==========================================
    # ⚙️ FEATURE FLAGS
    # ==========================================
    ENABLE_MONITORING = True
    TELEGRAM_ADMIN_ID = get_int_env("TELEGRAM_ADMIN_ID", 0)

    # ==========================================
    # ⏱️ TIMEOUT / SPEED
    # ==========================================
    # PATCH 2026-12-13: 300s quá ngắn - admin sửa tin (edit) sau 8 phút làm freshness.py coi mọi mã là "mới"
    # (xx88 16:22 nộp lại 6 mã cũ -> CODE_NOT_ACTIVE). 900s phủ được các lần sửa tin muộn.
    SITE_CODE_DEDUP_TTL = get_float_env("SITE_CODE_DEDUP_TTL", 900.0)
    # Số worker xử lý media đồng thời trên mỗi domain (LLwin có 4 kênh đăng video cùng lúc)
    OCR_MEDIA_WORKERS_PER_DOMAIN = get_int_env("OCR_MEDIA_WORKERS_PER_DOMAIN", 2)
    OCR_SCAN_WORKERS_PER_DOMAIN = get_int_env("OCR_SCAN_WORKERS_PER_DOMAIN", 2)
    # Tự mở lại Edge CDP khi Edge chết (edge_supervisor.py)
    EDGE_AUTO_RELAUNCH = get_bool_env("EDGE_AUTO_RELAUNCH", True)
    EDGE_AUTO_RELAUNCH_AFTER_FAILS = get_int_env("EDGE_AUTO_RELAUNCH_AFTER_FAILS", 3)
    EDGE_AUTO_RELAUNCH_COOLDOWN_SECONDS = get_float_env("EDGE_AUTO_RELAUNCH_COOLDOWN_SECONDS", 120.0)
    EDGE_AUTO_RELAUNCH_MAX_PER_HOUR = get_int_env("EDGE_AUTO_RELAUNCH_MAX_PER_HOUR", 3)
    # Mỗi site chạy đúng 2 tài khoản song song; khi 1 tài khoản SUCCESS trong ngày sẽ tự động xoay sang tài khoản kế tiếp.
    MAX_ACTIVE_ACCOUNTS_PER_DOMAIN = max(1, get_int_env("MAX_ACTIVE_ACCOUNTS_PER_DOMAIN", 2))
    # Tạm né tài khoản chưa mở tab đăng nhập (khi chạy fallback Edge CDP) để chuyển ngay mã sang tài khoản khỏe.
    MISSING_TAB_ACCOUNT_COOLDOWN_SECONDS = max(
        5.0, get_float_env("MISSING_TAB_ACCOUNT_COOLDOWN_SECONDS", 60.0)
    )
    PAGE_NAVIGATION_TIMEOUT = get_int_env("PAGE_NAVIGATION_TIMEOUT", 10000)
    FORM_SETTLE_SECONDS = get_float_env("FORM_SETTLE_SECONDS", 0.03)
    CF_WAIT_SECONDS = get_float_env("CF_WAIT_SECONDS", 1.0)
    # Edge kết nối CDP đã là trình duyệt thật; fingerprint giả có thể khiến
    # Turnstile nghi ngờ hơn. Chỉ bật khi cần A/B test với site cũ.
    STEALTH_JS_ENABLED = get_bool_env("STEALTH_JS_ENABLED", False)
    CF_POLL_INTERVAL = get_float_env("CF_POLL_INTERVAL", 0.10)
    # XX88 uses a one-time Turnstile token. Never submit when the widget exists
    # but no token is ready; waiting a little here is cheaper than burning a code.
    XX88_TURNSTILE_READY_TIMEOUT_SECONDS = get_float_env(
        "XX88_TURNSTILE_READY_TIMEOUT_SECONDS", 8.0
    )
    VERIFICATION_BUTTON_WAIT_SECONDS = get_float_env("VERIFICATION_BUTTON_WAIT_SECONDS", 1.5)
    TURNSTILE_SOLVE_WAIT_SECONDS = get_float_env("TURNSTILE_SOLVE_WAIT_SECONDS", 8.0)

    # ==========================================
    # 🧩 LLWIN GOCAPTCHA SLIDER (nối với llwin_slider.py)
    # ==========================================
    LLWIN_AUTO_SLIDER = get_bool_env("LLWIN_AUTO_SLIDER", True)
    LLWIN_MANUAL_SLIDER_MODE = get_bool_env("LLWIN_MANUAL_SLIDER_MODE", False)
    LLWIN_SLIDER_ATTEMPTS = max(1, get_int_env("LLWIN_SLIDER_ATTEMPTS", 2))
    LLWIN_SLIDER_TOTAL_TIMEOUT = max(5.0, get_float_env("LLWIN_SLIDER_TOTAL_TIMEOUT", 25.0))
    LLWIN_SLIDER_DRAG_STEPS = max(1, get_int_env("LLWIN_SLIDER_DRAG_STEPS", 1))
    LLWIN_CAPTCHA_FOREGROUND = get_bool_env("LLWIN_CAPTCHA_FOREGROUND", False)
    LLWIN_DRAG_WITHOUT_FOREGROUND = get_bool_env("LLWIN_DRAG_WITHOUT_FOREGROUND", True)
    # QQ88/HI88 manual verification: keep the exact tab visible and block the
    # domain worker until the watcher finishes, instead of immediately trying
    # the next code on a tab that is still under verification.
    MANUAL_VERIFICATION_FOREGROUND = get_bool_env("MANUAL_VERIFICATION_FOREGROUND", True)
    MANUAL_VERIFICATION_FOREGROUND_DOMAINS = os.getenv(
        "MANUAL_VERIFICATION_FOREGROUND_DOMAINS",
        "tangquaqq88.com,hi88-freecode.pages.dev",
    )
    FOREGROUND_ON_VERIFICATION_SUBMIT = get_bool_env("FOREGROUND_ON_VERIFICATION_SUBMIT", True)
    # Tự động đưa TẤT CẢ cửa sổ Edge CDP (vd: cả 2 cửa sổ trên 2 màn hình) nổi lên khi nhập mã
    BRING_ALL_BROWSER_WINDOWS_ON_SUBMIT = get_bool_env("BRING_ALL_BROWSER_WINDOWS_ON_SUBMIT", True)
    PENDING_VERIFY_WATCH_SECONDS = get_float_env("PENDING_VERIFY_WATCH_SECONDS", 180.0)
    PENDING_VERIFY_WORKER_WAIT_SECONDS = get_float_env("PENDING_VERIFY_WORKER_WAIT_SECONDS", 210.0)
    VERIFY_BUTTON_POST_SOLVE_WAIT_SECONDS = get_float_env("VERIFY_BUTTON_POST_SOLVE_WAIT_SECONDS", 4.0)
    VERIFICATION_RESULT_POPUP_WAIT_SECONDS = get_float_env("VERIFICATION_RESULT_POPUP_WAIT_SECONDS", 3.0)
    # Token Turnstile sống ~300s; coi là hết hạn sau ngần này giây (chừa dư).
    TURNSTILE_TOKEN_MAX_AGE_SECONDS = get_float_env("TURNSTILE_TOKEN_MAX_AGE_SECONDS", 240.0)
    SPOILER_FAST_PATH = get_bool_env("SPOILER_FAST_PATH", True)
    SPOILER_ONLY_MODE = get_bool_env("SPOILER_ONLY_MODE", False)
    SPOILER_PRIORITY_HOT = get_bool_env("SPOILER_PRIORITY_HOT", True)

    MAX_CONCURRENT_SUBMITS            = get_int_env("MAX_CONCURRENT_SUBMITS", 32)
    MAX_CONCURRENT_SUBMITS_PER_DOMAIN = get_int_env("MAX_CONCURRENT_SUBMITS_PER_DOMAIN", 8)
    # Giữ tương thích với .env cũ.
    SINGLE_ROUND_PER_BATCH            = get_bool_env("SINGLE_ROUND_PER_BATCH", True)
    # False (mặc định): gặp Turnstile chưa xác minh thì BỎ code và tạm dừng domain,
    # không retry. True: giữ hành vi cũ (retry theo backoff, tốn tab).
    PENDING_VERIFICATION_RETRY        = get_bool_env("PENDING_VERIFICATION_RETRY", False)
    PENDING_DOMAIN_COOLDOWN_SECONDS   = get_float_env("PENDING_DOMAIN_COOLDOWN_SECONDS", 45.0)
    MAX_RETRIES_PER_ACCOUNT           = get_int_env("MAX_RETRIES_PER_ACCOUNT", 1)
    # Separate retry budget for XX88 verification failures. This avoids turning
    # every NO_RESULT into a duplicate submit just to recover from CAPTCHA_INVALID.
    XX88_CAPTCHA_RETRIES              = get_int_env("XX88_CAPTCHA_RETRIES", 1)
    RETRY_ON_TIMEOUT                  = get_bool_env("RETRY_ON_TIMEOUT", True)
    # Timeout tổng cho một lượt submit browser: lấy tab, điều hướng, fill,
    # xác minh và đọc kết quả. Timeout đọc kết quả vẫn cấu hình riêng theo site.
    SUBMIT_TIMEOUT_SECONDS            = get_float_env("SUBMIT_TIMEOUT_SECONDS", 45.0)

    RATE_LIMIT_BACKOFF_SECONDS = get_float_env("RATE_LIMIT_BACKOFF_SECONDS", 2.0)

    REQUESTS_PER_MINUTE = get_int_env("REQUESTS_PER_MINUTE", 120)
    MAX_BURST           = get_int_env("MAX_BURST", 8)

    # Per-domain browser & hybrid rate limits (7 site HYBRID mặc định burst=8 để bắn đồng bộ 1 tin tối đa 8 mã).
    DOMAIN_RATE_LIMITS = {
        "getcodexx8bonus.pages.dev": (get_int_env("XX8_REQUESTS_PER_MINUTE", 5), get_int_env("XX8_MAX_BURST", 1)),
        "tangquaqq88.com": (get_int_env("QQ88_REQUESTS_PER_MINUTE", REQUESTS_PER_MINUTE), get_int_env("QQ88_MAX_BURST", MAX_BURST)),
        "hi88-freecode.pages.dev": (get_int_env("HI88_REQUESTS_PER_MINUTE", REQUESTS_PER_MINUTE), get_int_env("HI88_MAX_BURST", MAX_BURST)),
        "livemm88.net": (get_int_env("MM88_REQUESTS_PER_MINUTE", REQUESTS_PER_MINUTE), get_int_env("MM88_MAX_BURST", MAX_BURST)),
        "rr88live02.com": (get_int_env("RR88_REQUESTS_PER_MINUTE", REQUESTS_PER_MINUTE), get_int_env("RR88_MAX_BURST", MAX_BURST)),
        "xx88code.com": (get_int_env("XX88_REQUESTS_PER_MINUTE", REQUESTS_PER_MINUTE), get_int_env("XX88_MAX_BURST", MAX_BURST)),
        "gg88live.tv": (get_int_env("GG88_REQUESTS_PER_MINUTE", REQUESTS_PER_MINUTE), get_int_env("GG88_MAX_BURST", MAX_BURST)),
        "b33code.net": (get_int_env("B33_REQUESTS_PER_MINUTE", REQUESTS_PER_MINUTE), get_int_env("B33_MAX_BURST", MAX_BURST)),
        "v79code.com": (get_int_env("V79_REQUESTS_PER_MINUTE", REQUESTS_PER_MINUTE), get_int_env("V79_MAX_BURST", MAX_BURST)),
        "e39code.com": (get_int_env("E39_REQUESTS_PER_MINUTE", REQUESTS_PER_MINUTE), get_int_env("E39_MAX_BURST", MAX_BURST)),
        "code78k.online": (get_int_env("SEVEN8WIN_REQUESTS_PER_MINUTE", REQUESTS_PER_MINUTE), get_int_env("SEVEN8WIN_MAX_BURST", MAX_BURST)),
        "f168km.info": (get_int_env("F168_REQUESTS_PER_MINUTE", REQUESTS_PER_MINUTE), get_int_env("F168_MAX_BURST", MAX_BURST)),
        "fly88code.com": (get_int_env("FLY88_REQUESTS_PER_MINUTE", REQUESTS_PER_MINUTE), get_int_env("FLY88_MAX_BURST", MAX_BURST)),
        "f8bet9.co": (get_int_env("F8BET_REQUESTS_PER_MINUTE", REQUESTS_PER_MINUTE), get_int_env("F8BET_MAX_BURST", MAX_BURST)),
    }

    # PATCH_MARKER_2026-12-15-xx8-account-cooldown
    # Khoảng nghỉ tối thiểu (giây) giữa hai lượt gửi của CÙNG một tài khoản trên một domain.
    # XX8: log cho thấy cách >=12s thì không bị chặn, <12s thì bị chặn; mặc định 13s để dư 1s.
    DOMAIN_ACCOUNT_MIN_INTERVAL_SECONDS = {
        "getcodexx8bonus.pages.dev": get_float_env("XX8_ACCOUNT_MIN_INTERVAL_SECONDS", 13.0),
    }

    # v4.7.7: khi một domain trả 429, tạm dừng toàn bộ bộ giới hạn của domain đó
    # (các lượt đang xếp hàng không bắn tiếp vào cửa sổ bị phạt). Dùng giá trị lớn hơn
    # giữa Retry-After của site và số giây này; trần RATE_LIMIT_DOMAIN_PENALTY_MAX_SECONDS.
    RATE_LIMIT_DOMAIN_PENALTY_SECONDS = get_float_env("RATE_LIMIT_DOMAIN_PENALTY_SECONDS", 8.0)
    RATE_LIMIT_DOMAIN_PENALTY_MAX_SECONDS = get_float_env("RATE_LIMIT_DOMAIN_PENALTY_MAX_SECONDS", 60.0)

    # ==========================================
    # ⚡ TELEGRAM REALTIME / QUEUE
    # ==========================================
    MESSAGE_QUEUE_MAXSIZE      = get_int_env("MESSAGE_QUEUE_MAXSIZE", 500)  # PATCH_MARKER_2026-12-15-message-flow-p0
    MESSAGE_WORKERS            = get_int_env("MESSAGE_WORKERS", 12)
    MAX_CONCURRENT_PROCESSING  = get_int_env("MAX_CONCURRENT_PROCESSING", 16)
    OCR_MEDIA_QUEUE_MAXSIZE    = get_int_env("OCR_MEDIA_QUEUE_MAXSIZE", 32)
    # XX88 video codes observed by this bot are fixed-width 6-char alnum tokens.
    # Requiring the expected width and >=2 plausible tokens in a frame prevents
    # banner words (e.g. DANHMING) from triggering OCR early-exit.
    XX88_OCR_CODE_LENGTH       = get_int_env("XX88_OCR_CODE_LENGTH", 6)
    XX88_OCR_MIN_CODES_PER_FRAME = get_int_env("XX88_OCR_MIN_CODES_PER_FRAME", 2)

    HEARTBEAT_INTERVAL            = get_float_env("HEARTBEAT_INTERVAL", 300.0)
    # PATCH_MARKER_2026-12-15-telegram-updates-p0: mặc định bật catch-up thật
    # trong Telethon để nạp update_state và lấy difference sau offline/reconnect.
    TELEGRAM_CATCH_UP             = get_bool_env("TELEGRAM_CATCH_UP", True)
    # PATCH_MARKER_2026-12-15-telegram-push-p0: device push chỉ bật khi có
    # token thật trong file riêng. Mặc định 0/rỗng = tắt, MTProto Updates là
    # đường chính cho bot desktop luôn online. Không đặt token trong .env.
    TELEGRAM_PUSH_TOKEN_TYPE      = get_int_env("TELEGRAM_PUSH_TOKEN_TYPE", 0)
    TELEGRAM_PUSH_TOKEN_FILE      = os.getenv("TELEGRAM_PUSH_TOKEN_FILE", "").strip()
    TELEGRAM_PUSH_SECRET_FILE     = os.getenv("TELEGRAM_PUSH_SECRET_FILE", "").strip()
    TELEGRAM_PUSH_NO_MUTED        = get_bool_env("TELEGRAM_PUSH_NO_MUTED", False)
    TELEGRAM_PUSH_APP_SANDBOX     = get_bool_env("TELEGRAM_PUSH_APP_SANDBOX", False)
    TELEGRAM_PUSH_REREGISTER_HOURS = get_float_env("TELEGRAM_PUSH_REREGISTER_HOURS", 24.0)
    TELEGRAM_PUSH_UNREGISTER_ON_SHUTDOWN = get_bool_env("TELEGRAM_PUSH_UNREGISTER_ON_SHUTDOWN", False)
    # Telegram KHÔNG luôn đẩy tin kênh theo thời gian thực (tài khoản vào nhiều kênh
    # -> tin chỉ về theo lượt kiểm tra 15 phút của Telethon). TelegramReceiver (tg_ingest.py)
    # hỏi Telegram TUẦN TỰ: mỗi lần chỉ 1 request GetPeerDialogs cho cả 31 kênh, xong mới
    # tới lượt kế. Đây là khoảng cách tối thiểu giữa 2 lần BẮT ĐẦU poll. Đặt 0 để tắt poll.
    # PATCH_MARKER_2026-12-15-telegram-updates-p0: push là đường chính,
    # GetPeerDialogs chỉ là lưới cold 60s.
    CHANNEL_POLL_INTERVAL         = get_float_env("CHANNEL_POLL_INTERVAL", 60.0)
    # Request poll treo quá số giây này thì bỏ và bắn lại ngay.
    CHANNEL_POLL_REQUEST_TIMEOUT  = get_float_env("CHANNEL_POLL_REQUEST_TIMEOUT", 6.0)
    # Timeout khi phải gọi thêm get_messages (nhiều tin mới cùng lúc, tin sửa thiếu dữ liệu).
    CHANNEL_POLL_FETCH_TIMEOUT    = get_float_env("CHANNEL_POLL_FETCH_TIMEOUT", 8.0)
    # Reconnect theo THỜI GIAN: sau chừng này giây KHÔNG có phản hồi poll OK nào thì đóng
    # connection cho watchdog nối lại; tối thiểu cách nhau COOLDOWN giây. (Thay cho cơ chế
    # đếm "N timeout liên tiếp" cũ vốn gây bão reconnect.)
    POLL_STALL_RECONNECT_SECONDS    = get_float_env("POLL_STALL_RECONNECT_SECONDS", 45.0)
    POLL_RECONNECT_COOLDOWN_SECONDS = get_float_env("POLL_RECONNECT_COOLDOWN_SECONDS", 120.0)
    # Telegram giới hạn tần suất GetPeerDialogs (FloodWait ~4-5s, đo từ log: ~12 phản hồi OK/phút).
    # Receiver tự học nhịp poll từ FloodWait; đây là trần của nhịp tự học (giây) và số lần poll OK
    # liên tiếp không bị FloodWait trước khi thử nới nhịp xuống 5%.
    CHANNEL_POLL_MAX_INTERVAL     = get_float_env("CHANNEL_POLL_MAX_INTERVAL", 15.0)
    CHANNEL_POLL_FLOOD_DECAY_AFTER = get_int_env("CHANNEL_POLL_FLOOD_DECAY_AFTER", 60)
    TELEGRAM_INBOX_RECOVERY_MODE  = os.getenv(
        "TELEGRAM_INBOX_RECOVERY_MODE",
        "live_only",
    ).strip().lower()
    if TELEGRAM_INBOX_RECOVERY_MODE not in {"at_least_once", "live_only"}:
        logging.getLogger(__name__).warning(
            "⚠️ TELEGRAM_INBOX_RECOVERY_MODE=%r không hợp lệ; dùng live_only",
            TELEGRAM_INBOX_RECOVERY_MODE,
        )
        TELEGRAM_INBOX_RECOVERY_MODE = "live_only"
    # Chỉ nhận callback NewMessage/MessageEdited từ CHANNEL_CONFIG ngay tại
    # Telethon, sau đó quick() kiểm tra lại để phòng filter/entity edge cases.
    # Tắt cờ này chỉ dành cho chẩn đoán; Raw update probe vẫn luôn toàn cục.
    TELEGRAM_FILTER_AT_SOURCE     = get_bool_env("TELEGRAM_FILTER_AT_SOURCE", True)
    # Register the fast NewMessage path without a Telethon chats-filter; the receiver
    # still enforces CHANNEL_CONFIG itself. This avoids peer/filter edge cases that can
    # leave the bot dependent on the 5s fallback poll.
    TELEGRAM_PUSH_UNFILTERED      = get_bool_env("TELEGRAM_PUSH_UNFILTERED", True)
    # Raw update diagnostics used during troubleshooting only. Processing every
    # Telegram raw update adds needless work on busy accounts, so keep it off.
    TELEGRAM_RAW_DIAGNOSTICS      = get_bool_env("TELEGRAM_RAW_DIAGNOSTICS", False)
    # Chỉ bật khi chẩn đoán peer/channel ID; mặc định không log mọi event
    # Telegram để tránh làm nghẽn event loop.

    DOMAIN_QUEUE_MAXSIZE = get_int_env("DOMAIN_QUEUE_MAXSIZE", 100)
    TELEGRAM_INBOX_DB_PATH = os.getenv("TELEGRAM_INBOX_DB_PATH", "data/telegram_inbox.db")
    TELEGRAM_INBOX_LEASE_SECONDS = get_int_env("TELEGRAM_INBOX_LEASE_SECONDS", 60)
    TELEGRAM_INBOX_DRAIN_BATCH = get_int_env("TELEGRAM_INBOX_DRAIN_BATCH", 100)
    # Poll nhanh hơn để row mới không phải chờ nửa giây trước khi vào worker.
    TELEGRAM_INBOX_DRAIN_INTERVAL = get_float_env("TELEGRAM_INBOX_DRAIN_INTERVAL", 0.05)
    TELEGRAM_INBOX_ENQUEUE_RETRIES = get_int_env("TELEGRAM_INBOX_ENQUEUE_RETRIES", 3)
    SHUTDOWN_MESSAGE_DRAIN_TIMEOUT = get_float_env("SHUTDOWN_MESSAGE_DRAIN_TIMEOUT", 3.0)
    SHUTDOWN_SUBMIT_DRAIN_TIMEOUT = get_float_env("SHUTDOWN_SUBMIT_DRAIN_TIMEOUT", 5.0)

    # ✅ FIX RETRY-STORM: trước đây DurableInbox.retry() không có giới hạn số
    # lần thử → 1 tin nhắn lỗi (site trả NO_RESULT liên tục, CDP mất kết nối...)
    # bị replay lại vô hạn mỗi vài giây, chiếm slot xử lý và làm trễ tin nhắn
    # mới. Giờ mọi retry đi qua DurableInbox.retry_or_fail(), bị chặn ở
    # MAX_INBOX_ATTEMPTS lần thử với backoff tăng dần (INBOX_RETRY_BASE_DELAY
    # → nhân đôi mỗi lần, trần ở INBOX_RETRY_MAX_DELAY).
    MAX_INBOX_ATTEMPTS = get_int_env("MAX_INBOX_ATTEMPTS", 5)
    INBOX_RETRY_BASE_DELAY = get_float_env("INBOX_RETRY_BASE_DELAY", 0.5)
    INBOX_RETRY_MAX_DELAY = get_float_env("INBOX_RETRY_MAX_DELAY", 15.0)

    # Quét dọn định kỳ các dòng 'pending' bị kẹt quá lâu (lỗi không xác định,
    # crash giữa chừng...) — giftcode gần như luôn hết hạn trước mốc này nên
    # an toàn khi bỏ qua, tránh backlog cũ tiếp tục dồn ứ queue.
    INBOX_MAX_PENDING_AGE_SECONDS = get_float_env("INBOX_MAX_PENDING_AGE_SECONDS", 900.0)
    INBOX_PENDING_SWEEP_INTERVAL_SECONDS = get_float_env("INBOX_PENDING_SWEEP_INTERVAL_SECONDS", 300.0)

    # Tuổi tối đa (giây) của một mã/tin trước khi chiếm tab trình duyệt.
    # QQ88/HI88 chỉ có 1 tab nên xử lý tuần tự; mã cũ trong hàng đợi làm mã
    # mới bị trễ. Quá ngưỡng này sẽ bị bỏ qua ngay khi lấy khỏi hàng đợi.
    # Đặt 0 để tắt (hành vi cũ).
    CODE_MAX_AGE_SECONDS = get_float_env("CODE_MAX_AGE_SECONDS", 60.0)

    # ==========================================
    # ⚙️ WATCHDOG / MISC
    # ==========================================
    INPUT_CACHE_CLEANUP_INTERVAL = get_float_env("INPUT_CACHE_CLEANUP_INTERVAL", 30.0)

    # ==========================================
    # 🆕 OCR media (whitelist theo channel; streaming video giới hạn theo domain)
    # ==========================================
    OCR_CONFIDENCE_THRESHOLD = get_float_env("OCR_CONFIDENCE_THRESHOLD", 0.70)
    # XX88 dùng crop bao phủ toàn vùng code; không chạy inference toàn ảnh
    # lần hai khi crop ít text để giữ latency thấp và tránh nhân đôi CPU.
    OCR_CROP_FALLBACK = get_bool_env("OCR_CROP_FALLBACK", False)
    # Giới hạn cạnh dài trước inference để giảm đáng kể số pixel cần xử lý.
    OCR_MAX_IMAGE_SIDE = get_int_env("OCR_MAX_IMAGE_SIDE", 1280)
    OCR_MIN_CROP_WIDTH = get_int_env("OCR_MIN_CROP_WIDTH", 300)
    # Cho phép xử lý song song có kiểm soát khi nhiều ảnh tới cùng lúc.
    # RapidOCR dùng chung engine singleton; không nên đặt quá cao trên CPU.
    MAX_CONCURRENT_OCR = get_int_env("MAX_CONCURRENT_OCR", 2)
    # Danh sách trống bật tải theo chunk và quét song song cho mọi site có OCR video.
    OCR_STREAMING_ENABLED = get_bool_env("OCR_STREAMING_ENABLED", True)
    OCR_STREAMING_DOMAINS = frozenset(
        item.strip().lower()
        for item in os.getenv(
            "OCR_STREAMING_DOMAINS",
            "",
        ).split(",")
        if item.strip()
    )
    OCR_STREAMING_VIDEO_ONLY = get_bool_env("OCR_STREAMING_VIDEO_ONLY", True)
    VIDEO_OCR_MAX_FRAMES = get_int_env("VIDEO_OCR_MAX_FRAMES", 3)
    # Tải media là bottleneck I/O chính; OCR vẫn giữ MAX_CONCURRENT_OCR=2
    # để không làm nghẽn CPU/RAM.
    MAX_CONCURRENT_MEDIA_DOWNLOADS = get_int_env("MAX_CONCURRENT_MEDIA_DOWNLOADS", 3)
    FAST_TELEGRAM_DOWNLOAD = get_bool_env("FAST_TELEGRAM_DOWNLOAD", False)
    FAST_DOWNLOAD_MIN_BYTES = get_int_env("FAST_DOWNLOAD_MIN_BYTES", 4 * 1024 * 1024)
    FAST_DOWNLOAD_WORKERS = get_int_env("FAST_DOWNLOAD_WORKERS", 6)
    FAST_DOWNLOAD_CHUNK_KB = get_int_env("FAST_DOWNLOAD_CHUNK_KB", 512)
    # Cạnh dài tối đa đưa vào model detect của RapidOCR (0 = dùng mặc định thư viện)
    OCR_DET_LIMIT_SIDE = get_int_env("OCR_DET_LIMIT_SIDE", 640)
    OCR_FAST_PATH = get_bool_env("OCR_FAST_PATH", True)
    OCR_FAST_MIN_CHARS = get_int_env("OCR_FAST_MIN_CHARS", 8)
    OCR_FAST_VARIANTS = get_int_env("OCR_FAST_VARIANTS", 1)
    OCR_SKIP_CLS = get_bool_env("OCR_SKIP_CLS", True)  # bỏ bước nhận diện hướng chữ, nhanh hơn
    # Cache kết quả theo hash nội dung media + tham số OCR để tránh chạy lại
    # RapidOCR khi Telegram giao lại cùng một ảnh/video trong thời gian ngắn.
    OCR_CACHE_TTL_SECONDS = get_float_env("OCR_CACHE_TTL_SECONDS", 600.0)
    OCR_CACHE_MAX_ENTRIES = get_int_env("OCR_CACHE_MAX_ENTRIES", 128)
    OCR_DEBUG_SAVE_FRAMES = get_bool_env("OCR_DEBUG_SAVE_FRAMES", False)
    OCR_DEBUG_TIMING = get_bool_env("OCR_DEBUG_TIMING", False)
    MEDIA_DOWNLOAD_RETRIES = get_int_env("MEDIA_DOWNLOAD_RETRIES", 1)
    MEDIA_DOWNLOAD_RETRY_DELAY = get_float_env("MEDIA_DOWNLOAD_RETRY_DELAY", 0.5)
    MEDIA_DOWNLOAD_MAX_SIZE_MB = get_int_env("MEDIA_DOWNLOAD_MAX_SIZE_MB", 200)
    MAX_OCR_VIDEO_MB = get_float_env("MAX_OCR_VIDEO_MB", 50.0)
    LLWIN_MAX_OCR_VIDEO_MB = get_float_env("LLWIN_MAX_OCR_VIDEO_MB", 50.0)
    XX8_MAX_OCR_VIDEO_MB = get_float_env("XX8_MAX_OCR_VIDEO_MB", 45.0)
    MEDIA_DOWNLOAD_TIMEOUT_SECONDS = get_float_env("MEDIA_DOWNLOAD_TIMEOUT_SECONDS", 25.0)
    # Dọn các thư mục media OCR bị sót sau crash theo chu kỳ 3 ngày.
    MEDIA_CLEANUP_INTERVAL_SECONDS = get_int_env(
        "MEDIA_CLEANUP_INTERVAL_SECONDS", 3 * 24 * 60 * 60
    )
    OCR_TEMP_DIR_MAX_AGE_SECONDS = get_int_env(
        "OCR_TEMP_DIR_MAX_AGE_SECONDS", 3 * 24 * 60 * 60
    )
    MAX_OCR_CODES_PER_BATCH = get_int_env("MAX_OCR_CODES_PER_BATCH", 4)
    PAUSE_OCR_ON_HIGH_CPU = get_bool_env("PAUSE_OCR_ON_HIGH_CPU", True)
    OCR_CPU_THRESHOLD = get_int_env("OCR_CPU_THRESHOLD", 85)
    OCR_RAM_PAUSE_THRESHOLD = get_int_env("OCR_RAM_PAUSE_THRESHOLD", 90)
    OCR_RAM_WARN_THRESHOLD = get_int_env("OCR_RAM_WARN_THRESHOLD", 85)
    HEALTH_CHECK_INTERVAL = get_float_env("HEALTH_CHECK_INTERVAL", 30.0)
    HEALTH_BREACH_CONFIRM_COUNT = get_int_env("HEALTH_BREACH_CONFIRM_COUNT", 2)
    QUEUE_SOFT_LIMIT_PCT = get_float_env("QUEUE_SOFT_LIMIT_PCT", 0.75)
    QUEUE_HARD_LIMIT_PCT = get_float_env("QUEUE_HARD_LIMIT_PCT", 0.95)
    QUEUE_CLEANUP_ON_SOFT_LIMIT = get_bool_env("QUEUE_CLEANUP_ON_SOFT_LIMIT", False)
    QUEUE_CLEANUP_TARGET_PCT = get_float_env("QUEUE_CLEANUP_TARGET_PCT", 0.50)
    QUEUE_CHECK_INTERVAL = get_float_env("QUEUE_CHECK_INTERVAL", 5.0)

    # ==========================================
    # 🆕 LOG ROTATION
    # ==========================================
    LOG_ROTATION_MAX_BYTES    = get_int_env("LOG_ROTATION_MAX_BYTES", 10_485_760)
    LOG_ROTATION_BACKUP_COUNT = get_int_env("LOG_ROTATION_BACKUP_COUNT", 5)

    # ==========================================
    # 🌐 BROWSER-ONLY
    # ==========================================
    BROWSER_ONLY = True
    BROWSER_CIRCUIT_FAILURE_THRESHOLD = get_int_env("BROWSER_CIRCUIT_FAILURE_THRESHOLD", 3)
    BROWSER_CIRCUIT_COOLDOWN_SECONDS = get_float_env("BROWSER_CIRCUIT_COOLDOWN_SECONDS", 60.0)

    # Direct In-Page API (chạy fetch() ngay trong tab Edge bằng cookie + Turnstile thật)
    DIRECT_INPAGE_API_ENABLED = get_bool_env("DIRECT_INPAGE_API_ENABLED", True)
    DIRECT_INPAGE_API_DISABLED_DOMAINS = os.getenv("DIRECT_INPAGE_API_DISABLED_DOMAINS", "").strip()
    DIRECT_INPAGE_API_TIMEOUT_SECONDS = get_float_env("DIRECT_INPAGE_API_TIMEOUT_SECONDS", 12.0)
    DIRECT_API_TURNSTILE_WAIT_SECONDS = get_float_env("DIRECT_API_TURNSTILE_WAIT_SECONDS", 6.5)
    TURNSTILE_PROACTIVE_REFRESH_SECONDS = get_float_env("TURNSTILE_PROACTIVE_REFRESH_SECONDS", 210.0)

    # Pre-open tabs & Dual-Window Auto-Split (tự tách 2 cửa sổ Trái/Phải và chia đều tab lúc khởi động)
    PREOPEN_DOMAIN_TABS = get_bool_env("PREOPEN_DOMAIN_TABS", True)
    PREOPEN_DOMAIN_TABS_CONCURRENCY = get_int_env("PREOPEN_DOMAIN_TABS_CONCURRENCY", 3)
    PREOPEN_TABS_PER_DOMAIN = get_int_env("PREOPEN_TABS_PER_DOMAIN", 2)
    # Site bắn qua API HybridV5 (:5000) chỉ cần mở đúng 1 tab trên Edge để Tampermonkey lấy 8 token;
    # 2 tài khoản (1 mạng nhà + 1 TMProxy) đọc thẳng từ danh sách tài khoản, không cần mở đủ 2 tab/site.
    PREOPEN_TABS_PER_HYBRID_DOMAIN = max(1, get_int_env("PREOPEN_TABS_PER_HYBRID_DOMAIN", 1))
    PREOPEN_PREFILL_USERNAMES = get_bool_env("PREOPEN_PREFILL_USERNAMES", True)
    # Để trống = mở tất cả site đang bật; hoặc liệt kê đúng danh sách site cần mở sẵn lúc khởi động.
    PREOPEN_DOMAINS = tuple(
        item.strip().lower()
        for item in os.getenv("PREOPEN_DOMAINS", "").split(",")
        if item.strip()
    )
    AUTO_SPLIT_DUAL_WINDOWS = get_bool_env("AUTO_SPLIT_DUAL_WINDOWS", True)
    # Site tách 1 tab sang cửa sổ Trái + 1 tab sang cửa sổ Phải (mặc định: llwincode.com)
    DUAL_WINDOW_SPLIT_DOMAINS = tuple(
        item.strip().lower()
        for item in os.getenv("DUAL_WINDOW_SPLIT_DOMAINS", "llwincode.com").split(",")
        if item.strip()
    )
    # Nhóm site mở ở cửa sổ TRÁI (theo thứ tự từ trái sang phải)
    DUAL_WINDOW_LEFT_DOMAINS = tuple(
        item.strip().lower()
        for item in os.getenv(
            "DUAL_WINDOW_LEFT_DOMAINS",
            "v79code.com,e39code.com,b33code.net,rr88live02.com,s8.codes",
        ).split(",")
        if item.strip()
    )
    # Nhóm site mở ở cửa sổ PHẢI (theo thứ tự từ trái sang phải)
    DUAL_WINDOW_RIGHT_DOMAINS = tuple(
        item.strip().lower()
        for item in os.getenv(
            "DUAL_WINDOW_RIGHT_DOMAINS",
            "gg88live.tv,xx88code.com,livemm88.net,getcodexx8bonus.pages.dev,codecm88.com",
        ).split(",")
        if item.strip()
    )
    # Kích thước / vị trí cửa sổ Edge lúc khởi động:
    # - "792x689" (mặc định): mở mỗi cửa sổ đúng 792 x 689, đặt 2 cửa sổ kề nhau giữa-dưới màn hình.
    # - "auto": tự chia đôi toàn bộ chiều rộng & chiều cao màn hình (trừ Taskbar).
    # - "x1,y1,w1,h1|x2,y2,w2,h2": đặt tọa độ & kích thước cố định cho từng cửa sổ.
    DUAL_WINDOW_GEOMETRY = os.getenv("DUAL_WINDOW_GEOMETRY", "792x689").strip() or "792x689"
    EDGE_PROFILE_DIR = os.getenv("EDGE_PROFILE_DIR", "").strip()
    CHANNEL_BOOTSTRAP_LOOKBACK = get_int_env("CHANNEL_BOOTSTRAP_LOOKBACK", 20)
    LIVE_START_GRACE_SECONDS = get_float_env("LIVE_START_GRACE_SECONDS", 1.0)

    TAB_KEEPALIVE_ENABLED = get_bool_env("TAB_KEEPALIVE_ENABLED", True)
    TAB_KEEPALIVE_INTERVAL_SECONDS = get_float_env("TAB_KEEPALIVE_INTERVAL_SECONDS", 20.0)
    TAB_KEEPALIVE_CONCURRENCY = get_int_env("TAB_KEEPALIVE_CONCURRENCY", 2)
    TAB_KEEPALIVE_DOMAINS = os.getenv("TAB_KEEPALIVE_DOMAINS", "").strip()
    TAB_KEEPALIVE_LIFECYCLE_ACTIVE = get_bool_env("TAB_KEEPALIVE_LIFECYCLE_ACTIVE", True)
    TAB_KEEPALIVE_FOCUS_EMULATION = get_bool_env("TAB_KEEPALIVE_FOCUS_EMULATION", True)
    TAB_KEEPALIVE_WEB_LOCK = get_bool_env("TAB_KEEPALIVE_WEB_LOCK", True)
    TAB_KEEPALIVE_REVIVE = get_bool_env("TAB_KEEPALIVE_REVIVE", True)
    TAB_HOP_ENABLED = get_bool_env("TAB_HOP_ENABLED", True)
    TAB_HOP_DWELL_SECONDS = get_float_env("TAB_HOP_DWELL_SECONDS", 1.2)
    TAB_HOP_POLL_SECONDS = get_float_env("TAB_HOP_POLL_SECONDS", 0.10)
    TAB_HOP_RR88_BUDGET_SECONDS = get_float_env("TAB_HOP_RR88_BUDGET_SECONDS", 2.0)
    TAB_PREWARM_ON_MESSAGE = get_bool_env("TAB_PREWARM_ON_MESSAGE", False)
    TAB_PREWARM_MIN_GAP_SECONDS = get_float_env("TAB_PREWARM_MIN_GAP_SECONDS", 5.0)
    TAB_PREWARM_BUDGET_SECONDS = get_float_env("TAB_PREWARM_BUDGET_SECONDS", 2.0)


    # Cổng debug Edge — phải khớp với Edge đang chạy sẵn trên máy.
    # (--remote-debugging-port=<cổng này>).
    EDGE_CDP_HOST = os.getenv("EDGE_CDP_HOST", "127.0.0.1").strip() or "127.0.0.1"
    EDGE_CDP_PORT = get_int_env("EDGE_CDP_PORT", 9224)
    EDGE_CDP_CONNECT_TIMEOUT_SECONDS = get_float_env("EDGE_CDP_CONNECT_TIMEOUT_SECONDS", 15.0)
    EDGE_CDP_RECONNECT_COOLDOWN_SECONDS = get_float_env("EDGE_CDP_RECONNECT_COOLDOWN_SECONDS", 5.0)
    # Maximum tab slots per domain, including tabs opened on demand.
    TAB_POOL_SIZE = get_int_env("TAB_POOL_SIZE", 4)
    TAB_ACQUIRE_WAIT_SECONDS = get_float_env("TAB_ACQUIRE_WAIT_SECONDS", 2.0)
    # The submit path already detects verification/challenges. Probing DOM for
    # Cloudflare in TabPool.acquire adds a CDP round-trip to every submit.
    TAB_ACQUIRE_PROBE_CLOUDFLARE = get_bool_env("TAB_ACQUIRE_PROBE_CLOUDFLARE", False)
    # Deferred popup cleanup must not hold the next code for several seconds.
    DEFERRED_CLEAN_WAIT_SECONDS = get_float_env("DEFERRED_CLEAN_WAIT_SECONDS", 1.0)
    MAX_TAB_PER_DOMAIN_CAP = get_int_env("MAX_TAB_PER_DOMAIN_CAP", 5)
    # Compatibility GC settings: closed references only; live tabs are kept.
    TAB_POOL_IDLE_TTL = get_float_env("TAB_POOL_IDLE_TTL", 900.0)
    TAB_POOL_MIN_TABS_PER_DOMAIN = get_int_env("TAB_POOL_MIN_TABS_PER_DOMAIN", 2)
    # Edge RAM maintenance. Compact early; reload slowly and globally one tab
    # at a time so memory trimming never creates a reload storm.
    TAB_POOL_MEMORY_COMPACT_IDLE_SECONDS = get_float_env(
        "TAB_POOL_MEMORY_COMPACT_IDLE_SECONDS", 600.0
    )
    TAB_POOL_MEMORY_RELOAD_IDLE_SECONDS = get_float_env(
        "TAB_POOL_MEMORY_RELOAD_IDLE_SECONDS", 3600.0
    )
    TAB_POOL_MEMORY_RELOAD_MIN_GAP_SECONDS = get_float_env(
        "TAB_POOL_MEMORY_RELOAD_MIN_GAP_SECONDS", 600.0
    )
    TAB_POOL_MEMORY_MAX_RELOADS_PER_PASS = get_int_env(
        "TAB_POOL_MEMORY_MAX_RELOADS_PER_PASS", 1
    )
    TAB_POOL_MEMORY_MAX_COMPACTS_PER_PASS = get_int_env(
        "TAB_POOL_MEMORY_MAX_COMPACTS_PER_PASS", 1
    )
    TAB_POOL_MEMORY_PRESSURE_RELOAD_IDLE_SECONDS = get_float_env(
        "TAB_POOL_MEMORY_PRESSURE_RELOAD_IDLE_SECONDS", 300.0
    )
    EDGE_BLOCK_MEDIA_ASSETS = get_bool_env("EDGE_BLOCK_MEDIA_ASSETS", True)
    EDGE_IDLE_UNLOAD_MEDIA = get_bool_env("EDGE_IDLE_UNLOAD_MEDIA", True)
    AUTO_OPEN_MISSING_TABS = get_bool_env("AUTO_OPEN_MISSING_TABS", True)

    # Nhịp browser_watchdog: kiểm tra/reconnect CDP trước, rồi mới phục hồi tab.
    CDP_PING_INTERVAL = get_float_env("CDP_PING_INTERVAL", 30.0)
    EDGE_CDP_WATCHDOG_INTERVAL = get_float_env("EDGE_CDP_WATCHDOG_INTERVAL", 15.0)

    # Thời gian tối đa (ms) chờ đọc kết quả sau khi bấm submit, và nhịp
    # poll giữa các lần đọc (giây) — RESULT_POLL_INTERVAL đã có sẵn trong
    # .env (dùng chung với phần queue trước đây).
    RESULT_DETECTION_TIMEOUT = get_float_env("RESULT_DETECTION_TIMEOUT", 5000.0)
    RESULT_SELECTOR_FAST_WINDOW_SECONDS = get_float_env("RESULT_SELECTOR_FAST_WINDOW_SECONDS", 0.80)
    RESULT_POLL_INTERVAL = get_float_env("RESULT_POLL_INTERVAL", 0.05)
    MM88_FORM_SETTLE_SECONDS = get_float_env("MM88_FORM_SETTLE_SECONDS", 0.05)
    MM88_RESULT_DETECTION_TIMEOUT = get_float_env("MM88_RESULT_DETECTION_TIMEOUT", 3500.0)
    RESULT_DETECTION_TIMEOUT_BY_DOMAIN = {
        "tangquaqq88.com": get_float_env("QQ88_RESULT_DETECTION_TIMEOUT", 3500.0),
        "hi88-freecode.pages.dev": get_float_env("HI88_RESULT_DETECTION_TIMEOUT", 4500.0),
        "livemm88.net": get_float_env("MM88_RESULT_DETECTION_TIMEOUT", 4000.0),
        "rr88live02.com": get_float_env("RR88_RESULT_DETECTION_TIMEOUT", 3000.0),
        "xx88code.com": get_float_env("XX88_RESULT_DETECTION_TIMEOUT", 5000.0),
        "getcodexx8bonus.pages.dev": get_float_env("XX8_RESULT_DETECTION_TIMEOUT", 3500.0),
        "gg88live.tv": get_float_env("GG88_RESULT_DETECTION_TIMEOUT", 3500.0),
    }
    PRESERVE_PREFILLED_USERNAME = get_bool_env("PRESERVE_PREFILLED_USERNAME", True)

    # Sau bao nhiêu lần submit thì reload lại trang 1 lần cho "sạch" (thay
    # vì chỉ xoá input) — tránh trang bị phình state sau nhiều lượt submit.
    FULL_RELOAD_EVERY_N = get_int_env("FULL_RELOAD_EVERY_N", 300)

    # true = chụp ảnh + lưu HTML khi kết quả submit không rõ ràng (giúp
    # debug khi giao diện 1 site đã đổi so với lúc code chạy trước đó).
    SCREENSHOT_ON_UNKNOWN = get_bool_env("SCREENSHOT_ON_UNKNOWN", True)
    SCREENSHOT_MIN_INTERVAL_SECONDS = get_float_env("SCREENSHOT_MIN_INTERVAL_SECONDS", 60.0)
    SCREENSHOT_MAX_FILES = get_int_env("SCREENSHOT_MAX_FILES", 300)
    # Sai code/hết hạn là kết quả thường gặp; không chụp trong lúc giữ tab lock.
    SCREENSHOT_ON_FAILED = get_bool_env("SCREENSHOT_ON_FAILED", False)


# Cho phép chỉnh danh sách tài khoản từng site ngay trong .env mà không cần sửa config.py.
# Định dạng: V79_ACCOUNTS=acc_mang_nha,acc_proxy,acc_du_phong_mang_nha,acc_du_phong_proxy
# (Vị trí 1, 3 -> bắn Mạng nhà; Vị trí 2, 4 -> bắn TMProxy. Để trống = giữ nguyên DOMAIN_ACCOUNT_OVERRIDES.)
_ENV_DOMAIN_ACCOUNT_KEYS = {
    "QQ88_ACCOUNTS": "tangquaqq88.com",
    "XX88_ACCOUNTS": "xx88code.com",
    "GG88_ACCOUNTS": "gg88live.tv",
    "MM88_ACCOUNTS": "livemm88.net",
    "RR88_ACCOUNTS": "rr88live02.com",
    "LLWIN_ACCOUNTS": "llwincode.com",
    "S8_ACCOUNTS": "s8.codes",
    "XX8_ACCOUNTS": "getcodexx8bonus.pages.dev",
    "V79_ACCOUNTS": "v79code.com",
    "E39_ACCOUNTS": "e39code.com",
    "B33_ACCOUNTS": "b33code.net",
    "CM88_ACCOUNTS": "codecm88.com",
    "SEVEN8WIN_ACCOUNTS": "code78k.online",
    "F168_ACCOUNTS": "f168km.info",
    "FLY88_ACCOUNTS": "fly88code.com",
    "F8BET_ACCOUNTS": "f8bet9.co",
}
for _env_key, _dom_key in _ENV_DOMAIN_ACCOUNT_KEYS.items():
    _raw_accs = os.getenv(_env_key, "").strip()
    if not _raw_accs:
        continue
    _parsed_accs = []
    _seen_accs = set()
    for _part in _raw_accs.split(","):
        _uname = _part.strip()
        if _uname and _uname.casefold() not in _seen_accs:
            _seen_accs.add(_uname.casefold())
            _parsed_accs.append({"username": _uname, "priority": len(_parsed_accs) + 1})
    if _parsed_accs:
        Config.DOMAIN_ACCOUNT_OVERRIDES[_dom_key] = _parsed_accs

# Derive các nhóm chat và URL theo domain sau khi class đã được tạo. Cách đặt
# sau class tránh giới hạn scope của comprehension trong thân class.
@lru_cache(maxsize=64)
def _normalize_config_domain(value: str) -> str:
    """Return the canonical hostname used by all account configuration paths."""
    raw = str(value or "").strip().lower()
    if "://" in raw:
        raw = urlparse(raw).netloc or raw
    else:
        raw = raw.split("/", 1)[0]
    return raw.removeprefix("www.").strip(".")


def is_domain_enabled(domain: str) -> bool:
    """One runtime gate for ingress targets, workers, recovery and browser."""
    canonical = _normalize_config_domain(domain)
    return canonical in getattr(Config, "DOMAIN_TO_CHANNEL_URL", {})


def _build_effective_domain_accounts(canonical_domain: str) -> tuple[tuple[tuple[str, object], ...], ...]:
    """Build immutable account rows once for one canonical domain."""
    overrides = getattr(Config, "DOMAIN_ACCOUNT_OVERRIDES", {})
    source = None
    for key, value in overrides.items():
        if _normalize_config_domain(key) == canonical_domain:
            source = value
            break
    if source is None:
        merged: dict[str, dict] = {}
        for site in getattr(Config, "CHANNEL_CONFIG", {}).values():
            if _normalize_config_domain(site.get("url", "")) != canonical_domain:
                continue
            for account in site.get("accounts", []) or []:
                if not isinstance(account, dict):
                    continue
                username = str(account.get("username", "")).strip()
                if not username:
                    continue
                candidate = dict(account)
                candidate["username"] = username
                previous = merged.get(username)
                try:
                    candidate_priority = int(candidate.get("priority", 999))
                except (TypeError, ValueError):
                    candidate_priority = 999
                try:
                    previous_priority = int(previous.get("priority", 999)) if previous else 999
                except (TypeError, ValueError):
                    previous_priority = 999
                if previous is None or candidate_priority < previous_priority:
                    merged[username] = candidate
        source = merged.values()

    def _sort_key(account: dict) -> tuple[int, str]:
        try:
            priority = int(account.get("priority", 999))
        except (TypeError, ValueError):
            priority = 999
        return priority, str(account.get("username", "")).strip()

    rows = sorted(
        (
            dict(account)
            for account in source
            if isinstance(account, dict) and str(account.get("username", "")).strip()
        ),
        key=_sort_key,
    )
    return tuple(tuple(row.items()) for row in rows)


@lru_cache(maxsize=32)
def _effective_domain_accounts_cached(canonical_domain: str) -> tuple[tuple[tuple[str, object], ...], ...]:
    return _build_effective_domain_accounts(canonical_domain)


def get_effective_domain_accounts(domain: str) -> list[dict]:
    """Return copied effective accounts using a cached domain routing table.

    CHANNEL_CONFIG/DOMAIN_ACCOUNT_OVERRIDES are static after startup, so
    rescanning every configured channel for every Telegram message only adds
    CPU and function-call overhead on the hot path. Callers still receive fresh
    dict copies and cannot mutate the cache.
    """
    canonical_domain = _normalize_config_domain(domain)
    if not is_domain_enabled(canonical_domain):
        return []
    return [dict(items) for items in _effective_domain_accounts_cached(canonical_domain)]


def _normalize_active_domain(value: str) -> str:
    """Map short domain names from env to the canonical site hostname."""
    raw = str(value or "").strip().lower().removeprefix("www.")
    aliases = {
        "hi88": "hi88-freecode.pages.dev",
        "qq88": "tangquaqq88.com",
        "mm88": "livemm88.net",
        "rr88": "rr88live02.com",
        "xx88": "xx88code.com",
        "gg88": "gg88live.tv",
        "llwin": "llwincode.com",
        "cm88": "codecm88.com",  # PATCH_MARKER_2026-12-03-fullparity-v3-config
        "s8": "s8.codes",
        "xx8": "getcodexx8bonus.pages.dev",
        "v79": "v79code.com",
        "e39": "e39code.com",
        "b33": "b33code.net",
        "78win": "code78k.online",
        "f168": "f168km.info",
        "fly88": "fly88code.com",
        "f8bet": "f8bet9.co",
    }
    return aliases.get(raw, raw)


_active_domains_raw = os.getenv("ACTIVE_DOMAINS", "").strip()
if _active_domains_raw:
    _active_domains = {
        _normalize_active_domain(part)
        for part in _active_domains_raw.split(",")
        if str(part).strip()
    }
    if _active_domains:
        Config.CHANNEL_CONFIG = {
            chat_id: cfg
            for chat_id, cfg in Config.CHANNEL_CONFIG.items()
            if _normalize_active_domain(
                str(cfg.get("url", "")).split("//", 1)[-1].split("/", 1)[0]
            ) in _active_domains
        }
else:
    _active_domains = set()
Config.ACTIVE_DOMAINS = tuple(sorted(_active_domains))

# Apply site pauses before deriving the receiver, recovery and browser maps.
_paused_domains = {
    domain for domain, enabled in (
        ("tangquaqq88.com", Config.QQ88_ENABLED),
        ("code78k.online", Config.SEVEN8WIN_ENABLED),
        ("f168km.info", Config.F168_ENABLED),
        ("fly88code.com", Config.FLY88_ENABLED),
        ("f8bet9.co", Config.F8BET_ENABLED),
    ) if not enabled
}
Config.CHANNEL_CONFIG = {
    cid: site for cid, site in Config.CHANNEL_CONFIG.items()
    if _normalize_config_domain(site.get("url", "")) not in _paused_domains
}

if not os.getenv("QQ88_CHAT_IDS", "").strip():
    Config.QQ88_CHAT_IDS = tuple(
        int(cid) for cid, cfg in Config.CHANNEL_CONFIG.items()
        if cfg.get("filter_group") == "qq88"
    )
if not os.getenv("HI88_CHAT_IDS", "").strip():
    Config.HI88_CHAT_IDS = tuple(
        int(cid) for cid, cfg in Config.CHANNEL_CONFIG.items()
        if cfg.get("filter_group") == "hi88"
    )

Config.DOMAIN_TO_CHANNEL_URL: dict[str, str] = {}
for _cfg in Config.CHANNEL_CONFIG.values():
    if _cfg.get("enabled", True) is False:
        continue
    _raw_url = str(_cfg.get("url", ""))
    _domain = _raw_url.split("//", 1)[-1].split("/", 1)[0].lower()
    _domain = _domain.removeprefix("www.")
    if _domain:
        Config.DOMAIN_TO_CHANNEL_URL.setdefault(_domain, _raw_url)

# Chuẩn hóa account ở cấp channel theo hàm canonical của domain.
# Như vậy mọi đường xử lý (ingress, queue, browser worker) đều dùng cùng
# một danh sách, không còn tình trạng channel giữ account cũ khác domain map.
_config_logger = logging.getLogger(__name__)
for _chat_id, _site in Config.CHANNEL_CONFIG.items():
    _domain = _normalize_config_domain(_site.get("url", ""))
    _canonical = get_effective_domain_accounts(_domain)
    if _canonical:
        _old_accounts = _site.get("accounts", [])
        _new_accounts = [dict(_account) for _account in _canonical]
        if _old_accounts != _new_accounts:
            _config_logger.debug(
                "Domain account override applied: chat=%s domain=%s old=%s new=%s",
                _chat_id,
                _domain,
                [a.get("username") for a in _old_accounts],
                [a.get("username") for a in _new_accounts],
            )
        _site["accounts"] = _new_accounts

# Single source of truth: exact per-channel flags, after active-domain filtering.
Config.OCR_ALLOWED_CHANNEL_IDS = {
    cid for cid, cfg in Config.CHANNEL_CONFIG.items()
    if cfg.get("enabled", True) and cfg.get("ocr_enabled", False)
}
Config.OCR_MEDIA_ONLY_CHANNEL_IDS = ()
Config.OCR_MEDIA_FALLBACK_CHANNEL_IDS = tuple(sorted(Config.OCR_ALLOWED_CHANNEL_IDS))

# Chốt chặn kiểm tra lỗi cấu hình lúc khởi động
for chat_id, site in Config.CHANNEL_CONFIG.items():
    group = site.get("filter_group")
    if group and group not in Config.CODE_FILTER_GROUPS:
        raise ValueError(
            f"LỖI CẤU HÌNH: filter_group '{group}' (site '{site.get('name', 'Unknown')}') "
            f"chưa được định nghĩa trong CODE_FILTER_GROUPS!"
        )
