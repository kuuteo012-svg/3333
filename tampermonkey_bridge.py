"""Local HTTP bridge connecting AutoBot with Tampermonkey userscripts (QQ88).

Endpoints (matching QQ88 Auto Code & Xac Thuc v3.2):
  - GET  /next?domain=...&account=...&client=...&wait=8000
  - POST /report        (events: clicked | result | not_sent | uncertain)
  - POST /focus         (bring Edge/Chrome window containing title tag to front)
  - POST /ocr-captcha   (solve image CAPTCHA via local RapidOCR)

Runs natively on the bot's asyncio event loop using stdlib ``asyncio.start_server``
(no extra third-party HTTP server dependency required).
"""
from __future__ import annotations

import asyncio
import base64
import ctypes
import ctypes.wintypes
import io
import json
import os
import re
import secrets
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from config import Config, _normalize_config_domain, get_effective_domain_accounts
from dashboard import update_latency
from logger_setup import logger
from submission_outcomes import classify_result, record_outcome

_KEY_FILE = Path("data/tampermonkey_bridge.key")
_CLIENT_TTL_SECONDS = 25.0
_MAX_BODY_BYTES = 4 * 1024 * 1024  # 4MB (enough for base64 captcha images)


def is_tampermonkey_bridge_enabled() -> bool:
    return bool(getattr(Config, "TAMPERMONKEY_BRIDGE_ENABLED", True))


def tampermonkey_bridge_domains() -> frozenset[str]:
    raw = getattr(Config, "TAMPERMONKEY_BRIDGE_DOMAINS", ())
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    else:
        items = [str(part).strip() for part in (raw or ()) if str(part).strip()]
    return frozenset(_normalize_config_domain(item) for item in items if _normalize_config_domain(item))


def is_tampermonkey_bridge_domain(domain_or_url: str) -> bool:
    if not is_tampermonkey_bridge_enabled():
        return False
    canonical = _normalize_config_domain(domain_or_url)
    return bool(canonical and canonical in tampermonkey_bridge_domains())


def resolve_bridge_key() -> tuple[str, str]:
    """Return (key, source) ensuring a persistent key of at least 32 chars."""
    env_key = str(getattr(Config, "TAMPERMONKEY_BRIDGE_KEY", "") or "").strip()
    if len(env_key) >= 32 and env_key != "PASTE_BRIDGE_KEY_VAO_DAY":
        return env_key, "env"
    try:
        if _KEY_FILE.exists():
            saved = _KEY_FILE.read_text(encoding="utf-8").strip()
            if len(saved) >= 32:
                return saved, str(_KEY_FILE)
    except Exception:
        pass
    generated = secrets.token_hex(24)  # 48 hex chars (>= 32)
    try:
        _KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _KEY_FILE.with_suffix(".tmp")
        tmp.write_text(generated + "\n", encoding="utf-8")
        os.replace(tmp, _KEY_FILE)
        return generated, str(_KEY_FILE)
    except Exception:
        return generated, "memory"


def _extract_result_text(http_status: int, raw_text: str) -> str:
    if int(http_status or 0) == 429:
        return "HTTP 429"
    stripped = str(raw_text or "").strip()
    if not stripped:
        return ""
    try:
        payload = json.loads(stripped)
    except Exception:
        return stripped[:4000]

    preferred_keys = (
        "message", "msg", "error", "detail", "result", "status", "content", "description",
    )
    parts: list[str] = []

    def _collect(value: Any, depth: int = 0) -> None:
        if value is None or depth > 3:
            return
        if isinstance(value, dict):
            for k in preferred_keys:
                if k in value:
                    _collect(value[k], depth + 1)
            for k, v in value.items():
                if k not in preferred_keys:
                    _collect(v, depth + 1)
        elif isinstance(value, (list, tuple)):
            for item in value[:20]:
                _collect(item, depth + 1)
        elif isinstance(value, (str, int, float, bool)):
            txt = str(value).strip()
            if txt and txt not in parts:
                parts.append(txt)

    _collect(payload)
    return " ".join(parts)[:4000]


def _append_code_history_safe(**kwargs) -> None:
    try:
        import sys
        ms = sys.modules.get("__main__")
        if ms is None or not hasattr(ms, "append_code_history"):
            import main_script as ms
        ms.append_code_history(**kwargs)
    except Exception as exc:
        logger.debug("⚠️ [TM-Bridge] append_code_history lỗi: %s", exc)



_CHROME_BRIDGE_SITE_TAGS: dict[str, str] = {
    "code78k.online": "78WIN",
    "f168km.info": "F168",
    "fly88code.com": "FLY88",
    "f8bet9.co": "F8BET",
}

_CHROME_BRIDGE_PROFILE_ENV_KEYS: dict[str, str] = {
    "code78k.online": "SEVEN8WIN_ACCOUNT_PROFILES",
    "f168km.info": "F168_ACCOUNT_PROFILES",
    "fly88code.com": "FLY88_ACCOUNT_PROFILES",
    "f8bet9.co": "F8BET_ACCOUNT_PROFILES",
}


def chrome_bridge_domains() -> frozenset[str]:
    raw = getattr(Config, "CHROME_BRIDGE_DOMAINS", ("code78k.online", "f168km.info", "fly88code.com", "f8bet9.co"))
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    else:
        items = [str(part).strip() for part in (raw or ()) if str(part).strip()]
    return frozenset(_normalize_config_domain(item) for item in items if _normalize_config_domain(item))


def is_chrome_bridge_domain(domain_or_url: str) -> bool:
    canonical = _normalize_config_domain(domain_or_url)
    return bool(canonical and canonical in chrome_bridge_domains())


def _chrome_site_tag(domain: str) -> str:
    dom = _normalize_config_domain(domain)
    return _CHROME_BRIDGE_SITE_TAGS.get(dom, dom.split(".", 1)[0].upper() or "SITE")


def _parse_window_wh(spec: str, default: tuple[int, int] = (520, 620)) -> tuple[int, int]:
    raw = str(spec or "").strip().lower()
    for sep in ("x", "×", "*", ","):
        if sep in raw:
            parts = [p.strip() for p in raw.split(sep, 1)]
            if len(parts) == 2:
                try:
                    w, h = int(parts[0]), int(parts[1])
                    if w >= 320 and h >= 320:
                        return w, h
                except ValueError:
                    pass
    return default


def _get_primary_work_area_sync() -> tuple[int, int, int, int]:
    """Đọc vùng làm việc màn hình chính (trừ Taskbar) trên Windows."""
    if os.name != "nt":
        return 0, 0, 1920, 1040
    try:
        rect = ctypes.wintypes.RECT()
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
            w = max(800, rect.right - rect.left)
            h = max(500, rect.bottom - rect.top)
            return int(rect.left), int(rect.top), int(w), int(h)
    except Exception:
        pass
    return 0, 0, 1920, 1040


def _compute_side_by_side_rects(count: int, geom_spec: str = "520x620") -> list[tuple[int, int, int, int]]:
    """Tính tọa độ 2 cửa sổ đặt sát nhau (gap=4px) cân giữa màn hình chính."""
    sx, sy, sw, sh = _get_primary_work_area_sync()
    w, h = _parse_window_wh(geom_spec, (520, 620))
    n = max(1, int(count))
    gap = 4
    max_w = max(360, (sw - gap * max(0, n - 1) - 16) // n)
    w = min(w, max_w)
    h = min(h, max(420, sh - 24))
    total_w = w * n + gap * max(0, n - 1)
    start_x = sx + max(0, (sw - total_w) // 2)
    start_y = sy + max(0, (sh - h) // 2)
    return [(start_x + i * (w + gap), start_y, w, h) for i in range(n)]


def _chrome_profiles_for_domain(domain: str, preferred_account: str = "") -> list[tuple[str, str]]:
    """Ánh xạ 2 tài khoản đang dùng của site với 2 profile Chrome riêng biệt sát nhau.

    - Nếu site có cấu hình gán cứng (vd SEVEN8WIN_ACCOUNT_PROFILES=okletgo12:Profile 3,dad123:Profile 4) thì ưu tiên dùng.
    - Mặc định lấy danh sách tài khoản cấu hình của site và ghép lần lượt với CHROME_BRIDGE_PROFILES (Profile 3, Profile 4).
      Nếu tài khoản thứ 3 (vd ola12 của F168) được xoay vào chạy, nó tự thế chỗ slot 0 (Profile 3) cùng với tài khoản còn lại.
    """
    dom = _normalize_config_domain(domain)
    default_profiles = list(getattr(Config, "CHROME_BRIDGE_PROFILES", ("Profile 3", "Profile 4")) or ("Profile 3", "Profile 4"))
    if not default_profiles:
        default_profiles = ["Profile 3", "Profile 4"]

    env_key = _CHROME_BRIDGE_PROFILE_ENV_KEYS.get(dom, "")
    raw_override = str(getattr(Config, env_key, "") or "").strip() if env_key else ""
    explicit_map: dict[str, str] = {}
    explicit_order: list[tuple[str, str]] = []
    if raw_override:
        seen_ex: set[str] = set()
        for part in raw_override.split(","):
            item = part.strip()
            if not item or ":" not in item:
                continue
            acc, prof = item.split(":", 1)
            acc, prof = acc.strip(), prof.strip()
            if acc and prof and acc.casefold() not in seen_ex:
                seen_ex.add(acc.casefold())
                explicit_map[acc.casefold()] = prof
                explicit_order.append((acc, prof))

    configured_rows = get_effective_domain_accounts(dom) or []
    configured_names = [
        str(r.get("username") or "").strip()
        for r in configured_rows
        if isinstance(r, dict) and str(r.get("username") or "").strip()
    ]

    if explicit_order and not configured_names:
        return explicit_order[:2]

    all_pairs: list[tuple[str, str]] = []
    for idx, acc in enumerate(configured_names):
        prof = explicit_map.get(acc.casefold()) or default_profiles[idx % len(default_profiles)]
        all_pairs.append((acc, prof))

    if not all_pairs and preferred_account:
        all_pairs = [(preferred_account.strip(), default_profiles[0])]

    if len(all_pairs) <= 2:
        return all_pairs

    # Nếu site có >=3 tài khoản (vd F168: hugolan0123, kuuteo0123, ola12), đảm bảo preferred_account luôn nằm trong cặp 2 cửa sổ
    pref_cf = str(preferred_account or "").strip().casefold()
    if pref_cf:
        match_idx = next((i for i, (a, _) in enumerate(all_pairs) if a.casefold() == pref_cf), -1)
        if match_idx >= 2:
            # Đưa tài khoản đang chạy vào đúng slot chẵn/lẻ tương ứng profile của nó
            slot = match_idx % 2
            pair = [all_pairs[0], all_pairs[1]]
            pair[slot] = all_pairs[match_idx]
            return pair
    return all_pairs[:2]


def _resolve_chrome_exe_sync() -> str:
    configured = str(getattr(Config, "CHROME_BRIDGE_EXE", "") or "").strip().strip('"')
    if configured and Path(configured).is_file():
        return configured
    candidates = [
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    for path in candidates:
        if path.is_file():
            return str(path)
    return ""


def _build_chrome_profile_command(
    chrome_exe: str,
    user_data_dir: str,
    profile_spec: str,
    url: str,
    rect: tuple[int, int, int, int],
) -> list[str]:
    """Tạo lệnh mở 1 cửa sổ Chrome với profile riêng biệt (hỗ trợ cả --profile-directory lẫn --user-data-dir độc lập)."""
    x, y, w, h = rect
    cmd = [chrome_exe]
    prof = str(profile_spec or "").strip().strip('"')
    if "\\" in prof or "/" in prof or (len(prof) >= 2 and prof[1] == ":"):
        cmd.append(f"--user-data-dir={prof}")
    else:
        if user_data_dir:
            cmd.append(f"--user-data-dir={user_data_dir}")
        if prof:
            cmd.append(f"--profile-directory={prof}")
    cmd.extend([
        "--new-window",
        f"--window-position={x},{y}",
        f"--window-size={w},{h}",
        "--no-first-run",
        "--no-default-browser-check",
        url,
    ])
    return cmd


def _arrange_and_raise_windows_by_tags_sync(
    ordered_tags: list[str],
    geom_spec: str = "520x620",
    *,
    raise_foreground: bool = True,
) -> int:
    """Tìm các cửa sổ Chrome theo thẻ tiêu đề [<SITE>:<account>], đặt sát nhau và đưa lên trên cùng."""
    if os.name != "nt" or not ordered_tags:
        return 0
    try:
        user32 = ctypes.windll.user32
        targets = [t.lower() for t in ordered_tags if t]
        matched_hwnds: dict[int, int] = {}

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)

        def _cb(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title_low = buf.value.lower()
            for idx, tag_low in enumerate(targets):
                if idx not in matched_hwnds and tag_low in title_low:
                    matched_hwnds[idx] = int(hwnd)
                    break
            return len(matched_hwnds) < len(targets)

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        if not matched_hwnds:
            return 0

        rects = _compute_side_by_side_rects(len(targets), geom_spec)
        HWND_TOPMOST = ctypes.wintypes.HWND(-1)
        HWND_NOTOPMOST = ctypes.wintypes.HWND(-2)
        SWP_SHOWWINDOW = 0x0040
        SWP_NOACTIVATE = 0x0010
        arranged = 0
        for idx, hwnd in sorted(matched_hwnds.items()):
            x, y, w, h = rects[idx]
            try:
                if user32.IsIconic(hwnd):
                    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                else:
                    user32.ShowWindow(hwnd, 5)  # SW_SHOW
                flags = SWP_SHOWWINDOW | (0 if raise_foreground else SWP_NOACTIVATE)
                user32.SetWindowPos(hwnd, HWND_TOPMOST, x, y, w, h, flags)
                user32.SetWindowPos(hwnd, HWND_NOTOPMOST, x, y, w, h, flags)
                arranged += 1
            except Exception:
                continue
        return arranged
    except Exception as exc:
        logger.debug("⚠️ [TM-Bridge] arrange side-by-side lỗi: %s", exc)
        return 0


def _focus_window_by_tag_sync(tag: str) -> bool:
    """Bring the browser window whose title contains ``tag`` to the foreground on Windows."""
    if os.name != "nt" or not tag:
        return False
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        target_low = str(tag).lower()
        found_hwnd = 0

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)

        def _cb(hwnd, _lparam):
            nonlocal found_hwnd
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            if target_low in buf.value.lower():
                found_hwnd = hwnd
                return False
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        if not found_hwnd:
            return False

        if user32.IsIconic(found_hwnd):
            user32.ShowWindow(found_hwnd, 9)  # SW_RESTORE
        else:
            user32.ShowWindow(found_hwnd, 5)  # SW_SHOW

        fg_hwnd = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        attached = False
        if fg_tid and fg_tid != cur_tid:
            try:
                attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            except Exception:
                attached = False
        try:
            user32.BringWindowToTop(found_hwnd)
            user32.SetForegroundWindow(found_hwnd)
        finally:
            if attached:
                try:
                    user32.AttachThreadInput(cur_tid, fg_tid, False)
                except Exception:
                    pass
        return True
    except Exception as exc:
        logger.debug("⚠️ [TM-Bridge] focus window lỗi: %s", exc)
        return False


def _ocr_captcha_data_url_sync(data_url: str) -> str:
    """Decode base64 data URL and recognize CAPTCHA text with local RapidOCR."""
    raw = str(data_url or "").strip()
    if not raw:
        return ""
    if "," in raw and raw.lower().startswith("data:"):
        raw = raw.split(",", 1)[1]
    try:
        img_bytes = base64.b64decode(raw, validate=False)
    except Exception:
        return ""
    if not img_bytes or len(img_bytes) > _MAX_BODY_BYTES:
        return ""

    try:
        from PIL import Image, ImageOps
        from image_code_extractor import get_image_extractor

        ext = get_image_extractor()
        if ext is None:
            return ""
        with Image.open(io.BytesIO(img_bytes)) as src:
            rgb = src.convert("RGB")
            w, h = rgb.size
            # Upscale small CAPTCHA images so RapidOCR detects thin glyphs reliably
            if h > 0 and h < 96:
                scale = min(3.5, 96.0 / float(h))
                rgb = rgb.resize(
                    (max(1, int(w * scale)), max(1, int(h * scale))),
                    Image.Resampling.BICUBIC,
                )
            text1 = re.sub(r"[^A-Za-z0-9]", "", ext._run_rapid_ocr(rgb) or "")
            if len(text1) >= 3:
                return text1
            gray = ImageOps.autocontrast(rgb.convert("L")).convert("RGB")
            text2 = re.sub(r"[^A-Za-z0-9]", "", ext._run_rapid_ocr(gray) or "")
            return text2 if len(text2) >= len(text1) else text1
    except Exception as exc:
        logger.debug("⚠️ [TM-Bridge] OCR captcha lỗi: %s", exc)
        return ""


@dataclass
class _ClientInfo:
    client_id: str
    domain: str
    account: str
    last_seen: float = field(default_factory=time.monotonic)


@dataclass
class _BridgeJob:
    id: str
    domain: str
    account: str
    code: str
    target_url: str
    systems: dict
    created_perf: float
    created_wall: float
    future: asyncio.Future
    assigned_client: str = ""
    assigned_account: str = ""
    assigned_perf: float = 0.0
    clicked: bool = False
    dispatched: bool = False


class TampermonkeyBridge:
    """Async HTTP/1.1 bridge server for Tampermonkey userscripts."""

    def __init__(self, host: str = "127.0.0.1", port: int = 1942, key: str = ""):
        self.host = host or "127.0.0.1"
        self.port = int(port or 1942)
        if key and len(key.strip()) >= 32:
            self.key = key.strip()
            self.key_source = "config"
        else:
            self.key, self.key_source = resolve_bridge_key()
        self._server: asyncio.AbstractServer | None = None
        self._running = False
        self._clients: dict[str, _ClientInfo] = {}
        self._jobs: dict[str, _BridgeJob] = {}
        self._pending_order: list[str] = []
        self._waiters: list[asyncio.Event] = []
        self._active_writers: set[asyncio.StreamWriter] = set()
        self._logged_clients: set[tuple[str, str, str]] = set()
        self._launch_lock = asyncio.Lock()
        self._last_launch_at: dict[tuple[str, str], float] = {}
        self._recent_dispatched_codes: dict[tuple[str, str], float] = {}

    @property
    def is_running(self) -> bool:
        return self._running and self._server is not None

    def _prune_clients(self) -> None:
        now = time.monotonic()
        stale = [
            cid for cid, info in self._clients.items()
            if (now - info.last_seen) > _CLIENT_TTL_SECONDS
        ]
        for cid in stale:
            self._clients.pop(cid, None)

    def connected_accounts(self, domain: str) -> list[str]:
        self._prune_clients()
        dom = _normalize_config_domain(domain)
        seen: dict[str, str] = {}
        for info in sorted(self._clients.values(), key=lambda c: c.last_seen, reverse=True):
            if info.domain == dom and info.account:
                seen.setdefault(info.account.casefold(), info.account)
        return list(seen.values())

    def has_connected_client(self, domain: str, account: str | None = None) -> bool:
        self._prune_clients()
        dom = _normalize_config_domain(domain)
        want = str(account or "").strip().casefold()
        for info in self._clients.values():
            if info.domain != dom:
                continue
            if not want or info.account.casefold() == want:
                return True
        return False

    def snapshot(self) -> dict[str, Any]:
        self._prune_clients()
        return {
            "running": self.is_running,
            "host": self.host,
            "port": self.port,
            "clients": [
                {"client": c.client_id, "domain": c.domain, "account": c.account}
                for c in self._clients.values()
            ],
            "pending_jobs": len(self._pending_order),
            "active_jobs": len(self._jobs),
        }

    def _wake_all_waiters(self) -> None:
        for ev in list(self._waiters):
            ev.set()

    def _is_bridge_code_duplicate(self, domain: str, code: str) -> bool:
        now = time.monotonic()
        ttl = max(30.0, float(getattr(Config, "SITE_CODE_DEDUP_TTL", 300.0)))
        for k in [k for k, ts in self._recent_dispatched_codes.items() if (now - ts) > ttl]:
            self._recent_dispatched_codes.pop(k, None)
        key = (_normalize_config_domain(domain), str(code or "").strip().upper())
        prev = self._recent_dispatched_codes.get(key)
        if prev is not None and (now - prev) <= ttl:
            return True
        self._recent_dispatched_codes[key] = now
        return False

    def _clear_bridge_code_duplicate(self, domain: str, code: str) -> None:
        key = (_normalize_config_domain(domain), str(code or "").strip().upper())
        self._recent_dispatched_codes.pop(key, None)

    async def ensure_chrome_bridge_windows(
        self, domain: str, target_url: str, preferred_account: str = ""
    ) -> bool:
        """Khi có mã cho 78WIN/F168/FLY88/F8BET: tự mở 2 cửa sổ Chrome profile riêng sát nhau."""
        if not bool(getattr(Config, "CHROME_BRIDGE_AUTO_OPEN_ON_CODE", True)):
            return False
        dom = _normalize_config_domain(domain or target_url)
        if not is_chrome_bridge_domain(dom):
            return False
        pairs = _chrome_profiles_for_domain(dom, preferred_account=preferred_account)
        if not pairs:
            return False
        site_tag = _chrome_site_tag(dom)
        geom = str(getattr(Config, "CHROME_BRIDGE_WINDOW_GEOMETRY", "520x620") or "520x620")
        tags = [f"[{site_tag}:{acc}]" for acc, _ in pairs]
        base_url = str(target_url or f"https://{dom}/").split("#", 1)[0]

        launched_any = False
        async with self._launch_lock:
            missing: list[tuple[int, str, str]] = []
            now = time.monotonic()
            for idx, (acc, prof) in enumerate(pairs):
                if self.has_connected_client(dom, acc):
                    continue
                last_at = self._last_launch_at.get((dom, acc.casefold()), 0.0)
                if (now - last_at) < 20.0:
                    continue
                missing.append((idx, acc, prof))

            if missing:
                chrome_exe = await asyncio.to_thread(_resolve_chrome_exe_sync)
                if not chrome_exe:
                    logger.warning(
                        "⚠️ [TM-Bridge|%s] Không tìm thấy chrome.exe — kiểm tra CHROME_BRIDGE_EXE trong .env",
                        site_tag,
                    )
                else:
                    user_data_dir = str(getattr(Config, "CHROME_BRIDGE_USER_DATA_DIR", "") or "").strip().strip('"')
                    rects = _compute_side_by_side_rects(len(pairs), geom)
                    for idx, acc, prof in missing:
                        launch_url = f"{base_url}#tm_acc={acc}"
                        cmd = _build_chrome_profile_command(chrome_exe, user_data_dir, prof, launch_url, rects[idx])
                        try:
                            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                            self._last_launch_at[(dom, acc.casefold())] = time.monotonic()
                            launched_any = True
                            logger.info(
                                "🌐 [TM-Bridge|%s] Đã mở Chrome profile riêng '%s' cho %s tại %s",
                                site_tag, prof, acc, rects[idx],
                            )
                        except Exception as exc:
                            logger.warning("⚠️ [TM-Bridge|%s] Mở Chrome profile '%s' lỗi: %s", site_tag, prof, exc)

        if not launched_any and os.name == "nt":
            try:
                await asyncio.to_thread(_arrange_and_raise_windows_by_tags_sync, tags, geom, raise_foreground=True)
            except Exception:
                pass
        return launched_any

    async def start(self) -> None:
        if self._server is not None:
            return
        self._server = await asyncio.start_server(
            self._handle_connection, self.host, self.port
        )
        self._running = True
        logger.info(
            "🌉 [TM-Bridge] Đang lắng nghe http://%s:%s | domains=%s | key_source=%s",
            self.host,
            self.port,
            ",".join(sorted(tampermonkey_bridge_domains())) or "-",
            self.key_source,
        )
        logger.info("[TM-Bridge] Key đã được cấu hình; không ghi khóa bí mật ra log. Kiểm tra .env hoặc data/tampermonkey_bridge.key tại máy cục bộ.")

    async def stop(self) -> None:
        self._running = False
        self._wake_all_waiters()
        for job in list(self._jobs.values()):
            if not job.future.done():
                job.future.set_result({
                    "success": False,
                    "message": "Tampermonkey bridge stopped",
                    "_infra_failure": True,
                    "dispatched": bool(job.dispatched),
                })
        self._jobs.clear()
        self._pending_order.clear()
        for w in list(self._active_writers):
            try:
                w.close()
            except Exception:
                pass
        self._active_writers.clear()
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            try:
                await asyncio.wait_for(server.wait_closed(), timeout=1.5)
            except Exception:
                pass
        logger.info("🛑 [TM-Bridge] Đã dừng")

    async def submit_code(
        self,
        *,
        user: str,
        code: str,
        target_url: str,
        systems: dict,
    ) -> dict[str, Any]:
        domain = _normalize_config_domain(target_url)
        if not self.is_running:
            return {
                "success": False,
                "message": "Tampermonkey bridge chưa khởi động",
                "_infra_failure": True,
                "dispatched": False,
            }

        account = str(user or "").strip()
        clean_code = str(code or "").strip()

        if self._is_bridge_code_duplicate(domain, clean_code):
            logger.info("⏭️ [TM-Bridge|%s|%s] Chặn trùng mã tại bridge: %s", domain, account, clean_code)
            return {
                "success": False,
                "is_wrong_code": True,
                "message": "Tampermonkey bridge duplicate_skip",
                "route": "tampermonkey_bridge",
            }

        launched_chrome = False
        if is_chrome_bridge_domain(domain):
            try:
                launched_chrome = await self.ensure_chrome_bridge_windows(
                    domain, target_url, preferred_account=account
                )
            except Exception as exc:
                logger.debug("⚠️ [TM-Bridge|%s] ensure_chrome_bridge_windows lỗi: %s", domain, exc)

        loop = asyncio.get_running_loop()
        job_id = f"tm_{uuid4().hex[:12]}"
        job = _BridgeJob(
            id=job_id,
            domain=domain,
            account=account,
            code=clean_code,
            target_url=target_url,
            systems=systems,
            created_perf=time.perf_counter(),
            created_wall=time.time(),
            future=loop.create_future(),
        )
        self._jobs[job_id] = job
        self._pending_order.append(job_id)
        self._wake_all_waiters()

        if is_chrome_bridge_domain(domain) and (
            launched_chrome
            or (time.monotonic() - self._last_launch_at.get((domain, account.casefold()), 0.0)) < 25.0
        ):
            pickup_timeout = max(12.0, float(getattr(Config, "CHROME_BRIDGE_CONNECT_WAIT_SECONDS", 18.0)))
        else:
            pickup_timeout = (
                15.0
                if self.has_connected_client(domain, account)
                else max(3.0, float(getattr(Config, "TAMPERMONKEY_BRIDGE_PICKUP_TIMEOUT_SECONDS", 5.0)))
            )
        total_timeout = max(
            20.0,
            float(getattr(Config, "TAMPERMONKEY_BRIDGE_JOB_TIMEOUT_SECONDS", 110.0)),
        )

        try:
            # Phase 1: wait for a matching Tampermonkey tab to pick up the job
            pickup_deadline = time.monotonic() + pickup_timeout
            while not job.assigned_client and not job.future.done():
                rem = pickup_deadline - time.monotonic()
                if rem <= 0:
                    break
                await asyncio.sleep(min(0.10, rem))

            if not job.assigned_client and not job.future.done():
                connected = self.connected_accounts(domain)
                hint = (
                    f"đang kết nối: {', '.join(connected)}"
                    if connected
                    else "chưa có tab Tampermonkey nào kết nối"
                )
                logger.warning(
                    "⏸️ [TM-Bridge|%s|%s] Không có tab Tampermonkey nhận mã %s sau %.1fs (%s)",
                    domain, account, clean_code, pickup_timeout, hint,
                )
                self._clear_bridge_code_duplicate(domain, clean_code)
                return {
                    "success": False,
                    "message": f"Tampermonkey chưa kết nối cho {account} ({hint})",
                    "_infra_failure": True,
                    "dispatched": False,
                }

            # Phase 2: wait for Tampermonkey to finish verification & report result
            remaining_total = max(5.0, total_timeout - (time.perf_counter() - job.created_perf))
            try:
                return await asyncio.wait_for(asyncio.shield(job.future), timeout=remaining_total)
            except asyncio.TimeoutError:
                logger.warning(
                    "⌛ [TM-Bridge|%s|%s] Hết thời gian chờ kết quả Tampermonkey (%.0fs) cho %s (dispatched=%s)",
                    domain, account, total_timeout, clean_code, job.dispatched,
                )
                return {
                    "success": False,
                    "message": f"Tampermonkey timeout {total_timeout:.0f}s",
                    "_infra_failure": True,
                    "dispatched": bool(job.dispatched),
                }
        finally:
            self._jobs.pop(job_id, None)
            if job_id in self._pending_order:
                try:
                    self._pending_order.remove(job_id)
                except ValueError:
                    pass

    def _lease_next_job(self, domain: str, account: str, client_id: str) -> _BridgeJob | None:
        dom = _normalize_config_domain(domain)
        acc_low = str(account or "").strip().casefold()
        for idx, job_id in enumerate(list(self._pending_order)):
            job = self._jobs.get(job_id)
            if job is None or job.future.done() or job.assigned_client:
                try:
                    self._pending_order.remove(job_id)
                except ValueError:
                    pass
                continue
            if job.domain != dom:
                continue
            if job.account and acc_low and job.account.casefold() != acc_low:
                continue
            try:
                self._pending_order.remove(job_id)
            except ValueError:
                pass
            job.assigned_client = client_id
            job.assigned_account = account or job.account
            job.assigned_perf = time.perf_counter()
            logger.info(
                "📤 [TM-Bridge|%s|%s] Giao mã %s → client=%s",
                dom, job.assigned_account, job.code, client_id,
            )
            return job
        return None

    # ── HTTP/1.1 protocol handling ────────────────────────────
    async def _send_response(
        self,
        writer: asyncio.StreamWriter,
        status: int,
        reason: str,
        body: bytes = b"",
        content_type: str = "application/json; charset=utf-8",
    ) -> None:
        headers = [
            f"HTTP/1.1 {status} {reason}",
            "Access-Control-Allow-Origin: *",
            "Access-Control-Allow-Methods: GET, POST, OPTIONS",
            "Access-Control-Allow-Headers: X-AutoBot-Key, Content-Type, Cache-Control",
            "Cache-Control: no-store",
            "Connection: close",
            f"Content-Length: {len(body)}",
        ]
        if body:
            headers.append(f"Content-Type: {content_type}")
        raw = ("\r\n".join(headers) + "\r\n\r\n").encode("ascii") + body
        writer.write(raw)
        await writer.drain()

    async def _send_json(
        self, writer: asyncio.StreamWriter, status: int, reason: str, payload: dict[str, Any]
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        await self._send_response(writer, status, reason, body)

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self._active_writers.add(writer)
        try:
            request_line_raw = await asyncio.wait_for(reader.readline(), timeout=10.0)
            if not request_line_raw:
                return
            request_line = request_line_raw.decode("iso-8859-1", errors="replace").strip()
            parts = request_line.split(" ")
            if len(parts) < 2:
                await self._send_json(writer, 400, "Bad Request", {"error": "bad_request"})
                return
            method = parts[0].upper()
            target = parts[1]

            headers: dict[str, str] = {}
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=10.0)
                if not line or line in (b"\r\n", b"\n"):
                    break
                decoded = line.decode("iso-8859-1", errors="replace").strip()
                if ":" in decoded:
                    k, v = decoded.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if method == "OPTIONS":
                await self._send_response(writer, 204, "No Content")
                return

            content_length = 0
            if "content-length" in headers:
                try:
                    content_length = max(0, int(headers["content-length"]))
                except ValueError:
                    await self._send_json(writer, 400, "Bad Request", {"error": "bad_length"})
                    return
            if content_length > _MAX_BODY_BYTES:
                await self._send_json(writer, 413, "Payload Too Large", {"error": "too_large"})
                return

            body_bytes = b""
            if content_length > 0:
                body_bytes = await asyncio.wait_for(reader.readexactly(content_length), timeout=10.0)

            # Health check without key (optional) vs authenticated endpoints
            parsed = urlsplit(target)
            path = parsed.path.rstrip("/") or "/"
            query = parse_qs(parsed.query)

            provided_key = headers.get("x-autobot-key", "").strip()
            if not provided_key or not secrets.compare_digest(provided_key, self.key):
                await self._send_json(writer, 403, "Forbidden", {"error": "invalid_key"})
                return

            if method == "GET" and path == "/next":
                await self._handle_next(writer, query)
            elif method == "POST" and path == "/report":
                await self._handle_report(writer, body_bytes)
            elif method == "POST" and path == "/focus":
                await self._handle_focus(writer, body_bytes)
            elif method == "POST" and path == "/ocr-captcha":
                await self._handle_ocr_captcha(writer, body_bytes)
            elif method == "GET" and path == "/status":
                await self._send_json(writer, 200, "OK", self.snapshot())
            else:
                await self._send_json(writer, 404, "Not Found", {"error": "not_found"})
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError, asyncio.TimeoutError):
            pass
        except Exception as exc:
            logger.debug("⚠️ [TM-Bridge] HTTP connection lỗi: %s", exc)
            try:
                await self._send_json(writer, 500, "Internal Server Error", {"error": "internal"})
            except Exception:
                pass
        finally:
            self._active_writers.discard(writer)
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
            except Exception:
                pass

    async def _handle_next(
        self, writer: asyncio.StreamWriter, query: dict[str, list[str]]
    ) -> None:
        domain = _normalize_config_domain((query.get("domain") or ["tangquaqq88.com"])[0])
        account = str((query.get("account") or [""])[0]).strip()
        client_id = str((query.get("client") or ["tm_unknown"])[0]).strip() or "tm_unknown"
        try:
            wait_ms = max(0, min(15000, int((query.get("wait") or ["8000"])[0])))
        except ValueError:
            wait_ms = 8000

        self._clients[client_id] = _ClientInfo(
            client_id=client_id,
            domain=domain,
            account=account,
            last_seen=time.monotonic(),
        )
        log_key = (client_id, domain, account.casefold())
        if log_key not in self._logged_clients:
            self._logged_clients.add(log_key)
            logger.info(
                "🟢 [TM-Bridge] Tab Tampermonkey đã kết nối | domain=%s account=%s client=%s",
                domain, account or "-", client_id,
            )
            if is_chrome_bridge_domain(domain) and os.name == "nt":
                pairs = _chrome_profiles_for_domain(domain, preferred_account=account)
                site_tag = _chrome_site_tag(domain)
                tags = [f"[{site_tag}:{acc}]" for acc, _ in pairs]
                geom = str(getattr(Config, "CHROME_BRIDGE_WINDOW_GEOMETRY", "520x620") or "520x620")
                asyncio.create_task(
                    asyncio.to_thread(_arrange_and_raise_windows_by_tags_sync, tags, geom, raise_foreground=False),
                    name=f"tm-arrange-{site_tag}",
                )

        deadline = time.monotonic() + (wait_ms / 1000.0)
        ev = asyncio.Event()
        self._waiters.append(ev)
        try:
            while self._running:
                job = self._lease_next_job(domain, account, client_id)
                if job is not None:
                    await self._send_json(writer, 200, "OK", {
                        "id": job.id,
                        "code": job.code,
                        "domain": job.domain,
                        "account": job.assigned_account,
                    })
                    return
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                ev.clear()
                try:
                    await asyncio.wait_for(ev.wait(), timeout=rem)
                except asyncio.TimeoutError:
                    break
                self._clients[client_id] = _ClientInfo(
                    client_id=client_id,
                    domain=domain,
                    account=account,
                    last_seen=time.monotonic(),
                )
        finally:
            try:
                self._waiters.remove(ev)
            except ValueError:
                pass
            if client_id in self._clients:
                self._clients[client_id].last_seen = time.monotonic()

        await self._send_response(writer, 204, "No Content")

    async def _handle_report(self, writer: asyncio.StreamWriter, body_bytes: bytes) -> None:
        try:
            data = json.loads(body_bytes.decode("utf-8", errors="replace") or "{}")
            if not isinstance(data, dict):
                data = {}
        except Exception:
            await self._send_json(writer, 400, "Bad Request", {"error": "bad_json"})
            return

        job_id = str(data.get("id") or "").strip()
        event_name = str(data.get("event") or "").strip().lower()
        client_id = str(data.get("client") or "").strip()
        domain = _normalize_config_domain(str(data.get("domain") or "tangquaqq88.com"))
        account = str(data.get("account") or "").strip()

        if client_id:
            self._clients[client_id] = _ClientInfo(
                client_id=client_id,
                domain=domain,
                account=account,
                last_seen=time.monotonic(),
            )

        job = self._jobs.get(job_id)
        if job is None:
            await self._send_json(writer, 200, "OK", {"ok": True, "ignored": "unknown_job"})
            return

        effective_user = account or job.assigned_account or job.account
        elapsed = max(0.0, time.time() - job.created_wall)
        total_ms = round((time.perf_counter() - job.created_perf) * 1000.0, 2)
        pickup_ms = round(
            ((job.assigned_perf - job.created_perf) * 1000.0) if job.assigned_perf else 0.0,
            2,
        )
        timings: dict[str, Any] = {
            "tab_wait_ms": pickup_ms,
            "total_submit_ms": total_ms,
        }

        if event_name == "clicked":
            job.clicked = True
            job.dispatched = True
            logger.info(
                "🚀 [TM-Bridge|%s|%s] Đã bấm Xác thực cho %s (%.2fs)",
                job.domain, effective_user, job.code, elapsed,
            )
            await self._send_json(writer, 200, "OK", {"ok": True})
            return

        if job.future.done():
            await self._send_json(writer, 200, "OK", {"ok": True, "ignored": "already_done"})
            return

        if event_name == "not_sent":
            reason = str(data.get("reason") or "not_sent").strip()
            logger.warning(
                "↩️ [TM-Bridge|%s|%s] %s chưa gửi (%s)",
                job.domain, effective_user, job.code, reason,
            )
            self._clear_bridge_code_duplicate(job.domain, job.code)
            job.future.set_result({
                "success": False,
                "message": f"Tampermonkey not_sent ({reason})",
                "_infra_failure": True,
                "dispatched": False,
                "route": "tampermonkey_bridge",
                "latency_ms": timings,
            })
            await self._send_json(writer, 200, "OK", {"ok": True})
            return

        if event_name == "uncertain":
            job.dispatched = True
            logger.warning(
                "⚠️ [TM-Bridge|%s|%s] %s không xác định kết quả (uncertain)",
                job.domain, effective_user, job.code,
            )
            job.future.set_result({
                "success": False,
                "message": "Tampermonkey uncertain (không bắt được phản hồi API)",
                "_infra_failure": True,
                "dispatched": True,
                "route": "tampermonkey_bridge",
                "latency_ms": timings,
            })
            await self._send_json(writer, 200, "OK", {"ok": True})
            return

        if event_name == "result":
            evidence = str(data.get("evidence") or "").strip().lower()
            if evidence == "duplicate_skip":
                logger.info(
                    "⏭️ [TM-Bridge|%s|%s] Bỏ qua mã trùng trên tab: %s",
                    job.domain, effective_user, job.code,
                )
                job.future.set_result({
                    "success": False,
                    "is_wrong_code": True,
                    "message": "Tampermonkey duplicate_skip",
                    "route": "tampermonkey_bridge",
                    "latency_ms": timings,
                })
                await self._send_json(writer, 200, "OK", {"ok": True})
                return

            http_status = int(data.get("http_status") or 0)
            raw_text = str(data.get("text") or "")
            result_text = _extract_result_text(http_status, raw_text)
            status = classify_result(result_text)
            timings["api_status"] = http_status
            logger.info(
                "⚡ [TM-Bridge|%s|%s] %s → HTTP %s (%.2fs) | %s → %s",
                job.domain, effective_user, job.code, http_status, elapsed,
                result_text[:120], status.value,
            )

            outcome = await record_outcome(
                status=status,
                page=None,
                user=effective_user,
                code=job.code,
                target_url=job.target_url,
                domain=job.domain,
                key=f"{job.domain}|{effective_user}",
                elapsed=elapsed,
                result_text=result_text,
                systems=job.systems,
                callbacks={"append_history": _append_code_history_safe, "clean_page": None},
                debug_info={
                    "route": "tampermonkey_bridge",
                    "http_status": http_status,
                    "client": client_id,
                    "raw_text": raw_text[:500],
                },
            )
            result = dict(outcome.result)
            result["route"] = "tampermonkey_bridge"
            result["latency_ms"] = timings
            update_latency(job.domain, effective_user, job.code, timings)
            job.future.set_result(result)
            await self._send_json(writer, 200, "OK", {"ok": True, "status": status.value})
            return

        await self._send_json(writer, 400, "Bad Request", {"error": f"unknown_event:{event_name}"})

    async def _handle_focus(self, writer: asyncio.StreamWriter, body_bytes: bytes) -> None:
        try:
            data = json.loads(body_bytes.decode("utf-8", errors="replace") or "{}")
            tag = str(data.get("tag") or "").strip() if isinstance(data, dict) else ""
            domain = _normalize_config_domain(str(data.get("domain") or "")) if isinstance(data, dict) else ""
            account = str(data.get("account") or "").strip() if isinstance(data, dict) else ""
        except Exception:
            tag = ""
            domain = ""
            account = ""
        if is_chrome_bridge_domain(domain):
            pairs = _chrome_profiles_for_domain(domain, preferred_account=account)
            site_tag = _chrome_site_tag(domain)
            tags = [f"[{site_tag}:{acc}]" for acc, _ in pairs]
            geom = str(getattr(Config, "CHROME_BRIDGE_WINDOW_GEOMETRY", "520x620") or "520x620")
            arranged = await asyncio.to_thread(
                _arrange_and_raise_windows_by_tags_sync, tags, geom, raise_foreground=True
            )
            focused = bool(arranged) or (await asyncio.to_thread(_focus_window_by_tag_sync, tag) if tag else False)
        else:
            focused = await asyncio.to_thread(_focus_window_by_tag_sync, tag) if tag else False
        await self._send_json(writer, 200, "OK", {"ok": True, "focused": focused})

    async def _handle_ocr_captcha(self, writer: asyncio.StreamWriter, body_bytes: bytes) -> None:
        try:
            data = json.loads(body_bytes.decode("utf-8", errors="replace") or "{}")
            image_data = str(data.get("image") or "") if isinstance(data, dict) else ""
        except Exception:
            image_data = ""
        text = ""
        if image_data:
            try:
                from image_code_extractor import _OCR_EXECUTOR
                loop = asyncio.get_running_loop()
                text = await loop.run_in_executor(_OCR_EXECUTOR, _ocr_captcha_data_url_sync, image_data)
            except Exception:
                text = await asyncio.to_thread(_ocr_captcha_data_url_sync, image_data)
        await self._send_json(writer, 200, "OK", {"ok": bool(text), "text": text})


_bridge_instance: TampermonkeyBridge | None = None


def get_tampermonkey_bridge() -> TampermonkeyBridge | None:
    return _bridge_instance


async def start_tampermonkey_bridge() -> TampermonkeyBridge | None:
    global _bridge_instance
    if not is_tampermonkey_bridge_enabled():
        return None
    if _bridge_instance is not None and _bridge_instance.is_running:
        return _bridge_instance
    host = str(getattr(Config, "TAMPERMONKEY_BRIDGE_HOST", "127.0.0.1") or "127.0.0.1").strip()
    port = int(getattr(Config, "TAMPERMONKEY_BRIDGE_PORT", 1942) or 1942)
    key = str(getattr(Config, "TAMPERMONKEY_BRIDGE_KEY", "") or "").strip()
    bridge = TampermonkeyBridge(host=host, port=port, key=key)
    await bridge.start()
    _bridge_instance = bridge
    return bridge


async def stop_tampermonkey_bridge() -> None:
    global _bridge_instance
    bridge = _bridge_instance
    _bridge_instance = None
    if bridge is not None:
        await bridge.stop()


async def submit_via_tampermonkey_bridge(
    *, user: str, code: str, target_url: str, systems: dict
) -> dict[str, Any]:
    bridge = _bridge_instance
    if bridge is None or not bridge.is_running:
        return {
            "success": False,
            "message": "Tampermonkey bridge chưa chạy",
            "_infra_failure": True,
            "dispatched": False,
        }
    return await bridge.submit_code(
        user=user, code=code, target_url=target_url, systems=systems
    )


__all__ = [
    "TampermonkeyBridge",
    "chrome_bridge_domains",
    "get_tampermonkey_bridge",
    "is_chrome_bridge_domain",
    "is_tampermonkey_bridge_domain",
    "is_tampermonkey_bridge_enabled",
    "resolve_bridge_key",
    "start_tampermonkey_bridge",
    "stop_tampermonkey_bridge",
    "submit_via_tampermonkey_bridge",
    "tampermonkey_bridge_domains",
]
