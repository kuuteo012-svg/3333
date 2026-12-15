"""
🌐 BROWSER ENGINE — trình duyệt (Playwright/Edge CDP) cho các domain KHÔNG có
API client riêng: MM88, RR88, XX88, GG88.

Đây là bản khôi phục/thu gọn từ bot đời trước (trước khi migrate sang
browser-only — giữ lại phần cần cho các domain cấu hình:
  - Kết nối Edge đang chạy sẵn qua CDP (KHÔNG launch Chromium riêng)
  - TabPool: chỉ đăng ký các tab có sẵn, không tạo tab hoặc cửa sổ mới
  - Tìm ô nhập tài khoản/code, bấm nút submit, đọc kết quả (nhiều tầng
    fallback: selector riêng domain → selector chung SweetAlert/toast →
    quét từ khoá toàn trang → diff text trước/sau khi bấm)
  - Chụp màn hình + lưu HTML khi kết quả không rõ ràng (SCREENSHOT_ON_UNKNOWN)
    để dễ debug khi giao diện site đã đổi so với lúc code cũ chạy.

Module này CỐ TÌNH không import main_script.py ở cấp module (tránh import
vòng, vì main_script.py phải import module này để gọi). Vài hàm dùng
DEFERRED IMPORT (import main_script bên trong thân hàm) để gọi ngược lại
các tiện ích đã có sẵn ở đó (append_code_history, client Telegram) — an
toàn vì lúc các hàm này thực sự được GỌI, main_script đã import xong.
"""
from __future__ import annotations
import url_fallback as _url_fb  # PATCH_MARKER_2026-12-09-mm88-fallback

import asyncio
import json
import os
import ctypes
from pathlib import Path
import ctypes.wintypes
import re as _re
import time
import weakref
from functools import lru_cache
from urllib.parse import urlparse

from playwright.async_api import async_playwright

from config import Config, is_domain_enabled
from logger_setup import logger
from media_helpers import take_result_screenshot
from submission_outcomes import record_outcome, classify_result, ResultStatus
from dashboard import update_latency
from browser_site_profiles import XX88_RESULT_ENDPOINT, browser_domains, get_site_profile
from tab_awake import (
    arrange_dual_windows,
    discover_windows,
    ensure_second_window,
    open_tab_in_window,
    raise_all_browser_windows,
    resize_browser_window,
    show_page_window,
)

try:
    import tab_awake as _tab_awake
except Exception:
    _tab_awake = None

# ============================================================
# DOMAIN SCOPE
# Browser automation remains on one asyncio event loop. Do not call
# Playwright Page/Browser objects from raw threading.Thread workers; the
# TabPool locks and per-domain async workers provide safe parallelism instead.
# ============================================================
BROWSER_DOMAINS = frozenset(d for d in browser_domains() if is_domain_enabled(d))


@lru_cache(maxsize=64)
def _normalize_domain(url: str) -> str:
    p = urlparse(url or "")
    return (p.netloc or p.path).lower().replace("www.", "").strip("/")


def _page_matches_target_base(page_url: str, target_url: str, domain: str = "") -> bool:
    """Require both the host and the configured path for warm-tab reuse.

    Checking only ``domain in page.url`` incorrectly treated GG88's homepage
    as the code form, so a warm tab at ``/`` skipped navigation to
    ``/nhap-code``.
    """
    try:
        current = urlparse(page_url or "")
        target = urlparse(target_url or "")
        current_host = (current.hostname or "").lower().removeprefix("www.")
        target_host = (target.hostname or domain or "").lower().removeprefix("www.")
        if not current_host or current_host != target_host:
            return False
        target_path = (target.path or "/").rstrip("/") or "/"
        current_path = (current.path or "/").rstrip("/") or "/"
        return target_path == "/" or current_path == target_path
    except Exception:
        return False


def _append_code_history_safe(**kwargs):
    """Deferred import wrapper — gọi append_code_history() thật của
    main_script.py mà không cần import nó ở cấp module."""
    try:
        import sys
        _ms = sys.modules.get("__main__")
        if _ms is None or not hasattr(_ms, "append_code_history"):
            import main_script as _ms
        _ms.append_code_history(**kwargs)
    except Exception as e:
        logger.debug(f"⚠️ [Browser] append_history lỗi: {e}")


# ============================================================
# STATE
# ============================================================
class BrowserState:
    def __init__(self):
        self.account_pages: dict = {}       # key "domain|user" -> Page
        self.context_locks: dict = {}
        self.cf_verified: dict = {}
        self.submission_count: dict = {}
        self._input_cache: dict = {}
        # Tab nóng giữ cùng form trong nhiều lượt; nếu React thay DOM thì
        # REACT_FILL_VERIFY_JS sẽ phát hiện handle stale và tự invalidate.
        self._input_cache_ttl: float = 300.0
        self._submits_since_full_reload: dict = {}
        self.is_running = True


bot_state = BrowserState()

# Set from the health-monitor thread through request_browser_memory_cleanup().
# The actual Playwright work remains on the asyncio/browser thread.
_browser_memory_pressure_requested = False


def request_browser_memory_cleanup() -> None:
    """Ask the browser watchdog to run one aggressive but safe RAM pass.

    Thread-safe enough for this use: assigning a Python bool is atomic, while
    all Playwright calls are still executed later on the browser event loop.
    """
    global _browser_memory_pressure_requested
    _browser_memory_pressure_requested = True


def shutdown():
    bot_state.is_running = False


# ============================================================
# SELECTORS
# ============================================================
def _get_domain_username_selectors(domain: str) -> list:
    profile = get_site_profile(domain)
    return list(profile.username_selectors) if profile else []


def _get_domain_result_selectors(domain: str) -> list:
    profile = get_site_profile(domain)
    return list(profile.result_selectors) if profile else []


def _site_profile_value(domain: str, name: str, default):
    profile = get_site_profile(domain)
    return getattr(profile, name, default) if profile else default


CF_SELECTORS = [
    "iframe[src*='turnstile']",
    "iframe[src*='challenges.cloudflare.com']",
    ".cf-turnstile",
    "[data-sitekey]",
]

_CF_STATE_JS = """
() => {
    const text = (document.body.innerText || '').toLowerCase();
    const token = [...document.querySelectorAll(
        'textarea[name="g-recaptcha-response"], textarea[name*="recaptcha"], '
        + 'input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"], '
        + '[data-cf-turnstile-response]'
    )].some((el) => String(
        el.value || el.textContent || el.getAttribute('data-cf-turnstile-response') || ''
    ).trim().length > 20);
    if (token || ['xác thực thành công', 'xac thuc thanh cong', 'verification successful']
        .some((marker) => text.includes(marker))) {
        return false;
    }
    const visible = (el) => {
        if (!el) return false;
        const rect = el.getBoundingClientRect();
        const style = window.getComputedStyle(el);
        return rect.width > 0 && rect.height > 0
            && style.display !== 'none' && style.visibility !== 'hidden';
    };
    if ([...document.querySelectorAll('button')].some((button) => {
        const label = (button.innerText || button.textContent || '').trim();
        return /^(xác thực|xac thuc|verify)$/i.test(label) && visible(button);
    })) return true;
    const loadFailed = ['không tải được captcha', 'khong tai duoc captcha', 'thử lại', 'thu lai']
        .some((marker) => text.includes(marker))
        && ['captcha', 'turnstile', 'cloudflare'].some((marker) => text.includes(marker));
    if (loadFailed) return true;
    return [...document.querySelectorAll(
        "iframe[src*='turnstile'], iframe[src*='challenges.cloudflare.com'], .cf-turnstile, [data-sitekey]"
    )].some(visible);
}
"""

REACT_FILL_JS = """
    ([el, val]) => {
        const proto = el.tagName === 'TEXTAREA'
            ? window.HTMLTextAreaElement.prototype
            : window.HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
        el.focus();
        setter.call(el, '');
        setter.call(el, val);
        el.dispatchEvent(new Event('input', {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
    }
"""

REACT_FILL_VERIFY_JS = """
    ([userEl, codeEl, userVal, codeVal, fillUser]) => {
        const setVal = (el, val) => {
            const proto = el.tagName === 'TEXTAREA'
                ? window.HTMLTextAreaElement.prototype
                : window.HTMLInputElement.prototype;
            const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
            el.focus();
            setter.call(el, '');
            setter.call(el, val);
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
        };
        if (userEl && fillUser) setVal(userEl, userVal);
        setVal(codeEl, codeVal);
        return {
            actualUser: userEl ? userEl.value : null,
            actualCode: codeEl.value,
        };
    }
"""

# Giống REACT_FILL_VERIFY_JS nhưng tự quyết định giữ tài khoản điền sẵn ngay
# trong trang (bớt 1 round-trip CDP input_value()). Nếu ô tài khoản đã chứa
# đúng tài khoản cần dùng thì chỉ nhập code.
REACT_FILL_PRESERVE_JS = """
    ([userEl, codeEl, userVal, codeVal, preserve, manual]) => {
        const setVal = (el, val) => {
            const proto = el.tagName === 'TEXTAREA'
                ? window.HTMLTextAreaElement.prototype
                : window.HTMLInputElement.prototype;
            const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
            el.focus();
            setter.call(el, '');
            setter.call(el, val);
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
        };
        let preserved = false;
        if (userEl) {
            const cur = (userEl.value || '').trim();
            if (manual && cur && cur.toLowerCase() !== String(userVal).trim().toLowerCase()) {
                return {accountChanged: true};
            }
            preserved = !!preserve && !!cur && cur.toLowerCase() === String(userVal).trim().toLowerCase();
            if (!preserved) setVal(userEl, userVal);
        }
        setVal(codeEl, codeVal);
        return {
            actualUser: userEl ? userEl.value : null,
            actualCode: codeEl.value,
            preserved,
        };
    }
"""

_MANUAL_VERIFY_KEYWORDS = [
    "mã xác thực", "ma xac thuc",
    "nhập đúng mã trong ảnh", "nhap dung ma trong anh",
    "hoàn tất xác minh", "hoan tat xac minh",
    "nhập mã xác nhận", "nhap ma xac nhan",
    "kéo thanh trượt", "keo thanh truot",
    "hoàn thành ghép", "hoan thanh ghep",
]
_LLWIN_VERIFICATION_SELECTOR = (
    '[class*="gocaptcha-module_wrapper"], '
    '[class*="gocaptcha-module_header"]'
)
_MANUAL_VERIFICATION_SIGNAL = "__MANUAL_VERIFICATION__"


def _needs_manual_verify(text: str) -> bool:
    if not text:
        return False
    low = text.strip().lower()
    return any(k in low for k in _MANUAL_VERIFY_KEYWORDS)


def _llwin_verification_text(text: str) -> bool:
    return _needs_manual_verify(text) or bool(_re.search(
        r"(?:xác (?:thực|minh)|xac (?:thuc|minh)|captcha|verification)",
        text, flags=_re.IGNORECASE,
    ))


# ============================================================
# EDGE CDP CONNECT — EXISTING BROWSER ONLY
# ============================================================
_pw_instance = None
_edge_browser = None
_shared_context = None
_browser_lock = None
_cdp_connect_task = None
_cdp_retry_at: float = 0.0
_cdp_last_error = None


def _get_launch_lock():
    global _browser_lock
    if _browser_lock is None:
        _browser_lock = asyncio.Lock()
    return _browser_lock










def _consume_cdp_connect_result(task) -> None:
    # Retrieve background exceptions even if all waiters were cancelled.
    if not task.cancelled():
        task.exception()


async def _connect_existing_browser():
    global _pw_instance, _edge_browser, _shared_context, _cdp_retry_at, _cdp_last_error
    try:
        if _pw_instance is None:
            _pw_instance = await async_playwright().start()
        host = getattr(Config, "EDGE_CDP_HOST", "127.0.0.1")
        port = getattr(Config, "EDGE_CDP_PORT", 9222)
        url = f"http://{host}:{port}"
        timeout = max(1.0, float(getattr(Config, "EDGE_CDP_CONNECT_TIMEOUT_SECONDS", 15.0)))
        browser = await _pw_instance.chromium.connect_over_cdp(url, timeout=int(timeout * 1000))
        if not browser.contexts:
            raise RuntimeError("Edge CDP: no existing browser context; open Edge manually")
        _edge_browser = browser
        _shared_context = browser.contexts[0]
        _cdp_last_error = None
        _cdp_retry_at = 0.0
        logger.info("✅ [Edge-CDP] Dùng context hiện có (%s tab); không tạo browser/tab mới", len(_shared_context.pages))
        return _shared_context
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _edge_browser = None
        _shared_context = None
        _cdp_last_error = exc
        cooldown = max(1.0, float(getattr(Config, "EDGE_CDP_RECONNECT_COOLDOWN_SECONDS", 5.0)))
        _cdp_retry_at = time.monotonic() + cooldown
        logger.error("❌ [Edge-CDP] Attach thất bại: %s. Chờ %.1fs rồi thử lại; bot không tự mở Edge.", exc, cooldown)
        raise


async def get_or_launch_browser_context(user: str = "shared", force_reconnect: bool = False):
    """Share one CDP attach across all workers; preserve a healthy connection."""
    global _cdp_connect_task, _shared_context, _edge_browser
    # A closed page is not a disconnected browser: don't reattach a healthy CDP.
    if not force_reconnect and _shared_context is not None and _edge_browser is not None and _edge_browser.is_connected():
        return _shared_context
    async with _get_launch_lock():
        if force_reconnect:
            _shared_context = None
            _edge_browser = None
        elif _shared_context is not None and _edge_browser is not None and _edge_browser.is_connected():
            return _shared_context
        if _cdp_connect_task is None or _cdp_connect_task.done():
            remaining = _cdp_retry_at - time.monotonic()
            if remaining > 0:
                raise RuntimeError(f"CDP attach cooldown: retry in {remaining:.1f}s") from _cdp_last_error
            _cdp_connect_task = asyncio.create_task(_connect_existing_browser(), name="edge-cdp-attach")
            _cdp_connect_task.add_done_callback(_consume_cdp_connect_result)
        pending = _cdp_connect_task
    # A submit timeout must not cancel the shared attach used by other workers.
    return await asyncio.shield(pending)


_browser_hwnd: int = 0
_last_restore_at: float = 0.0


def _find_browser_hwnd() -> int:
    global _browser_hwnd
    if _browser_hwnd:
        if ctypes.windll.user32.IsWindow(_browser_hwnd):
            return _browser_hwnd
        _browser_hwnd = 0

    found = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)

    def _cb(hwnd, _):
        if not ctypes.windll.user32.IsWindowVisible(hwnd):
            return True
        length = ctypes.windll.user32.GetWindowTextLengthW(hwnd)
        if length == 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        ctypes.windll.user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.lower()
        if any(k in title for k in ("edge", "microsoft edge", "chrome")):
            rect = ctypes.wintypes.RECT()
            ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect))
            w = rect.right - rect.left
            h = rect.bottom - rect.top
            if w > 100 and h > 50:
                found.append((w * h, hwnd))
        return True

    ctypes.windll.user32.EnumWindows(WNDENUMPROC(_cb), 0)
    if not found:
        return 0
    found.sort(key=lambda x: x[0], reverse=True)
    _browser_hwnd = found[0][1]
    return _browser_hwnd


def edge_restore():
    global _last_restore_at
    try:
        now = time.monotonic()
        if now - _last_restore_at < 2.0:
            return
        _last_restore_at = now
        hwnd = _find_browser_hwnd()
        if hwnd:
            user32 = ctypes.windll.user32
            # Chỉ khôi phục khi cửa sổ đang bị thu nhỏ. SW_RESTORE trên cửa sổ
            # đang phóng to sẽ thu nó về cỡ thường -> trang nặng bị bố trí lại
            # (giật/nhảy) mỗi vài giây.
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            # Submit bình thường không cướp focus. Riêng QQ88/HI88 khi cần
            # xác minh thủ công sẽ dùng _show_manual_verification_page().
            logger.debug("🔼 Edge restored; active tab selected by Playwright")
    except Exception as e:
        logger.debug(f"browser_restore error: {e}")


def _manual_verification_foreground_enabled(domain: str) -> bool:
    if not bool(getattr(Config, "MANUAL_VERIFICATION_FOREGROUND", True)):
        return False
    configured = str(
        getattr(
            Config,
            "MANUAL_VERIFICATION_FOREGROUND_DOMAINS",
            "tangquaqq88.com,hi88-freecode.pages.dev",
        )
        or ""
    )
    domains = {item.strip().lower() for item in configured.split(",") if item.strip()}
    return str(domain or "").lower() in domains or (
        domain == "llwincode.com" and Config.FOREGROUND_ON_VERIFICATION_SUBMIT
    )


def _force_edge_window_foreground() -> bool:
    """Đưa cửa sổ Edge thật ra trước để người dùng tự xử lý challenge.

    Không dùng cho submit thường vì SetForegroundWindow sẽ cướp focus.
    """
    try:
        hwnd = _find_browser_hwnd()
        if not hwnd:
            return False
        user32 = ctypes.windll.user32
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        else:
            user32.ShowWindow(hwnd, 5)  # SW_SHOW
        try:
            user32.BringWindowToTop(hwnd)
        except Exception:
            pass
        try:
            user32.SetForegroundWindow(hwnd)
        except Exception:
            pass
        return True
    except Exception as exc:
        logger.debug(f"manual foreground error: {exc}")
        return False


async def _raise_browser_windows_for_domain(page, domain: str) -> int:
    """Đưa TẤT CẢ cửa sổ Edge CDP (cả 2 cửa sổ Trái/Phải) lên thao tác mỗi khi nhập mã."""
    if not bool(getattr(Config, "BRING_ALL_BROWSER_WINDOWS_ON_SUBMIT", True)):
        return 0
    domain_pages = []
    if _tab_pool is not None:
        for entry in list(_tab_pool._domains.get(domain, [])):
            pg = entry.get("page")
            if pg is not None and not safe_is_closed(pg):
                domain_pages.append(pg)
    all_pages = []
    if _edge_browser is not None:
        try:
            for ctx in list(_edge_browser.contexts):
                all_pages.extend(list(ctx.pages))
        except Exception:
            pass
    elif _shared_context is not None:
        try:
            all_pages.extend(list(_shared_context.pages))
        except Exception:
            pass
    try:
        return await raise_all_browser_windows(
            domain_pages=domain_pages,
            active_page=page,
            all_context_pages=all_pages,
            cdp_port=int(getattr(Config, "EDGE_CDP_PORT", 9224) or 9224),
        )
    except Exception as exc:
        logger.debug(f"⚠️ [{domain}] raise_all_browser_windows lỗi: {exc}")
        return 0


async def _show_manual_verification_page(page, domain: str, tag: str = "") -> bool:
    """Chọn đúng tab Edge và đưa cả 2 cửa sổ Edge CDP lên màn hình để xác minh."""
    if page is None or safe_is_closed(page) or not _manual_verification_foreground_enabled(domain):
        return False
    if bool(getattr(Config, "BRING_ALL_BROWSER_WINDOWS_ON_SUBMIT", True)):
        await _raise_browser_windows_for_domain(page, domain)
    if domain == "llwincode.com":
        return await show_page_window(page)
    try:
        edge_restore()
        await page.bring_to_front()
    except Exception as exc:
        logger.debug(f"⚠️ [{domain}] bring_to_front lỗi: {exc}")
    foreground = _force_edge_window_foreground()
    logger.warning(
        "👁️ %s%s đã đưa tab xác minh ra màn hình — hãy tự hoàn tất Cloudflare/captcha nếu được yêu cầu",
        f"{tag} " if tag else "",
        domain,
    )
    return foreground


# ============================================================
# CLOUDFLARE DETECTION
# ============================================================
async def _cf_already_passed(page, domain: str = "") -> bool:
    """Return True only when the page exposes a verified signal.

    Turnstile/reCAPTCHA runs in a cross-origin iframe, so the reliable signal
    available to the host page is either a non-empty response token or an
    explicit verified/success marker. This function only observes state; it
    never clicks a challenge or tries to solve it.
    """
    try:
        state = await page.evaluate(
            """
            () => {
                const text = (document.body.innerText || '').toLowerCase();
                const successMarkers = [
                    'xác thực thành công', 'xac thuc thanh cong',
                    'verification successful', 'verified',
                ];
                const token = [...document.querySelectorAll(
                    'textarea[name="g-recaptcha-response"], textarea[name*="recaptcha"], '
                    + 'input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"], '
                    + '[data-cf-turnstile-response]'
                )].some((el) => String(
                    el.value || el.textContent || el.getAttribute('data-cf-turnstile-response') || ''
                ).trim().length > 20);
                const marker = successMarkers.some((value) => text.includes(value));
                return {token, marker};
            }
            """
        )
        return bool(state and (state.get("token") or state.get("marker")))
    except Exception:
        return False


async def _wait_for_cloudflare_passed_and_cleanup(page, domain: str = "", timeout_seconds: float | None = None) -> bool:
    """Wait for a verified token/marker, then close only non-verification popups."""
    wait_seconds = float(
        timeout_seconds
        if timeout_seconds is not None
        else getattr(Config, "VERIFICATION_BUTTON_WAIT_SECONDS", 1.5)
    )
    try:
        # Keep the polling inside the page. The previous Python loop made up
        # to 20 CDP round-trips per second while Turnstile was completing.
        handle = await page.wait_for_function(
            """
            () => {
                const text = (document.body.innerText || '').toLowerCase();
                const marker = [
                    'xác thực thành công', 'xac thuc thanh cong',
                    'verification successful', 'verified',
                ].some((value) => text.includes(value));
                const token = [...document.querySelectorAll(
                    'textarea[name="g-recaptcha-response"], textarea[name*="recaptcha"], '
                    + 'input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"], '
                    + '[data-cf-turnstile-response]'
                )].some((el) => String(
                    el.value || el.textContent || el.getAttribute('data-cf-turnstile-response') || ''
                ).trim().length > 20);
                return token || marker;
            }
            """,
            timeout=min(8000.0, max(500.0, wait_seconds * 1000.0)),
            polling=100,
        )
        try:
            await handle.dispose()
        except Exception:
            pass
    except Exception:
        return False
    await _close_unwanted_popups(page)
    return True


async def is_cloudflare_present(page, domain: str = "") -> bool:
    try:
        return bool(await page.evaluate(_CF_STATE_JS))
    except Exception:
        return False


async def safe_is_visible(element) -> bool:
    try:
        return await element.is_visible()
    except Exception:
        return False


def safe_is_closed(page) -> bool:
    try:
        if page is None:
            return True
        return page.is_closed()
    except Exception:
        return True


# ============================================================
# INPUT FIELDS
# ============================================================
def _invalidate_input_cache(key: str):
    bot_state._input_cache.pop(key, None)


def _invalidate_page_input_cache(page) -> None:
    suffix = f"|{id(page)}"
    for cache_key in [key for key in list(bot_state._input_cache) if key.endswith(suffix)]:
        bot_state._input_cache.pop(cache_key, None)


async def find_input_fields(page, cache_key: str = None, domain: str = ""):
    now = time.time()

    if cache_key:
        cached = bot_state._input_cache.get(cache_key)
        if cached:
            username_input, code_input, cache_time = cached
            if now - cache_time < bot_state._input_cache_ttl:
                # Page/DOM rerender được xử lý ở lớp fill: nếu JS handle đã
                # detached, REACT_FILL_VERIFY_JS sẽ throw và submit path sẽ
                # invalidate rồi tìm selector lại. Không gọi is_visible()
                # ở đây nữa vì đó là thêm một round-trip CDP trên mọi submit.
                if code_input:
                    return username_input, code_input
                _invalidate_input_cache(cache_key)

    username_input = None
    code_input = None
    domain_username_selectors = _get_domain_username_selectors(domain)

    username_selectors = domain_username_selectors + [
        "#account-code", "#username-input", "#ten_tai_khoan",
        "input#username", "input[name='username']",
        "input[placeholder*='người dùng' i]", "input[placeholder*='tên' i]",
        "input[placeholder*='tài' i]", "input[placeholder*='tài khoản' i]",
        "input[placeholder*='user' i]", "input[placeholder*='đăng nhập' i]",
        "input[name='ten_tai_khoan']", "input[id='username']", "input[type='text']",
    ]

    profile = get_site_profile(domain)
    domain_code_selectors = list(profile.code_selectors) if profile else []
    code_selectors = domain_code_selectors + [
        "#enter-code-code", "#promo-code", "#giftcode-input", "input[placeholder='Nhập mã']", "input[autocomplete='one-time-code']",
        "input#code", "input[name='code']", "input[placeholder*='mã code' i]",
        "input[placeholder*='code' i]", "input[placeholder*='mã' i]",
        "input[name='giftcode']", "input[id='code']", "input[id*='code' i]", "input[id*='promo' i]",
    ]

    try:
        selector_result = await page.evaluate(
            """
            ({usernameSelectors, codeSelectors}) => {
                const visible = (el) => {
                    if (!el || el.disabled) return false;
                    const s = getComputedStyle(el), r = el.getBoundingClientRect();
                    return s.display !== 'none' && s.visibility !== 'hidden' &&
                           r.width > 0 && r.height > 0;
                };
                const first = (selectors, skipEl) => {
                    for (const sel of selectors) {
                        try {
                            const el = document.querySelector(sel);
                            if (el && el === skipEl) continue;
                            if (visible(el)) return sel;
                        } catch (_) {}
                    }
                    return null;
                };
                // Chọn ô code trước, rồi bỏ qua chính nó khi tìm ô tài khoản: trang
                // chỉ có một ô text (không có ô tài khoản) không được điền tên vào ô code.
                const codeSel = first(codeSelectors, null);
                const codeEl = codeSel ? document.querySelector(codeSel) : null;
                return {username: first(usernameSelectors, codeEl), code: codeSel};
            }
            """,
            {"usernameSelectors": username_selectors, "codeSelectors": code_selectors},
        )
        if selector_result:
            if selector_result.get("username"):
                username_input = await page.query_selector(selector_result["username"])
            if selector_result.get("code"):
                code_input = await page.query_selector(selector_result["code"])

        if not username_input or not code_input:
            inputs = await page.query_selector_all(
                "input:not([type='hidden']):not([type='checkbox']):not([type='radio']):not([type='submit'])"
            )
            visible_inputs = []
            for inp in inputs:
                if await safe_is_visible(inp):
                    visible_inputs.append(inp)
            if len(visible_inputs) >= 2:
                if not username_input:
                    username_input = visible_inputs[0]
                if not code_input:
                    code_input = visible_inputs[1]
            elif len(visible_inputs) == 1 and not code_input:
                code_input = visible_inputs[0]

    except Exception as e:
        logger.debug(f"⚠️ Error finding input fields: {e}")

    if cache_key and code_input:
        bot_state._input_cache[cache_key] = (username_input, code_input, now)

    return username_input, code_input


async def scroll_to_input_fields(page):
    try:
        found = await page.evaluate(
            """
            () => {
                const inputs = document.querySelectorAll('input[type="text"], input:not([type="hidden"])');
                if (inputs.length > 0) {
                    const firstInput = inputs[0];
                    firstInput.scrollIntoView({behavior: 'auto', block: 'center'});
                    firstInput.focus();
                    return true;
                }
                return false;
            }
            """
        )
        return found
    except Exception as e:
        logger.debug(f"⚠️ Scroll error: {e}")
        return False


async def open_mm88_code_form(page) -> bool:
    """MM88 may land on its home shell before exposing the code form."""
    try:
        clicked = await page.evaluate(
            """
            () => {
                const nodes = [...document.querySelectorAll('a,button,[role="button"],span')];
                const target = nodes.find((el) => {
                    const text = (el.innerText || el.textContent || '').trim().toLowerCase();
                    return text === 'nhập code' || text === 'nhap code';
                });
                if (!target) return false;
                const clickable = target.closest('a,button,[role="button"]') || target;
                clickable.click();
                return true;
            }
            """
        )
        if not clicked:
            return False
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=3000)
        except Exception:
            pass
        await asyncio.sleep(0.05)
        return True
    except Exception as e:
        logger.warning(f"⚠️ MM88 Nhập Code navigation lỗi: {e}")
        return False


async def open_site_form_if_needed(page, domain: str) -> bool:
    """Bấm bước mở form theo profile (vd. tâm vòng quay s8.codes).

    Chỉ bấm khi chưa có ô code nào hiển thị; trả True nếu đã bấm.
    """
    profile = get_site_profile(domain) if domain else None
    pre_clicks = list(getattr(profile, "pre_click_selectors", ()) or ()) if profile else []
    if not pre_clicks:
        return False

    code_visible_js = """
        (sels) => sels.some((s) => {
            try {
                const el = document.querySelector(s);
                if (!el) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            } catch (_) { return false; }
        })
    """
    code_sels = list(profile.code_selectors)
    try:
        if await page.evaluate(code_visible_js, code_sels):
            return False
    except Exception:
        pass

    clicked = False
    for sel in pre_clicks:
        locator = page.locator(sel.strip()).first
        try:
            await locator.click(timeout=1500)
            clicked = True
        except Exception:
            try:
                # SVG hay bị phần tử khác che hit-target -> bắn thẳng sự kiện click.
                await locator.dispatch_event("click", timeout=1000)
                clicked = True
            except Exception:
                continue
        if clicked:
            break
    if not clicked:
        logger.debug(f"⚠️ [{domain}] Không bấm được bước mở form: {pre_clicks}")
        return False

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        try:
            if await page.evaluate(code_visible_js, code_sels):
                break
        except Exception:
            break
        await asyncio.sleep(0.1)
    return True


# ============================================================
# SUBMIT BUTTON CLICKING
# ============================================================
async def _response_to_result_text(response) -> str:
    is_xx88 = response.url.partition("?")[0] == XX88_RESULT_ENDPOINT
    if is_xx88 and response.status == 429:
        return "HTTP 429"

    try:
        payload = await response.json()
    except Exception:
        try:
            payload = (await response.text()).strip()
        except Exception:
            return ""
        if not is_xx88:
            return payload

    xx88_data = payload.get("data") if is_xx88 and isinstance(payload, dict) else None
    xx88_points = xx88_data.get("pointsAdded") if isinstance(xx88_data, dict) else None

    # Các site không thống nhất tên trường response: có site dùng message,
    # site khác dùng msg/detail/result/content hoặc lồng trong data/payload.
    # Thu thập các giá trị nguyên thủy trong JSON giúp bộ phân loại đọc được
    # kết quả ngay cả khi popup DOM không xuất hiện.
    preferred_keys = (
        "message",
        "msg",
        "error",
        "detail",
        "result",
        "status",
        "content",
        "description",
    )
    parts: list[str] = []

    def collect(value, depth: int = 0) -> None:
        if value is None or depth > 3:
            return
        if isinstance(value, dict):
            # Ưu tiên các trường có khả năng chứa thông báo kết quả.
            for key in preferred_keys:
                if key in value:
                    collect(value[key], depth + 1)
            # Vẫn duyệt các trường còn lại để hỗ trợ data/payload lồng nhau.
            for key, item in value.items():
                if value is xx88_data and key == "pointsAdded":
                    continue  # Số điểm (vd 429) không phải mã trạng thái HTTP.
                if key not in preferred_keys:
                    collect(item, depth + 1)
        elif isinstance(value, (list, tuple)):
            for item in value[:20]:
                collect(item, depth + 1)
        elif isinstance(value, (str, int, float, bool)):
            text = str(value).strip()
            if text and text not in parts:
                parts.append(text)

    collect(payload)
    text = " ".join(parts)[:4000]
    if is_xx88 and classify_result(text) in (
        ResultStatus.SUCCESS_POINTS, ResultStatus.SUCCESS_NO_POINTS,
    ):
        if not 200 <= response.status < 300:
            return ""
        if type(xx88_points) is int and xx88_points >= 0:
            if xx88_points:
                return f"Sử dụng code thành công! Đã cộng {xx88_points} điểm"
            return "Sử dụng code thành công!"
    return text


# ============================================================
# TURNSTILE SOLVED DETECTION + PENDING-VERIFICATION WATCHER
# ============================================================
_TURNSTILE_HOST_STATE_JS = """
() => {
    const visible = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        const s = getComputedStyle(el);
        return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden';
    };
    const hasWidget = [...document.querySelectorAll(
        "iframe[src*='turnstile'], iframe[src*='challenges.cloudflare.com'], "
        + "iframe[src*='recaptcha'], iframe[src*='google.com/recaptcha'], "
        + ".cf-turnstile, .g-recaptcha, [data-sitekey]"
    )].some(visible);
    const token = [...document.querySelectorAll(
        'textarea[name="g-recaptcha-response"], textarea[name*="recaptcha"], '
        + 'input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"], '
        + '[data-cf-turnstile-response]'
    )].some((el) => String(
        el.value || el.textContent || el.getAttribute('data-cf-turnstile-response') || ''
    ).trim().length > 20);
    return {hasWidget, token};
}
"""

_TURNSTILE_READY_JS = """
() => {
    const nodes = document.querySelectorAll(
        "iframe[src*='turnstile'], iframe[src*='challenges.cloudflare.com'], "
        + ".cf-turnstile, [data-sitekey], input[name='cf-turnstile-response'], "
        + "textarea[name='cf-turnstile-response']"
    );
    const tokenNodes = document.querySelectorAll(
        "input[name='cf-turnstile-response'], textarea[name='cf-turnstile-response'], "
        + "[data-cf-turnstile-response]"
    );
    const token = [...tokenNodes].some((el) => String(
        el.value || el.textContent || el.getAttribute('data-cf-turnstile-response') || ''
    ).trim().length > 20);
    return {hasWidget: nodes.length > 0, token};
}
"""

# README v4.6: đường DOM chỉ nhảy tab cho XX88. Các site khác giữ polling như cũ.
_DOM_HOP_DOMAINS = frozenset({"xx88code.com"})


async def _turnstile_token_ready(page) -> bool:
    """True khi không có widget (không cần chờ) hoặc widget đã có token mới."""
    state = await page.evaluate(_TURNSTILE_READY_JS)
    if not state or not state.get("hasWidget"):
        return True
    return bool(state.get("token"))


async def _wait_for_turnstile_ready(page, domain: str, timeout_s: float) -> bool:
    """Wait for a normal page-generated Turnstile token when a widget exists.

    This does not solve or bypass Turnstile. It only prevents the bot from
    clicking submit with an empty/consumed token. If the page has no widget,
    submission may proceed normally. For XX88 a background tab is brought to
    the front (inside Edge only) so its widget can run; see tab_awake.hop_until.
    """
    if _tab_awake is not None and _tab_awake.hop_enabled() and domain in _DOM_HOP_DOMAINS:
        return await _tab_awake.hop_until(
            page,
            domain,
            lambda: _turnstile_token_ready(page),
            budget_s=max(0.0, float(timeout_s)),
            tag="dom",
        )

    deadline = time.monotonic() + max(0.0, float(timeout_s))
    while True:
        try:
            if await _turnstile_token_ready(page):
                return True
        except Exception:
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(max(0.05, float(getattr(Config, "CF_POLL_INTERVAL", 0.10))))


_PENDING_VERIFY_TASKS: dict = {}
# Kết quả business sau nhánh xác minh thủ công. Key theo domain/account/code
# để domain worker có thể nhận lại SUCCESS/FAILED sau khi watcher hoàn tất.
_PENDING_VERIFY_RESULTS: dict[tuple[str, str, str], dict] = {}


def _verification_result_key(domain: str, account: str, code: str) -> tuple[str, str, str]:
    return (str(domain or "").lower(), str(account or "").lower(), str(code or "").upper())


def consume_pending_verification_result(domain: str, account: str, code: str) -> dict | None:
    """Lấy và xoá outcome do Verify-Watch ghi lại cho đúng mã/account."""
    return _PENDING_VERIFY_RESULTS.pop(_verification_result_key(domain, account, code), None)


def _verification_pending(page) -> bool:
    task = _PENDING_VERIFY_TASKS.get(id(page))
    return task is not None and not task.done()



async def _turnstile_solved(page) -> bool:
    """True khi Turnstile đã xong (hoặc không có widget nào để chờ)."""
    try:
        state = await page.evaluate(_TURNSTILE_HOST_STATE_JS)
    except Exception:
        return False
    if not state:
        return False
    if state.get("token") or not state.get("hasWidget"):
        return True
    # Widget nằm trong iframe cross-origin: host DOM không đọc được chữ
    # "Thành công!", nhưng Playwright đọc được qua page.frames.
    try:
        for frame in page.frames:
            if "challenges.cloudflare.com" not in (frame.url or ""):
                continue
            text = await frame.evaluate(
                "() => ((document.body && document.body.innerText) || '')"
            )
            low = str(text or "").lower()
            if any(m in low for m in ("thành công", "thanh cong", "success", "verified")):
                return True
    except Exception:
        pass
    return False


async def _verification_token_present(page) -> bool:
    """Chỉ quan sát token do reCAPTCHA/Turnstile của trang tạo ra.

    Không giải CAPTCHA. Dùng để biết người dùng đã hoàn tất challenge trước
    khi bot bấm nút Xác thực của chính site.
    """
    try:
        state = await page.evaluate(_TURNSTILE_HOST_STATE_JS)
        return bool(state and state.get("token"))
    except Exception:
        return False


async def _wait_turnstile_solved(page, timeout_seconds: float) -> bool:
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    while True:
        if safe_is_closed(page):
            return False
        if await _turnstile_solved(page):
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.15)


async def _click_verify_button_now(page) -> bool:
    try:
        btn = page.get_by_role(
            "button", name=_re.compile(r"^\s*(xác thực|xac thuc|verify)\s*$", _re.I)
        ).last
        if await btn.count() and await btn.is_visible() and await btn.is_enabled():
            await btn.click(timeout=2000, no_wait_after=True)
            return True
    except Exception:
        pass
    try:
        return bool(await page.evaluate(
            """() => {
                const el = [...document.querySelectorAll('button,[role="button"]')].find((b) => {
                    const t = (b.innerText || b.textContent || '').trim().toLowerCase();
                    const r = b.getBoundingClientRect();
                    return /^(xác thực|xac thuc|verify)$/.test(t) && r.width > 0 && !b.disabled;
                });
                if (!el) return false;
                el.click();
                return true;
            }"""
        ))
    except Exception:
        return False


async def _wait_and_click_verify_button(page, timeout_seconds: float | None = None) -> bool:
    """Wait briefly for the site's own Verify button after Turnstile solves.

    QQ88 can finish Turnstile first and mount the React verify button a few
    hundred milliseconds later. The old watcher did one immediate lookup and
    therefore logged "Turnstile xong nhưng không thấy nút Xác thực".
    """
    wait_s = float(
        timeout_seconds
        if timeout_seconds is not None
        else getattr(Config, "VERIFY_BUTTON_POST_SOLVE_WAIT_SECONDS", 4.0)
    )
    deadline = time.monotonic() + max(0.25, wait_s)
    while not safe_is_closed(page) and time.monotonic() < deadline:
        if await _click_verify_button_now(page):
            return True
        # QQ88 có thể mount nút sau khi iframe/token vừa biến mất; vì vậy
        # không kết luận "đã xong" ngay khi challenge biến mất. Chờ hết cửa
        # sổ ngắn này để bắt được nút React xuất hiện trễ.
        await asyncio.sleep(0.10)
    try:
        # Không còn challenge sau thời gian chờ thường nghĩa là site đã tự
        # chuyển bước; cho result detector tiếp tục thay vì giữ PENDING.
        return not await is_cloudflare_present(page)
    except Exception:
        return False


async def _wait_for_site_result_popup(page, domain: str, timeout_seconds: float | None = None) -> bool:
    """Chờ popup kết quả riêng của site xuất hiện sau bước Xác thực.

    QQ88/HI88 tạo popup kết quả sau request verify bất đồng bộ. Nếu cleanup
    chạy ngay khi Turnstile vừa xong, input có thể bị reset trước khi popup
    mount và popup muộn sẽ che lượt mã tiếp theo. Hàm này chỉ *quan sát* nút
    đóng đã cấu hình trong SiteProfile, chưa click gì.
    """
    profile = get_site_profile(domain) if domain else None
    selectors = list(getattr(profile, "popup_dismiss_selectors", ()) or ()) if profile else []
    texts = [str(t).strip().lower() for t in (getattr(profile, "popup_dismiss_texts", ()) or ()) if str(t).strip()] if profile else []
    if not selectors and not texts:
        return False
    wait_s = float(
        timeout_seconds
        if timeout_seconds is not None
        else getattr(Config, "VERIFICATION_RESULT_POPUP_WAIT_SECONDS", 3.0)
    )
    wait_s = max(0.5, min(15.0, wait_s))
    try:
        handle = await page.wait_for_function(
            r"""
            ([selectors, texts]) => {
                const isVisible = (el) => {
                    if (!el || !el.isConnected) return false;
                    const st = getComputedStyle(el);
                    if (st.display === 'none' || st.visibility === 'hidden') return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                const norm = (s) => String(s || '').trim().toLowerCase().replace(/\s+/g, ' ');
                const inOverlay = (el) => {
                    for (let n = el; n && n !== document.body && n !== document.documentElement; n = n.parentElement) {
                        const role = n.getAttribute && n.getAttribute('role');
                        if (role === 'dialog' || role === 'alertdialog') return true;
                        if (n.getAttribute && n.getAttribute('aria-modal') === 'true') return true;
                        const st = getComputedStyle(n);
                        const cls = String(n.className || '');
                        if (st.position === 'fixed' || /modal|popup|overlay|dialog|backdrop|alert/i.test(cls)) return true;
                    }
                    return false;
                };
                for (const sel of selectors) {
                    try {
                        for (const el of document.querySelectorAll(sel)) {
                            if (isVisible(el)) return true;
                        }
                    } catch (_) {}
                }
                if (texts.length) {
                    for (const el of document.querySelectorAll('button,[role="button"],a')) {
                        if (!isVisible(el) || !inOverlay(el)) continue;
                        if (texts.includes(norm(el.innerText || el.textContent || el.getAttribute('aria-label')))) return true;
                    }
                }
                return false;
            }
            """,
            arg=[selectors, texts],
            timeout=wait_s * 1000.0,
            polling=100,
        )
        try:
            return bool(await handle.json_value())
        finally:
            try:
                await handle.dispose()
            except Exception:
                pass
    except Exception:
        return False


async def _cleanup_after_verification_watcher(
    page, domain: str, target_url: str, key: str, tag: str
) -> bool:
    """Dọn đúng popup kết quả QQ88/HI88 trước khi watcher nhả tab."""
    popup_ready = await _wait_for_site_result_popup(page, domain)
    if popup_ready:
        logger.info(f"🧹 {tag} popup kết quả đã xuất hiện → chạy cleanup riêng của {domain}")
    else:
        logger.warning(
            f"⚠️ {tag} chưa thấy nút popup kết quả trong thời gian chờ — "
            "vẫn chạy cleanup chuẩn để không để overlay cũ che lượt sau"
        )

    # If the result popup did not mount quickly, reload immediately instead of
    # waiting many more seconds. Navigation cancels any late async popup from the
    # previous verification, so the next code cannot inherit a stale overlay.
    cleaned = await _clean_page_after_submit(
        page, domain, target_url, key, force_full=not popup_ready
    )
    if not cleaned:
        logger.warning(f"⚠️ {tag} cleanup chuẩn thất bại")
        return False

    # Kiểm tra thêm sau targeted cleanup. Nếu overlay vẫn còn thì reload ngay,
    # không để watcher kết thúc rồi TabPool cấp page cho code kế tiếp.
    post = await _close_unwanted_popups(page)
    if post.get("stuck"):
        logger.warning(f"⚠️ {tag} overlay vẫn còn sau cleanup → force reload")
        cleaned = await _clean_page_after_submit(
            page, domain, target_url, key, force_full=True
        )
    if cleaned:
        logger.info(f"✅ {tag} cleanup hoàn tất — tab sẵn sàng cho mã kế tiếp")
    return bool(cleaned)


async def _manual_verify_hint_now(page) -> str:
    """Cheap one-shot probe for site captcha/manual-verification text.

    Used immediately after the primary submit click so HI88/QQ88 can hand the
    visible tab to the user without first burning the normal Turnstile wait.
    """
    try:
        text = await page.evaluate(
            """() => {
                const selectors = [
                    '[role="dialog"]', '[role="alertdialog"]', '.modal',
                    '[class*="captcha" i]', '[class*="verify" i]',
                    '[class*="dialog" i]'
                ];
                let out = '';
                for (const sel of selectors) {
                    for (const el of document.querySelectorAll(sel)) {
                        const r = el.getBoundingClientRect();
                        const st = getComputedStyle(el);
                        if (r.width <= 0 || r.height <= 0 || st.display === 'none' || st.visibility === 'hidden') continue;
                        out += ' ' + (el.innerText || el.textContent || '');
                        if (out.length > 1800) return out.slice(0, 1800);
                    }
                }
                return out.slice(0, 1800);
            }"""
        )
    except Exception:
        return ''
    text = str(text or '').strip()
    return text if _needs_manual_verify(text) else ''


def _manual_image_captcha_text(text: str) -> bool:
    low = str(text or "").lower()
    return any(marker in low for marker in (
        "nhập đúng mã trong ảnh", "nhap dung ma trong anh",
        "nhập mã trong ảnh", "nhap ma trong anh",
        "captcha ảnh", "captcha anh",
    ))


_LLWIN_FAST_PROBE_JS = r"""
([verifySel, domSels]) => {
    const isVis = (el) => {
        if (!el || !el.isConnected) return false;
        const st = getComputedStyle(el);
        return st.display !== 'none' && st.visibility !== 'hidden'
            && el.offsetWidth > 0 && el.offsetHeight > 0;
    };
    let verifyOpen = false;
    try {
        for (const el of document.querySelectorAll(verifySel)) {
            if (isVis(el)) { verifyOpen = true; break; }
        }
    } catch (_) {}
    if (verifyOpen) return {verifyOpen: true, text: ''};

    const fastSels = [
        ...(domSels || []),
        '.swal2-popup', '.swal2-html-container', '.swal2-title',
        '[role="alertdialog"]', '[role="alert"]', '[role="dialog"]',
        '[data-sonner-toast]', '.Toastify__toast-body',
        '.ant-message-notice-content', '.ant-notification-notice-message',
        '.el-message', '.van-toast', '.van-dialog',
        '[class*="toast" i]', '[class*="modal" i]', '[class*="popup" i]'
    ];
    for (const sel of fastSels) {
        let nodes;
        try { nodes = document.querySelectorAll(sel); } catch (_) { continue; }
        for (const el of nodes) {
            if (!isVis(el)) continue;
            // Bỏ qua khung form chứa ô nhập mã để không đọc nhầm nhãn tĩnh
            if (el.querySelector('input:not([type="hidden"])')) continue;
            const t = (el.innerText || el.textContent || '').trim();
            if (t.length >= 4) return {verifyOpen: false, text: t.slice(0, 800)};
        }
    }
    return {verifyOpen: false, text: ''};
}
"""


_LLWIN_ATOMIC_FILL_CLICK_JS = r"""
([userSels, codeSels, submitSel, verifySel, userVal, codeVal, preserve, manual]) => {
    const isVis = (el) => {
        if (!el || !el.isConnected || el.disabled) return false;
        const st = getComputedStyle(el);
        return st.display !== 'none' && st.visibility !== 'hidden'
            && el.offsetWidth > 0 && el.offsetHeight > 0;
    };
    try {
        for (const el of document.querySelectorAll(verifySel)) {
            if (isVis(el)) return {status: 'verify_open'};
        }
    } catch (_) {}

    const findFirst = (sels, skipEl) => {
        for (const sel of (sels || [])) {
            try {
                const el = document.querySelector(sel);
                if (el && el !== skipEl && isVis(el)) return el;
            } catch (_) {}
        }
        return null;
    };

    const codeEl = findFirst(codeSels, null);
    if (!codeEl) return {status: 'fallback', reason: 'no_code_input'};
    const userEl = findFirst(userSels, codeEl);
    if (manual && !userEl) return {status: 'fallback', reason: 'no_user_input'};

    const setVal = (el, val) => {
        const proto = el.tagName === 'TEXTAREA'
            ? window.HTMLTextAreaElement.prototype
            : window.HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
        el.focus();
        setter.call(el, '');
        setter.call(el, val);
        el.dispatchEvent(new Event('input', {bubbles: true}));
        el.dispatchEvent(new Event('change', {bubbles: true}));
    };

    let preserved = false;
    if (userEl) {
        const cur = (userEl.value || '').trim();
        if (manual && cur && cur.toLowerCase() !== String(userVal).trim().toLowerCase()) {
            return {status: 'account_changed'};
        }
        preserved = !!preserve && !!cur && cur.toLowerCase() === String(userVal).trim().toLowerCase();
        if (!preserved) setVal(userEl, userVal);
    }
    setVal(codeEl, codeVal);

    const actualUser = userEl ? (userEl.value || '').trim() : '';
    const actualCode = (codeEl.value || '').trim();
    if (userEl && !preserved && actualUser !== String(userVal).trim()) {
        return {status: 'fallback', reason: 'user_mismatch'};
    }
    if (actualCode.toUpperCase() !== String(codeVal).trim().toUpperCase()) {
        return {status: 'fallback', reason: 'code_mismatch'};
    }

    let preText = '';
    try {
        const scopes = document.querySelectorAll('form, [role="dialog"], .modal, [role="alert"], [role="status"], .swal2-container');
        for (const sc of scopes) {
            preText += (sc.innerText || '') + '\n';
            if (preText.length >= 4000) break;
        }
    } catch (_) {}

    let btn = null;
    if (submitSel) {
        try {
            for (const el of document.querySelectorAll(submitSel)) {
                if (isVis(el) && el.getAttribute('aria-disabled') !== 'true') {
                    btn = el;
                    break;
                }
            }
        } catch (_) {}
    }
    if (!btn) {
        const keys = ['nhận code', 'nhan code', 'kiểm tra', 'kiem tra', 'nhận ngay', 'nhan ngay', 'áp dụng', 'submit'];
        for (const el of document.querySelectorAll('button, [role="button"], input[type="submit"]')) {
            if (!isVis(el) || el.getAttribute('aria-disabled') === 'true') continue;
            const txt = (el.innerText || el.textContent || el.value || '').trim().toLowerCase();
            if (keys.some((k) => txt.includes(k))) { btn = el; break; }
        }
    }
    if (!btn) return {status: 'fallback', reason: 'no_submit_btn'};

    btn.click();
    return {
        status: 'ok',
        actualUser,
        actualCode,
        preserved,
        preText: preText.slice(0, 4000),
    };
}
"""


async def _llwin_verification_visible(page) -> bool:
    try:
        return bool(await asyncio.wait_for(
            page.evaluate(
                """(sel) => {
                    for (const el of document.querySelectorAll(sel)) {
                        const st = getComputedStyle(el);
                        if (st.display !== 'none' && st.visibility !== 'hidden'
                            && el.offsetWidth > 0 && el.offsetHeight > 0) return true;
                    }
                    return false;
                }""",
                _LLWIN_VERIFICATION_SELECTOR,
            ),
            timeout=1.0,
        ))
    except Exception:
        return False


async def _dismiss_llwin_verification_if_stale(page) -> bool:
    """Đóng nhanh hộp GoCaptcha cũ bị sót từ lượt trước (chỉ khi không có watcher đang chạy)."""
    try:
        acted = bool(await asyncio.wait_for(
            page.evaluate(
                """(sel) => {
                    const wrap = document.querySelector(sel);
                    if (!wrap) return false;
                    const closeBtn = wrap.querySelector(
                        '[class*="close" i], button[aria-label*="close" i], button[aria-label*="đóng" i], svg, [role="button"]'
                    );
                    if (closeBtn) {
                        const clickable = closeBtn.closest('button, [role="button"], span, div') || closeBtn;
                        try { clickable.click(); } catch (_) {}
                    }
                    return true;
                }""",
                _LLWIN_VERIFICATION_SELECTOR,
            ),
            timeout=1.0,
        ))
        if acted:
            try:
                await asyncio.wait_for(page.keyboard.press("Escape"), timeout=0.6)
            except Exception:
                pass
            await asyncio.sleep(0.15)
        return not await _llwin_verification_visible(page)
    except Exception:
        return False


def _is_llwin_decisive_outcome(text: str) -> bool:
    """Phân biệt kết quả thật (kể cả 'Captcha xác thực không hợp lệ') với chữ nhắc kéo slider."""
    if not text:
        return False
    status = classify_result(text)
    if status not in (
        ResultStatus.SUCCESS_POINTS,
        ResultStatus.SUCCESS_NO_POINTS,
        ResultStatus.FAILED,
        ResultStatus.RATE_LIMITED,
        ResultStatus.ACCOUNT_LIMIT,
        ResultStatus.CAPTCHA_EXPIRED,
    ):
        return False
    # Chỉ bỏ qua nếu là câu nhắc kéo thanh trượt mà KHÔNG chứa kết luận lỗi/thành công.
    if _needs_manual_verify(text) and status != ResultStatus.CAPTCHA_EXPIRED:
        return False
    return True


async def _watch_llwin_result(
    page, domain: str, before_text: str, deadline: float, api_timer=None
) -> str:
    """Đọc kết quả LLwin cực nhẹ (ưu tiên API response tức thì + probe selector gọn, không reflow 30KB)."""
    base_grace = float(getattr(Config, "VERIFICATION_RESULT_POPUP_WAIT_SECONDS", 3.0))
    result_grace = max(
        4.5,
        min(8.0, float(getattr(Config, "LLWIN_RESULT_WAIT_SECONDS", base_grace))),
    )
    dom_sels = _get_domain_result_selectors(domain)
    result_deadline = None
    fallback_probe_after = None

    while not safe_is_closed(page) and time.monotonic() < deadline:
        # 1) Bắt ngay kết quả từ response API của chính trang (0ms, không tốn CPU DOM!)
        fut = getattr(api_timer, "text_future", None) if api_timer is not None else None
        if fut is not None and fut.done():
            try:
                api_txt = str(fut.result() or "").strip()
            except Exception:
                api_txt = ""
            if _is_llwin_decisive_outcome(api_txt):
                return api_txt

        # 2) Probe nhẹ trong 1 round-trip duy nhất (không TreeWalker, không đọc 30KB body.innerText)
        try:
            probe = await asyncio.wait_for(
                page.evaluate(_LLWIN_FAST_PROBE_JS, [_LLWIN_VERIFICATION_SELECTOR, dom_sels]),
                timeout=1.2,
            )
        except Exception:
            probe = None

        if isinstance(probe, dict) and probe.get("verifyOpen"):
            result_deadline = None
            fallback_probe_after = None
            await asyncio.sleep(0.15)
            continue

        cand = str((probe or {}).get("text") or "").strip() if isinstance(probe, dict) else ""
        if (
            cand
            and not _is_transient_captcha_text(cand)
            and not _is_stale_static_text(cand, before_text)
            and _is_llwin_decisive_outcome(cand)
        ):
            return cand

        now = time.monotonic()
        if result_deadline is None:
            result_deadline = now + result_grace
            fallback_probe_after = now + 2.0
        elif fallback_probe_after is not None and now >= fallback_probe_after:
            # Dự phòng 1 lần mỗi 1.2s bằng detect_result_text selector_only nếu toast dùng selector lạ
            fallback_probe_after = now + 1.2
            try:
                wide_txt = await asyncio.wait_for(
                    detect_result_text(page, domain=domain, before_text=before_text, selector_only=True),
                    timeout=1.2,
                )
            except Exception:
                wide_txt = ""
            if _is_llwin_decisive_outcome(wide_txt):
                return wide_txt
        if now >= result_deadline:
            break
        await asyncio.sleep(0.12)
    return ""


async def _site_popup_visible_now(page, domain: str) -> bool:
    """Probe nhanh popup kết quả; không chờ và không click."""
    profile = get_site_profile(domain) if domain else None
    selectors = list(getattr(profile, "popup_dismiss_selectors", ()) or ()) if profile else []
    texts = [
        str(t).strip().lower()
        for t in (getattr(profile, "popup_dismiss_texts", ()) or ())
        if str(t).strip()
    ] if profile else []
    try:
        return bool(await page.evaluate(
            r"""
            ([selectors, texts]) => {
                const visible = (el) => {
                    if (!el || !el.isConnected) return false;
                    const st = getComputedStyle(el);
                    const r = el.getBoundingClientRect();
                    return st.display !== 'none' && st.visibility !== 'hidden'
                        && r.width > 0 && r.height > 0;
                };
                for (const sel of selectors || []) {
                    try {
                        if ([...document.querySelectorAll(sel)].some(visible)) return true;
                    } catch (_) {}
                }
                const norm = (s) => String(s || '').trim().toLowerCase().replace(/\s+/g, ' ');
                if (texts && texts.length) {
                    const nodes = [...document.querySelectorAll('button,[role="button"],a,input[type="button"],input[type="submit"]')];
                    for (const el of nodes) {
                        if (!visible(el)) continue;
                        const t = norm(el.innerText || el.textContent || el.value || el.getAttribute('aria-label'));
                        if (texts.some((x) => t === x || t.startsWith(x + ' '))) return true;
                    }
                }
                return false;
            }
            """,
            [selectors, texts],
        ))
    except Exception:
        return False


async def wait_for_pending_verification(
    domain: str, account: str | None = None, timeout_seconds: float | None = None
) -> bool:
    """Chờ watcher của tab/account hoàn tất mà không huỷ watcher khi timeout.

    Dùng ở domain worker để không lấy code kế tiếp trong lúc người
    dùng đang xử lý Cloudflare/captcha trên đúng tab hiện tại.
    """
    pool = _tab_pool
    if pool is None:
        return True
    try:
        page = bot_state.account_pages.get(f"{domain}|{account}") if domain == "llwincode.com" else None
        if page is None:
            entry = pool._account_tabs.get(domain, {}).get(str(account)) if account else None
            if entry is None:
                entries = pool._domains.get(domain, [])
                entry = entries[0] if len(entries) == 1 else None
            page = entry["page"] if entry else None
        task = _PENDING_VERIFY_TASKS.get(id(page))
        if task is None or task.done():
            return True
        wait_s = float(
            timeout_seconds
            if timeout_seconds is not None
            else getattr(Config, "PENDING_VERIFY_WORKER_WAIT_SECONDS", 210.0)
        )
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=max(1.0, wait_s))
            return True
        except asyncio.TimeoutError:
            return False
    except Exception as exc:
        logger.debug(f"⚠️ [{domain}|{account}] wait pending verification lỗi: {exc}")
        return False


def _llwin_auto_slider_enabled() -> bool:
    """Tự kéo slider LLWIN: bật mặc định; tắt bằng LLWIN_AUTO_SLIDER=False hoặc LLWIN_MANUAL_SLIDER_MODE=True."""
    return bool(getattr(Config, "LLWIN_AUTO_SLIDER", True)) and not bool(
        getattr(Config, "LLWIN_MANUAL_SLIDER_MODE", False)
    )


async def _try_auto_llwin_slider(page, tag: str = "") -> bool:
    """Gọi bộ giải slider GoCaptcha (llwin_slider.py) cho tab LLWIN đang hiện xác minh.

    Trả True khi hộp slider đã biến mất sau lượt kéo. Mọi lỗi/timeout đều trả False
    để watcher giữ nguyên đường kéo tay cũ — không bao giờ làm hỏng luồng gửi mã.
    """
    if page is None or safe_is_closed(page) or not _llwin_auto_slider_enabled():
        return False
    try:
        from llwin_slider import solve_llwin_slider
    except Exception as exc:  # thiếu file llwin_slider.py / cv2 / numpy
        logger.warning(f"⚠️ {tag} không nạp được bộ giải slider LLWIN: {type(exc).__name__}: {exc}")
        return False

    async def _manual_needed() -> None:
        await _show_manual_verification_page(page, "llwincode.com", tag)

    attempts = max(1, int(getattr(Config, "LLWIN_SLIDER_ATTEMPTS", 2)))
    total_s = max(5.0, float(getattr(Config, "LLWIN_SLIDER_TOTAL_TIMEOUT", 25.0)))
    started = time.monotonic()
    try:
        solved = await asyncio.wait_for(
            solve_llwin_slider(
                page, max_attempts=attempts, debug_dir=None, on_manual_required=_manual_needed,
            ),
            timeout=total_s,
        )
    except asyncio.TimeoutError:
        logger.warning(f"⌛ {tag} tự kéo slider LLWIN quá {total_s:.0f}s — chuyển sang kéo tay")
        return False
    except Exception as exc:
        logger.warning(f"⚠️ {tag} tự kéo slider LLWIN lỗi ({type(exc).__name__}): {exc}")
        return False
    elapsed = time.monotonic() - started
    if solved:
        logger.info(f"🤖 {tag} đã tự kéo slider LLWIN ({elapsed:.1f}s)")
    else:
        logger.warning(f"⚠️ {tag} tự kéo slider LLWIN chưa được ({elapsed:.1f}s) — chuyển sang kéo tay")
    return bool(solved)


def arm_verification_watcher(
    page, domain: str = "", code: str = "", user: str = "",
    target_url: str = "", key: str = "", systems: dict | None = None,
    *, before_text: str = "",
) -> None:
    """Giữ tab cho xác minh thủ công rồi cleanup đúng site.

    Điểm quan trọng:
    - đưa đúng tab Edge ra foreground để người dùng nhìn thấy challenge;
    - KHÔNG reload chỉ vì nút Xác thực chưa xuất hiện trong vài giây;
    - captcha ảnh được để nguyên cho người dùng nhập thủ công;
    - task còn trong _PENDING_VERIFY_TASKS tới khi cleanup xong, nên TabPool
      không thể cấp page cho code kế tiếp.
    """
    if page is None or safe_is_closed(page):
        return
    task_key = id(page)
    old = _PENDING_VERIFY_TASKS.get(task_key)
    if old is not None and not old.done():
        return

    async def _run():
        tag = f"[Verify-Watch|{domain}|{user}|{code}]"
        profile = get_site_profile(domain) if domain else None
        cleanup_url = target_url or (getattr(profile, "origin", "") if profile else "")
        cleanup_key = key or f"{domain}|{user}"
        result_key = _verification_result_key(domain, user, code)
        llwin = domain == "llwincode.com"
        # Listener riêng cho watcher: listener của submit ban đầu đã bị detach
        # khi hàm trả PENDING_VERIFICATION. Endpoint profile là request do chính
        # trang phát sau khi người dùng/bot bấm Xác thực; chỉ quan sát response.
        watch_api_timer = _ApiTimer(
            page,
            getattr(profile, "public_api_endpoint", None),
            capture_any_decisive=llwin,
        )
        watch_api_timer.attach()
        watch_started = time.time()

        async def _force_reset(reason: str) -> None:
            if (
                domain in {"tangquaqq88.com", "hi88-freecode.pages.dev", "llwincode.com"}
                and cleanup_url
                and not safe_is_closed(page)
            ):
                logger.warning(f"♻️ {tag} {reason} → reload tab để xoá trạng thái xác thực/popup cũ")
                await _clean_page_after_submit(
                    page, domain, cleanup_url, cleanup_key, force_full=True
                )

        try:
            # Khong giat man hinh LLWIN khi dang tu keo slider o nen; chi dua tab len neu tu keo that bai
            if not (llwin and _llwin_auto_slider_enabled()):
                await _show_manual_verification_page(page, domain, tag)
            watch_s = max(30.0, float(getattr(Config, "PENDING_VERIFY_WATCH_SECONDS", 180.0)))
            deadline = time.monotonic() + watch_s
            image_notice_logged = False
            progressed = False
            result_text = ""

            if llwin:
                if not await _try_auto_llwin_slider(page, tag):
                    await _show_manual_verification_page(page, domain, tag)
                    logger.warning("🖐️ %s Hãy kéo thanh trượt trên tab LLWIN để xác minh", tag)
                result_text = await _watch_llwin_result(
                    page, domain, before_text, deadline, api_timer=watch_api_timer
                )
                if not result_text:
                    message = "LLWIN chưa trả kết quả của mã sau bước xác minh"
                    logger.warning("⌛ %s %s — cần kiểm tra lượt này", tag, message)
                    _PENDING_VERIFY_RESULTS[result_key] = {
                        "status": "REVIEW_REQUIRED", "success": False, "message": message,
                    }
                    if systems is not None:
                        _append_code_history_safe(
                            event_type="FINAL_RESULT", code=code, target_url=cleanup_url,
                            account=user, status="REVIEW_REQUIRED", message=message,
                        )
                    await _force_reset("LLWIN verification unresolved")
                    return
                progressed = True

            while not progressed and not safe_is_closed(page) and time.monotonic() < deadline:
                # Nếu người dùng đã tự bấm xác thực và popup kết quả xuất hiện,
                # không đụng challenge nữa; chuyển thẳng sang cleanup.
                if await _site_popup_visible_now(page, domain):
                    progressed = True
                    break

                try:
                    body = await page.evaluate(
                        "() => ((document.querySelector('[role=dialog],.modal,[role=alertdialog],main,#app,body')"
                        " || document.body).innerText || '').slice(0, 1600)"
                    )
                except Exception:
                    body = ""

                # Nếu reCAPTCHA/Turnstile đã có token (ví dụ checkbox đã
                # hiện dấu ✓), bấm ngay nút Xác thực của site. Chỉ quan sát
                # token do challenge tạo ra; bot không giải/bypass CAPTCHA.
                if await _verification_token_present(page):
                    watch_api_timer.mark_click()
                    if await _wait_and_click_verify_button(
                        page,
                        timeout_seconds=float(
                            getattr(Config, "VERIFY_BUTTON_POST_SOLVE_WAIT_SECONDS", 4.0)
                        ),
                    ):
                        logger.info(f"✅ {tag} reCAPTCHA/Turnstile đã xong → đã bấm Xác thực")
                        progressed = True
                        break

                # Captcha ảnh riêng không có token: giữ nguyên cho người dùng
                # nhập thủ công. Không reload/auto-solve. Sau khi trang chuyển
                # sang reCAPTCHA/Turnstile và token xuất hiện, nhánh trên sẽ
                # tự bấm Xác thực.
                if _manual_image_captcha_text(body):
                    if not image_notice_logged:
                        logger.warning(
                            f"🖐️ {tag} đang chờ captcha ảnh thủ công — giữ nguyên tab, không reload"
                        )
                        image_notice_logged = True
                    await asyncio.sleep(0.20)
                    continue

                # Turnstile/reCAPTCHA: nếu widget biến mất sau khi verify hoặc
                # site báo trạng thái solved, thử bấm Xác thực.
                if await _turnstile_solved(page):
                    watch_api_timer.mark_click()
                    if await _wait_and_click_verify_button(
                        page,
                        timeout_seconds=float(
                            getattr(Config, "VERIFY_BUTTON_POST_SOLVE_WAIT_SECONDS", 4.0)
                        ),
                    ):
                        logger.info(f"✅ {tag} xác minh đã xong → tiếp tục bước kết quả")
                        progressed = True
                        break

                await asyncio.sleep(0.20)

            if not progressed:
                logger.warning(
                    f"⌛ {tag} vẫn chờ xác minh sau {watch_s:.0f}s — reset tab để tránh kẹt vô hạn"
                )
                await _force_reset("manual verification timeout")
                return

            # Sau manual verify, lấy KẾT QUẢ THẬT trước khi cleanup. Ưu tiên
            # response API do chính trang phát; song song đọc popup/DOM. Nhờ vậy
            # QQ88/HI88 có thể trả SUCCESS/FAILED về domain worker để xoay account.
            result_wait_s = max(0.5, float(getattr(Config, "VERIFICATION_RESULT_POPUP_WAIT_SECONDS", 3.0)))
            result_deadline = time.monotonic() + result_wait_s
            while not result_text and not safe_is_closed(page) and time.monotonic() < result_deadline:
                fut = watch_api_timer.text_future
                if fut is not None and fut.done():
                    try:
                        candidate = str(fut.result() or "").strip()
                    except Exception:
                        candidate = ""
                    if _is_decisive_result(candidate):
                        result_text = candidate
                        break
                try:
                    candidate = await detect_result_text(page, domain=domain)
                except Exception:
                    candidate = ""
                if _is_decisive_result(candidate):
                    result_text = candidate
                    break
                await asyncio.sleep(0.10)

            if not result_text:
                try:
                    body = await page.evaluate(
                        "() => ((document.querySelector('[role=dialog],.modal,main,#app,body')"
                        " || document.body).innerText || '').slice(0, 900)"
                    )
                except Exception:
                    body = ""
                # Chỉ dùng body nếu classifier thấy đây là outcome business rõ ràng;
                # text kiểu 'Hoàn tất captcha' không được biến thành FAILED giả.
                if _is_decisive_result(body):
                    result_text = str(body).strip()

            status = classify_result(result_text)
            elapsed = max(0.0, time.time() - watch_started)
            logger.info(
                f"📋 {tag} outcome sau xác minh: status={status.value} text={str(result_text).strip()[:200]!r}"
            )

            result_payload = {
                "status": status.value,
                "success": status in (ResultStatus.SUCCESS_POINTS, ResultStatus.SUCCESS_NO_POINTS),
                "has_points": status == ResultStatus.SUCCESS_POINTS,
                "message": str(result_text or "No popup")[:200],
            }
            if systems is not None:
                try:
                    outcome = await record_outcome(
                        status=status, page=page, user=user, code=code,
                        target_url=cleanup_url or target_url, domain=domain, key=cleanup_key,
                        elapsed=elapsed, result_text=result_text, systems=systems,
                        callbacks={"append_history": _append_code_history_safe},
                    )
                    result_payload.update(dict(outcome.result))
                    result_payload["status"] = status.value
                except Exception as outcome_exc:
                    logger.warning(f"⚠️ {tag} ghi outcome sau verify lỗi: {outcome_exc}")
            _PENDING_VERIFY_RESULTS[result_key] = result_payload

            if domain in {"tangquaqq88.com", "hi88-freecode.pages.dev"} and cleanup_url:
                await _cleanup_after_verification_watcher(
                    page, domain, cleanup_url, cleanup_key, tag
                )
            elif llwin and cleanup_url:
                await _clean_page_after_submit(page, domain, cleanup_url, cleanup_key)
            else:
                await _close_unwanted_popups(page)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"⚠️ {tag} watcher lỗi: {exc}")
            try:
                await _force_reset("watcher exception")
            except Exception as reset_exc:
                logger.debug(f"⚠️ {tag} force-reset sau watcher lỗi cũng thất bại: {reset_exc}")
        finally:
            try:
                watch_api_timer.detach()
            except Exception:
                pass
            if _PENDING_VERIFY_TASKS.get(task_key) is asyncio.current_task():
                _PENDING_VERIFY_TASKS.pop(task_key, None)
            try:
                if _tab_pool is not None:
                    _tab_pool._notify_available(domain)
            except Exception:
                pass

    _PENDING_VERIFY_TASKS[task_key] = asyncio.create_task(_run())


async def click_verification_button_if_present(page, domain: str = "") -> bool:
    if domain not in {"tangquaqq88.com", "hi88-freecode.pages.dev"}:
        logger.debug(f"ℹ️ [{domain or 'unknown'}] Bỏ qua nút Xác thực: domain không yêu cầu")
        return False
    try:
        wait_seconds = min(
            8.0,
            max(1.0, float(getattr(Config, "VERIFICATION_BUTTON_WAIT_SECONDS", 1.5))),
        )
        # The challenge/modal is created asynchronously after the site's
        # primary submit button is clicked. Do not return on the first DOM
        # snapshot: that race was why QQ88/HI88 could show a visible "Xác
        # thực" button while the bot had already abandoned the click path.
        try:
            hint = await page.wait_for_function(
                """
                () => {
                    const challenge = document.querySelector(
                        '.cf-turnstile, [data-sitekey], iframe[src*="turnstile"], '
                        + 'iframe[src*="challenges.cloudflare.com"], iframe[src*="recaptcha"]'
                    );
                    if (challenge) return true;
                    return [...document.querySelectorAll('button,[role="button"]')].some((el) => {
                        const text = (el.innerText || el.textContent || '').trim().toLowerCase();
                        return /^(xác thực|xac thuc|verify)$/.test(text);
                    });
                }
                """,
                timeout=wait_seconds * 1000.0,
                polling=100,
            )
            try:
                await hint.dispose()
            except Exception:
                pass
        except Exception:
            return False

        # QUAN TRỌNG: chỉ bấm "Xác thực" khi Turnstile đã xong. Bấm sớm khiến site
        # trả "Hoàn tất xác minh bên dưới rồi bấm Xác thực" và bot bỏ cuộc,
        # trong khi widget chạy xong sau đó (modal "Thành công!" nằm chờ).
        solve_wait = float(getattr(Config, "TURNSTILE_SOLVE_WAIT_SECONDS", 1.5))
        if not await _wait_turnstile_solved(page, solve_wait):
            logger.debug(f"ℹ️ [{domain}] Turnstile chưa xong sau {solve_wait:.1f}s — chưa bấm Xác thực")
            return False

        # HI88 renders a regular React button in the modal. Prefer a real
        # Playwright click for this path so React receives the trusted click
        # event; the old evaluate-only path could be ignored by the site's
        # event delegation even when the button was visibly present. Do not
        # click merely because the button appeared: QQ88/HI88 can render it
        # while Turnstile is still loading.
        try:
            verify_button = page.locator("button").filter(has_text="Xác thực").last
            ready = await page.evaluate(
                """
                () => {
                    const visible = (el) => {
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        const s = getComputedStyle(el);
                        return r.width > 0 && r.height > 0
                            && s.display !== 'none' && s.visibility !== 'hidden';
                    };
                    const scopes = [...document.querySelectorAll(
                        '[role="dialog"], [role="alertdialog"], .modal, '
                        '[class*="modal" i], [class*="dialog" i], '
                        '[class*="captcha" i], [class*="turnstile" i]'
                    )].filter(visible);
                    const challengeText = scopes
                        .map((el) => el.innerText || el.textContent || '').join(' ')
                        .toLowerCase();
                    const loading = /đang (xác minh|kiểm tra|tải)|dang (xac minh|kiem tra|tai)|verifying|checking|loading/.test(challengeText);
                    const button = [...document.querySelectorAll(
                        'button, [role="button"], input[type="button"], input[type="submit"], '
                        '[tabindex="0"], img[alt*="xác thực" i], img[alt*="xac thuc" i], '
                        'img[alt*="verify" i]'
                    )].find((el) => {
                        const label = (el.innerText || el.textContent || el.value || el.alt || '')
                            .trim().toLowerCase();
                        return /^(xác thực|xac thuc|verify)$/.test(label)
                            && visible(el) && !el.disabled;
                    });
                    return Boolean(button && !loading);
                }
                """
            )
            if ready and await verify_button.count() and await verify_button.is_visible() and await verify_button.is_enabled():
                await verify_button.click(timeout=1500, no_wait_after=True)
                passed = await _wait_for_cloudflare_passed_and_cleanup(page, domain=domain)
                logger.info(
                    f"✅ [Browser|{domain}] Playwright đã click nút Xác thực; "
                    f"Cloudflare={'passed' if passed else 'đã click/chờ kết quả'}"
                )
                # Token Turnstile có thể bị site consume ngay sau click. Khi đó
                # _wait_for_cloudflare_passed... không còn nhìn thấy token dù
                # click là hợp lệ. Để result detector tiếp tục thay vì quay về
                # PENDING_VERIFICATION.
                return True
        except Exception as exc:
            logger.debug(f"⚠️ [{domain}] Playwright click Xác thực chưa thành công: {exc}")

        clicked = bool(await page.evaluate(
            """async function (waitSeconds) {
                var deadline = Date.now() + (waitSeconds * 1000);
                var verifyTexts = ['x\\u00e1c th\\u1ef1c', 'xac thuc', 'verify'];

                function isVisible(el) {
                    if (!el) return false;
                    var rect = el.getBoundingClientRect();
                    var style = window.getComputedStyle(el);
                    return rect.width > 0 && rect.height > 0
                        && style.display !== 'none'
                        && style.visibility !== 'hidden';
                }

                function cloudLoading() {
                    var scopes = document.querySelectorAll(
                        '[role="dialog"], [role="alertdialog"], .modal, ' +
                        '[class*="modal" i], [class*="dialog" i], ' +
                        '[class*="captcha" i], [class*="turnstile" i]'
                    );
                    var text = '';
                    for (var i = 0; i < scopes.length; i++) {
                        if (!isVisible(scopes[i])) continue;
                        text += ' ' + (scopes[i].innerText || scopes[i].textContent || '');
                    }
                    if (/thành công|success|verified|verification complete/i.test(text)) {
                        return false;
                    }
                    return /đang (xác minh|kiểm tra|tải)|verifying|checking|loading/i.test(text);
                }

                while (Date.now() < deadline) {
                    var buttons = document.querySelectorAll(
                        'button, [role="button"], input[type="button"], input[type="submit"], '
                        + '[tabindex="0"], img[alt*="xác thực" i], img[alt*="xac thuc" i], '
                        + 'img[alt*="verify" i]'
                    );
                    for (var j = 0; j < buttons.length; j++) {
                        var el = buttons[j];
                        var label = (el.innerText || el.textContent || el.value || el.alt || '').trim().toLowerCase();
                        if (verifyTexts.indexOf(label) === -1) continue;
                        if (!isVisible(el) || el.disabled || cloudLoading()) continue;
                        var target = el.closest('button,[role="button"],a,[tabindex="0"]') || el;
                        target.click();
                        return true;
                    }
                    await new Promise(function (resolve) { setTimeout(resolve, 100); });
                }
                return false;
            }""",
            wait_seconds,
        ))
        if not clicked:
            logger.debug(f"ℹ️ [{domain}] Không thấy nút Xác thực trong {wait_seconds}s")
            return False
        passed = await _wait_for_cloudflare_passed_and_cleanup(page, domain=domain)
        logger.info(
            f"✅ [Browser|{domain}] JavaScript đã click nút Xác thực; "
            f"Cloudflare={'passed' if passed else 'đã click/chờ kết quả'}"
        )
        return True
    except Exception as exc:
        logger.warning(f"⚠️ [{domain}] verification button check lỗi: {exc}")
        return False


def _env_domain_set(name: str, default: str) -> frozenset:
    return frozenset(d.strip() for d in str(os.getenv(name, default)).split(",") if d.strip())


# Giảm animation/transition cho trang nặng. Dùng 1ms (không phải 0s) để các
# sự kiện animationend/transitionend vẫn bắn, popup không bị kẹt khi unmount.
_REDUCE_MOTION_DOMAINS = _env_domain_set("REDUCE_MOTION_DOMAINS", "xx88code.com")
# Không gọi bring_to_front cho domain trong danh sách (thử nghiệm, mặc định tắt).
_SKIP_FRONT_DOMAINS = _env_domain_set("SKIP_BRING_TO_FRONT_DOMAINS", "")

_REDUCE_MOTION_JS = """
(() => {
    if (window.top !== window) return;
    const apply = () => {
        if (document.getElementById('__bot_reduce_motion')) return;
        const st = document.createElement('style');
        st.id = '__bot_reduce_motion';
        st.textContent = '*,*::before,*::after{animation-duration:1ms !important;'
            + 'animation-delay:0s !important;animation-iteration-count:1 !important;'
            + 'transition-duration:1ms !important;transition-delay:0s !important;'
            + 'scroll-behavior:auto !important;}';
        (document.head || document.documentElement).appendChild(st);
    };
    apply();
    document.addEventListener('DOMContentLoaded', apply);
})();
"""


async def _apply_reduce_motion(page, domain: str) -> None:
    if domain not in _REDUCE_MOTION_DOMAINS:
        return
    try:
        await page.add_init_script(_REDUCE_MOTION_JS)
        await page.evaluate(_REDUCE_MOTION_JS)
    except Exception as exc:
        logger.debug(f"⚠️ [{domain}] reduce-motion lỗi: {exc}")


_DEFAULT_JS_CLICK_DOMAINS = (
    "xx88code.com,livemm88.net,gg88live.tv,rr88live02.com,"
    "llwincode.com,getcodexx8bonus.pages.dev,codecm88.com"
)
_JS_CLICK_DOMAINS = frozenset(
    d.strip() for d in str(os.getenv("JS_CLICK_DOMAINS", _DEFAULT_JS_CLICK_DOMAINS)).split(",") if d.strip()
)
# Dọn popup/làm sạch form (hoặc reload XX88) chạy nền sau khi đã có kết quả,
# giải phóng ngay khóa submit/domain cho tab khác chạy song song. Lượt kế tiếp
# trên đúng tab này vẫn await clean_task trước khi điền form.
_DEFAULT_DEFER_CLEAN_DOMAINS = (
    "xx88code.com,livemm88.net,gg88live.tv,rr88live02.com,"
    "llwincode.com,v79code.com,e39code.com,b33code.net,"
    "getcodexx8bonus.pages.dev,codecm88.com"
)
_DEFER_CLEAN_DOMAINS = frozenset(
    d.strip() for d in str(
        os.getenv("DEFER_CLEAN_DOMAINS") or _DEFAULT_DEFER_CLEAN_DOMAINS
    ).split(",") if d.strip()
)

# QQ88 strict two-tab synchronization.  Each worker may independently acquire
# and fill its own tab, but neither is allowed to click the primary submit
# button until every expected participant for the same code is READY.
_QQ88_SYNC_GROUPS: dict[tuple[str, str], dict] = {}
_QQ88_SYNC_REACHED: set = set()  # (code, user) đã tới barrier
_QQ88_SYNC_LOCK: asyncio.Lock | None = None


def _qq88_sync_lock() -> asyncio.Lock:
    global _QQ88_SYNC_LOCK
    if _QQ88_SYNC_LOCK is None:
        _QQ88_SYNC_LOCK = asyncio.Lock()
    return _QQ88_SYNC_LOCK


async def _submit_button_ready(page, domain: str) -> bool:
    profile = get_site_profile(domain)
    domain_sel = profile.submit_selector if profile else None
    try:
        return bool(await page.evaluate(
            """
            (sel) => {
                const visible = (el) => {
                    if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
                    const r = el.getBoundingClientRect();
                    const st = getComputedStyle(el);
                    return r.width > 0 && r.height > 0 && st.visibility !== 'hidden' && st.display !== 'none';
                };
                if (sel) {
                    for (const el of document.querySelectorAll(sel)) if (visible(el)) return true;
                }
                const keys = ['kiểm tra ngay','kiem tra ngay','kiểm tra','kiem tra','nhận code','nhan code','nhận ngay','nhan ngay','áp dụng','ap dung','đổi code','doi code','nạp code','nap code','gửi','gui','submit','apply'];
                const exclude = /xác thực|xac thuc|verify|close|cancel|đóng|hủy|huỷ/i;
                for (const el of document.querySelectorAll('button,a[role=button],div[role=button],input[type=button],input[type=submit]')) {
                    if (!visible(el)) continue;
                    const txt = (el.innerText || el.textContent || el.value || el.getAttribute('aria-label') || '').trim().toLowerCase();
                    if (!exclude.test(txt) && keys.some(k => txt.includes(k))) return true;
                }
                return false;
            }
            """,
            domain_sel,
        ))
    except Exception:
        return False


async def _wait_qq88_sync_barrier(code: str, user: str, expected: int) -> tuple[bool, float]:
    expected = max(1, int(expected or 1))
    if expected <= 1 or not bool(getattr(Config, 'QQ88_SYNC_BARRIER', True)):
        return True, 0.0
    key = ('tangquaqq88.com', str(code).strip().upper())
    now = time.monotonic()
    lock = _qq88_sync_lock()
    async with lock:
        # prune completed/stale groups from prior codes
        for old_key, group in list(_QQ88_SYNC_GROUPS.items()):
            if group.get('done') or now - float(group.get('created', now)) > 30.0:
                _QQ88_SYNC_GROUPS.pop(old_key, None)
        group = _QQ88_SYNC_GROUPS.get(key)
        if group is not None and group.get('cancelled') and group.get('cancelled_by') == str(user):
            # Group hủy do chính worker này thoát sớm ở lượt trước -> lượt retry bắt đầu mới.
            _QQ88_SYNC_GROUPS.pop(key, None)
            group = None
        _QQ88_SYNC_REACHED.add((key[1], str(user)))
        if group is None:
            group = {
                'expected': expected, 'ready': {}, 'event': asyncio.Event(),
                'created': now, 'cancelled': False, 'clicks': {}, 'done': False,
            }
            _QQ88_SYNC_GROUPS[key] = group
        else:
            group['expected'] = max(int(group.get('expected', 1)), expected)
        group['ready'][str(user)] = time.perf_counter()
        if len(group['ready']) >= int(group['expected']) and not group.get('cancelled'):
            logger.info(
                '🟢 [QQ88-SYNC] %s | %s tab READY → mở barrier submit',
                code, group['expected'],
            )
            group['release_perf'] = time.perf_counter()
            group['event'].set()
        event = group['event']
    started = time.perf_counter()
    try:
        await asyncio.wait_for(
            event.wait(),
            timeout=float(getattr(Config, 'QQ88_SYNC_BARRIER_TIMEOUT_SECONDS', 5.0)),
        )
    except asyncio.TimeoutError:
        async with lock:
            group['cancelled'] = True
            group['event'].set()
        logger.warning(
            '⚠️ [QQ88-SYNC] %s chưa đủ %s tab READY — hủy batch trước submit',
            code, expected,
        )
    # v4.4: đọc cờ trên chính object group đã giữ (không tra lại dict), để cả
    # hai bên cùng thấy 'cancelled'. Group bị hủy được gỡ ngay để lượt retry
    # của cùng code tạo group mới thay vì dính lại trạng thái hủy cũ.
    async with lock:
        cancelled = bool(group.get('cancelled'))
        if cancelled and _QQ88_SYNC_GROUPS.get(key) is group:
            _QQ88_SYNC_GROUPS.pop(key, None)
    return (not cancelled), (time.perf_counter() - started) * 1000.0


def _qq88_sync_leave(code: str, user: str, expected: int) -> None:
    """v4.4: worker thoát mà chưa tới barrier (không lấy được tab, lỗi điền
    form...) -> hủy cả cặp ngay, bên kia không phải chờ hết timeout."""
    expected = int(expected or 1)
    if expected <= 1 or not bool(getattr(Config, 'QQ88_SYNC_BARRIER', True)):
        return
    key = ('tangquaqq88.com', str(code).strip().upper())
    reached = (key[1], str(user))
    if reached in _QQ88_SYNC_REACHED:
        _QQ88_SYNC_REACHED.discard(reached)  # đã tới barrier: không có gì để hủy
        return
    group = _QQ88_SYNC_GROUPS.get(key)
    if group is None:
        group = {
            'expected': expected, 'ready': {}, 'event': asyncio.Event(),
            'created': time.monotonic(), 'cancelled': False, 'clicks': {}, 'done': False,
        }
        _QQ88_SYNC_GROUPS[key] = group
    if group.get('done') or group.get('cancelled'):
        return
    group['cancelled'] = True
    group['cancelled_by'] = str(user)
    group['event'].set()
    logger.warning(
        '⚠️ [QQ88-SYNC] %s | %s không tới được barrier — hủy cả cặp trước submit',
        code, user,
    )


async def _note_qq88_sync_click(code: str, user: str) -> float | None:
    key = ('tangquaqq88.com', str(code).strip().upper())
    lock = _qq88_sync_lock()
    async with lock:
        group = _QQ88_SYNC_GROUPS.get(key)
        if group is None:
            return None
        group['clicks'][str(user)] = time.perf_counter()
        expected = int(group.get('expected', 1))
        if len(group['clicks']) >= expected:
            values = list(group['clicks'].values())
            skew_ms = (max(values) - min(values)) * 1000.0 if len(values) > 1 else 0.0
            group['done'] = True
            logger.info(
                '⚡ [QQ88-SYNC] %s submit phát song song | click_skew=%.2fms',
                code, skew_ms,
            )
            return skew_ms
    return None


async def click_submit_fast(page, domain: str = "") -> bool:
    profile = get_site_profile(domain)
    domain_sel = profile.submit_selector if profile else None
    if domain_sel and domain in _JS_CLICK_DOMAINS:
        # Trang aquarium nặng: locator.click() chờ "stable" 2 frame + kiểm tra
        # hit-target nên chậm/đơ. Bấm thẳng bằng JS (1 round-trip); không thấy
        # nút thì rơi về đường Playwright bên dưới như cũ.
        try:
            if await page.evaluate(
                """
                (sel) => {
                    const btn = [...document.querySelectorAll(sel)].find((el) => {
                        const r = el.getBoundingClientRect();
                        return !el.disabled && el.getAttribute('aria-disabled') !== 'true'
                            && r.width > 0 && r.height > 0
                            && getComputedStyle(el).visibility !== 'hidden';
                    });
                    if (!btn) return false;
                    btn.click();
                    return true;
                }
                """,
                domain_sel,
            ):
                return True
        except Exception:
            pass
    if domain_sel:
        try:
            locator = page.locator(
                ", ".join(f"{selector.strip()}:visible" for selector in domain_sel.split(","))
            ).first
            # locator.click() already auto-waits for visibility/enabled state;
            # a separate wait_for() added one needless CDP round trip per submit.
            await locator.click(timeout=700)
            logger.debug(f"✅ Playwright-clicked domain-specific button: {domain}")
            return True
        except Exception:
            pass
        try:
            clicked = await page.evaluate(
                """
                async (sel) => {
                    const deadline = Date.now() + 300;
                    while (Date.now() < deadline) {
                        const btn = [...document.querySelectorAll(sel)].find((el) => {
                            const r = el.getBoundingClientRect();
                            return !el.disabled && el.getAttribute("aria-disabled") !== "true"
                                && r.width > 0 && r.height > 0
                                && getComputedStyle(el).visibility !== "hidden";
                        });
                        if (btn) {
                            const rect = btn.getBoundingClientRect();
                            if (rect.width > 0 && rect.height > 0) {
                                btn.click();
                                return true;
                            }
                        }
                        await new Promise(r => setTimeout(r, 50));
                    }
                    return false;
                }
                """,
                domain_sel,
            )
            if clicked:
                logger.debug(f"✅ Clicked domain-specific button: {domain}")
                return True
        except Exception:
            pass

    try:
        clicked = await page.evaluate(
            """
            () => {
                const keywords = [
                    'kiểm tra ngay', 'kiem tra ngay', 'kiểm tra', 'kiem tra',
                    'nhận code', 'nhan code', 'nhận ngay', 'nhan ngay',
                    'áp dụng', 'ap dung', 'đổi code', 'doi code',
                    'nạp code', 'nap code', 'gửi', 'gui', 'submit', 'apply'
                ];
                const EXCLUDE = /menu|nav|home|close|cancel|toggle|hamburger|back|trở về|huỷ|hủy|đóng|xác thực|xac thuc|verify|check/i;
                const els = [...document.querySelectorAll(
                    'button, a[role="button"], div[role="button"], span[role="button"], input[type="button"], input[type="submit"]'
                )];
                for (const kw of keywords) {
                    for (const el of els) {
                        if (el.disabled) continue;
                        const aria = (el.getAttribute('aria-label') || '').toLowerCase();
                        const img = el.querySelector('img[alt]');
                        const imgAlt = img ? (img.getAttribute('alt') || '').toLowerCase() : '';
                        const txt = (el.innerText || el.textContent || el.value || '').toLowerCase().trim();
                        if (EXCLUDE.test(aria + txt)) continue;
                        if ([txt, aria, imgAlt].some(s => s && s.includes(kw))) {
                            const rect = el.getBoundingClientRect();
                            if (rect.width > 0 && rect.height > 0) {
                                el.click();
                                return true;
                            }
                        }
                    }
                }
                return false;
            }
            """
        )
        if clicked:
            return True
    except Exception:
        pass

    generic_selectors = [
        "button[type='submit']", "input[type='submit']", ".btn-submit",
        ".apply-btn", ".submit-btn", "[class*='submit' i]", "[class*='apply' i]",
    ]
    for sel in generic_selectors:
        try:
            el = await page.query_selector(sel)
            if el and await safe_is_visible(el):
                await page.evaluate("el => el.click()", el)
                return True
        except Exception:
            pass

    return False


# ============================================================
# RESULT DETECTION
# ============================================================
def _filter_nextjs_noise(text: str) -> str:
    if not text:
        return ""
    noise_markers = [
        "__next_f", "__NEXT", "self.__next", 'push([1,"', '"stylesheet"',
        '"link"', "webpack", "hydrat", '"rel":', '"href":', ':[[[\"$\"',
    ]
    t = text.strip()
    for marker in noise_markers:
        if marker in t:
            return ""
    if t.startswith(('{"', '[["', '[[["', "self.")):
        return ""
    return t


_TRANSIENT_CF_PATTERNS = [
    "captcha", "turnstile", "xác thực người dùng",
    "đang xử lý", "dang xu ly", "đang tải", "dang tai",
    "đang kiểm tra", "dang kiem tra", "checking",
    "vui lòng đợi", "vui long doi", "please wait",
    "processing", "verifying", "đang xác thực", "dang xac thuc",
    # Static HI88 page copy, not a submit response. Without filtering it,
    # the domain selector can return this text immediately after the form
    # submit and classify the attempt as AMBIGUOUS before the real result.
    "theo dõi nhận code", "theo doi nhan code",
    "hybridv5", "nghỉ đào", "nghi dao", "mất kết nối python", "tm-bridge",
]


def _is_transient_captcha_text(text: str) -> bool:
    if not text:
        return False
    low = text.strip().lower()
    if classify_result(text) == ResultStatus.CAPTCHA_EXPIRED:
        return False
    if any(p in low for p in _TRANSIENT_CF_PATTERNS):
        return True
    BUTTON_ONLY_WORDS = {"hủy", "huy", "xác thực", "xac thuc", "đóng", "dong", "cancel", "verify", "ok", "close"}
    tokens = [t.strip() for t in _re.split(r"[\n/|,]+", low) if t.strip()]
    if tokens and len(low) <= 40 and all(t in BUTTON_ONLY_WORDS for t in tokens):
        return True
    return False




_DETECT_RESULT_JS = r"""
(args) => {
    const { orderedSelectors, combinedSelectors, includeGlobal } = args;
    const readSelector = (sel) => {
        try {
            const els = document.querySelectorAll(sel);
            const texts = [];
            for (const el of els) {
                if (!el.getClientRects().length) continue;
                if (el.closest && el.closest('[data-bot-hud]')) continue;
                const t = (el.innerText || el.textContent || '').trim();
                if (t) texts.push(t);
            }
            return texts.join(' ');
        } catch (e) {
            return '';
        }
    };
    const ordered = orderedSelectors.map(readSelector);
    const combinedParts = [];
    if (includeGlobal) {
        for (const sel of combinedSelectors) {
            const t = readSelector(sel);
            if (t) combinedParts.push(t);
        }
    }
    if (!includeGlobal) {
        return {ordered, combinedText: '', keywordText: '', bodyText: ''};
    }
    const keywords = [
        'thành công', 'thanh cong', 'thất bại', 'that bai', 'sai', 'lỗi', 'loi',
        'đã sử dụng', 'da su dung', 'success', 'failed', 'error', 'invalid', 'used',
        'không hợp lệ', 'khong hop le', 'hết hạn', 'het han', 'không đúng', 'không tồn tại',
    ];
    const noisePatterns = ['__next_f', '__NEXT', 'self.__next', 'push([', 'webpack'];
    let keywordText = '';
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, null, false);
    let node;
    while (node = walker.nextNode()) {
        const parent = node.parentElement;
        if (!parent || ['SCRIPT', 'STYLE', 'NOSCRIPT'].includes(parent.tagName)) continue;
        if (parent.closest && parent.closest('[data-bot-hud]')) continue;
        const txt = (node.textContent || '').trim();
        if (txt.length < 3 || noisePatterns.some(p => txt.includes(p))) continue;
        if (keywords.some(k => txt.toLowerCase().includes(k))) {
            keywordText = txt;
            break;
        }
    }
    return {
        ordered,
        combinedText: combinedParts.join(' '),
        keywordText,
        bodyText: (document.body.innerText || '').slice(0, 30000),
    };
}
"""


_WS_RE = _re.compile(r"\s+")


_PRIORITY_RESULT_SELECTORS = [
    ".swal2-container", ".swal2-popup", "[role='alertdialog']",
    "#toast-container", ".iziToast-wrapper", ".notyf", ".p-toast",
    ".p-toast-message-content", "[class*='snackbar' i]",
    ".swal2-html-container", ".swal2-title", ".swal2-popup",
    "div[class*='popup'] p", "div[class*='modal'] p", "div[class*='dialog'] p",
    "div[class*='alert'] p", "div[class*='notice'] p", "div[class*='message'] p",
    ".text-red-600", ".text-green-600", ".text-yellow-600",
    ".text-red-500", ".text-green-500", "p.mt-1.text-sm",
    "div[class*='rounded-2xl'] p", "div[class*='rounded-xl'] p", "div[class*='rounded-lg'] p",
    "[role='alert']", "[role='status']", "[role='dialog']",
    "div[style*='position: fixed'] p", "div[style*='position:fixed'] p",
    "[data-sonner-toast] [data-description]", "[data-sonner-toast]",
    ".Toastify__toast-body", ".ant-message-notice-content", ".ant-notification-notice-message",
    "[data-toast]", "[data-radix-toast-viewport] *", "[aria-live]", "output",
    ".van-toast", ".van-dialog", ".el-message", ".el-notification", ".ant-message",
    ".toast", ".modal", "[class*='message']", "[class*='result']",
    "[class*='success']", "[class*='error']",
]

_RESULT_WAIT_JS = r"""
([domSel, genSel, beforeRaw, transient, fastMs, startMs, keywords, abortToken, ignoredLabels, manualSelector]) => {
    if (abortToken && window.__botWaitAbort && window.__botWaitAbort[abortToken]) return '__ABORTED__';
    if (manualSelector && [...document.querySelectorAll(manualSelector)].some(el =>
        el.getClientRects().length && getComputedStyle(el).visibility === 'visible'
    )) return '__MANUAL_VERIFICATION__';
    const norm = (s) => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
    const before = norm(beforeRaw);
    const buttonOnly = new Set(['hủy', 'huy', 'xác thực', 'xac thuc', 'đóng', 'dong', 'cancel', 'verify', 'ok', 'close']);
    const okText = (raw) => {
        const n = norm(raw);
        if (n.length < 5 || ignoredLabels.includes(n)) return false;
        if (before && before.includes(n)) return false;
        if (transient.some((p) => n.includes(p))) return false;
        if (n.length <= 40) {
            const toks = raw.toLowerCase().split(/[\n\/|,]+/).map((x) => x.trim()).filter(Boolean);
            if (toks.length && toks.every((x) => buttonOnly.has(x))) return false;
        }
        if (/__next_f|self\.__next|webpack|push\(\[/.test(raw)) return false;
        return true;
    };
    const scan = (sels) => {
        for (const sel of sels) {
            let els;
            try { els = document.querySelectorAll(sel); } catch (_) { continue; }
            for (const el of els) {
                if (!el.getClientRects().length) continue;
                if (el.closest && el.closest('[data-bot-hud]')) continue;
                let t = (el.innerText || el.textContent || '').trim();
                // XX88's aquarium popup exposes the result text in a sibling
                // container while the stable marker is the btn-accept image.
                if (!t && el.matches("img[src$='/images/ui-aquarium/btn-accept.png']")) {
                    let parent = el.parentElement;
                    for (let i = 0; parent && i < 5 && !t; i++, parent = parent.parentElement) {
                        t = (parent.innerText || parent.textContent || '').trim();
                    }
                }
                if (okText(t)) return t;
            }
        }
        return null;
    };
    let r = scan(domSel);
    if (r) return r;
    if (Date.now() - startMs >= fastMs) {
        // Quét rộng (innerText toàn trang) tốn layout: tối đa ~8 lần/giây.
        const nowMs = Date.now();
        if (nowMs - (window.__botLastBroad || 0) < 120) return null;
        window.__botLastBroad = nowMs;
        r = scan(genSel);
        if (r) return r;
        const beforeLines = new Set((beforeRaw || '').split('\n').map((l) => l.trim()).filter(Boolean));
        const body = (document.body && document.body.innerText) || '';
        for (const line of body.split('\n')) {
            const l = line.trim();
            if (l.length < 3 || beforeLines.has(l)) continue;
            const low = l.toLowerCase();
            if (!/^(nhập|nhap)\s+(tên\s+tài\s+khoản|ten\s+tai\s+khoan|mã\s+code|ma\s+code)\b/i.test(l) && keywords.some((k) => low.includes(k)) && okText(l)) return l;
        }
    }
    return null;
}
"""

_RESULT_KEYWORDS = (
    "thành công", "thanh cong", "thất bại", "that bai", "sai", "lỗi", "loi",
    "đã sử dụng", "da su dung", "success", "failed", "error", "invalid", "used",
    "không hợp lệ", "khong hop le", "hết hạn", "het han", "không đúng", "không tồn tại",
)


def _normalize_ws(text: str) -> str:
    return _WS_RE.sub(" ", (text or "")).strip().lower()


def _is_stale_static_text(candidate: str, before_text: str) -> bool:
    """True nếu 'candidate' đã xuất hiện y hệt trên trang TRƯỚC khi bấm
    submit (before_text chụp lúc đó). Một số site (vd tangquaqq88.com) có
    banner cảnh báo tĩnh (vd "QQ88 LINK CHÍNH THỨC...") luôn nằm sẵn trong
    DOM và tình cờ khớp 1 trong các selector chung (PRIORITY_SELECTORS) —
    nếu không lọc, banner này bị đọc nhầm thành kết quả submit ngay ở lần
    poll ĐẦU TIÊN (trước khi popup thật kịp hiện ra), khiến vòng lặp thoát
    sớm với nội dung sai (AMBIGUOUS/NO_RESULT giả) dù site chưa trả lời gì.
    So khớp theo substring sau khi chuẩn hoá khoảng trắng — nội dung kết
    quả thật (thành công/sai/hết hạn...) gần như không bao giờ trùng khớp
    y hệt với text tĩnh đã có sẵn trước đó."""
    if not candidate or not before_text:
        return False
    norm_candidate = _normalize_ws(candidate)
    if len(norm_candidate) < 3:
        return False
    return norm_candidate in _normalize_ws(before_text)


async def detect_result_text(
    page,
    domain: str = "",
    before_text: str = "",
    *,
    selector_only: bool = False,
) -> str:
    domain_selectors = _get_domain_result_selectors(domain)

    PRIORITY_SELECTORS = _PRIORITY_RESULT_SELECTORS

    result_selectors = [
        ".swal2-container", "[role='alertdialog']", "#toast-container",
        ".iziToast-wrapper", ".notyf", ".p-toast", ".p-toast-message-content",
        "[class*='snackbar' i]",
        ".text-red-600", ".text-green-600", "p.mt-1.text-sm",
        "div[class*='rounded-2xl'] p", "div[class*='rounded-xl'] p", "div[class*='rounded-lg'] p",
        "[role='dialog']", "[role='alert']", "[role='status']",
        ".modal-body", ".modal-content", ".popup-content", ".alert",
        "[class*='success']", "[class*='error']", "[class*='toast']",
        "[class*='result']", "[class*='notify']", "[class*='modal']",
        "[class*='popup']", "[class*='notification']", "div[style*='position: fixed']",
    ]

    ordered_selectors = domain_selectors + PRIORITY_SELECTORS

    try:
        data = await page.evaluate(
            _DETECT_RESULT_JS,
            {
                "orderedSelectors": domain_selectors if selector_only else ordered_selectors,
                "combinedSelectors": result_selectors,
                "includeGlobal": not selector_only,
            },
        )
    except Exception:
        data = None

    if data:
        for txt in data.get("ordered", []):
            if txt and len(txt.strip()) >= 3:
                clean = _filter_nextjs_noise(txt.strip())
                if not clean or _is_transient_captcha_text(clean):
                    continue
                if _is_stale_static_text(clean, before_text):
                    continue
                return clean

        combined = (data.get("combinedText") or "").strip()
        if len(combined) >= 3 and not _is_transient_captcha_text(combined):
            filtered = _filter_nextjs_noise(combined)
            if filtered and not _is_stale_static_text(filtered, before_text):
                return filtered

    if data:
        page_text = (data.get("keywordText") or "").strip()
        if page_text:
            clean = _filter_nextjs_noise(page_text)
            if clean and not _is_transient_captcha_text(clean) and not _is_stale_static_text(clean, before_text):
                return clean

        after_text = data.get("bodyText") or ""
        if before_text and after_text:
            before_lines = {line.strip() for line in before_text.splitlines() if line.strip()}
            new_lines = []
            for line in after_text.splitlines():
                line = line.strip()
                if not line or line in before_lines or len(line) < 3:
                    continue
                clean = _filter_nextjs_noise(line)
                if clean and not _is_transient_captcha_text(clean):
                    new_lines.append(clean)
            if new_lines:
                return " ".join(new_lines[:6])

    return ""


# ============================================================
# PAGE PERFORMANCE / STEALTH
# ============================================================
_perf_ready_pages = weakref.WeakSet()


async def _setup_page_performance(page, label: str = ""):
    try:
        if page in _perf_ready_pages:
            return
    except TypeError:
        # Some Playwright proxy objects may not support weak references.
        # In that case retain the old behavior rather than failing setup.
        pass

    STEALTH_JS = """
        () => {
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined, configurable: true });
            if (!window.chrome) { window.chrome = {}; }
            window.chrome.runtime = {};
            Object.defineProperty(navigator, 'plugins', {
                get: () => ([
                    { name: 'Chrome PDF Plugin', filename: 'internal-pdf-viewer', description: 'Portable Document Format' },
                    { name: 'Chrome PDF Viewer', filename: 'mhjfbmdgcfjbbpaeojofohoefgiehjai', description: '' },
                ]),
                configurable: true,
            });
            Object.defineProperty(navigator, 'languages', { get: () => ['vi-VN', 'vi', 'en-US', 'en'], configurable: true });
            if (window.$cdc_asdjflasutopfhvcZLmcfl_) { delete window.$cdc_asdjflasutopfhvcZLmcfl_; }
            if (window.$wdc_) { delete window.$wdc_; }
            if (navigator.permissions && navigator.permissions.query) {
                const origQuery = navigator.permissions.query;
                navigator.permissions.query = (parameters) =>
                    parameters.name === 'notifications'
                        ? Promise.resolve({ state: Notification.permission })
                        : origQuery(parameters);
            }
            Object.defineProperty(navigator, 'headless', { get: () => false, configurable: true });
            Object.defineProperty(screen, 'width', { get: () => 1920, configurable: true });
            Object.defineProperty(screen, 'height', { get: () => 1080, configurable: true });
            Object.defineProperty(screen, 'availWidth', { get: () => 1920, configurable: true });
            Object.defineProperty(screen, 'availHeight', { get: () => 1040, configurable: true });
            try {
                const getParam = WebGLRenderingContext.prototype.getParameter;
                WebGLRenderingContext.prototype.getParameter = function(parameter) {
                    if (parameter === 37445) return 'Intel Inc.';
                    if (parameter === 37446) return 'Intel Iris OpenGL Engine';
                    return getParam.call(this, parameter);
                };
                const getParam2 = WebGL2RenderingContext.prototype.getParameter;
                WebGL2RenderingContext.prototype.getParameter = function(parameter) {
                    if (parameter === 37445) return 'Intel Inc.';
                    if (parameter === 37446) return 'Intel Iris OpenGL Engine';
                    return getParam2.call(this, parameter);
                };
            } catch(e) {}
            Object.defineProperty(navigator, 'hardwareConcurrency', { get: () => 8, configurable: true });
            Object.defineProperty(navigator, 'deviceMemory', { get: () => 8, configurable: true });
            Object.defineProperty(navigator, 'connection', {
                get: () => ({ rtt: 50, downlink: 10, effectiveType: '4g', saveData: false }),
                configurable: true,
            });
        }
    """
    try:
        # Edge thật + profile thật thường không cần giả lập; giá trị giả
        # (WebGL "Intel", màn hình 1920x1080...) lệch phần cứng thật có thể
        # làm Turnstile nghi ngờ hơn. Chỉ bật khi cần A/B test.
        if getattr(Config, "STEALTH_JS_ENABLED", False):
            await page.add_init_script(STEALTH_JS)
    except Exception as e:
        logger.debug(f"⚠️ [{label}] add_init_script error: {e}")

    _BLOCK_DOMAINS = (
        "google-analytics", "googletagmanager", "doubleclick", "facebook.net",
        "fbcdn.net", "hotjar", "googlesyndication", "adsystem", "criteo",
        "taboola", "outbrain", "clarity.ms", "sentry.io", "crisp.chat", "tawk.to",
    )
    # Không abort image/font/API vì HI88 cần ảnh captcha và các site dùng
    # resource đó cho layout/submit. Chỉ chặn telemetry/quảng cáo và, nếu bật,
    # các file audio/video nền có đuôi rõ ràng. Regex-route chỉ bắt request phù
    # hợp nên không đẩy toàn bộ traffic qua Python handler.
    _BLOCK_RE = _re.compile(
        r"(?:" + "|".join(_re.escape(d) for d in _BLOCK_DOMAINS) + r")",
        _re.IGNORECASE,
    )
    _MEDIA_RE = _re.compile(
        r"\.(?:mp4|webm|m4v|mov|mp3|m4a|wav|ogg|oga|aac)(?:[?#]|$)",
        _re.IGNORECASE,
    )

    async def _abort_tracking(route):
        await route.abort()

    try:
        await page.route(_BLOCK_RE, _abort_tracking)
        if bool(getattr(Config, "EDGE_BLOCK_MEDIA_ASSETS", True)):
            await page.route(_MEDIA_RE, _abort_tracking)
    except Exception as e:
        logger.debug(f"⚠️ [{label}] Cannot setup route: {e}")

    try:
        await _apply_reduce_motion(page, _normalize_domain(page.url or ""))
    except Exception:
        pass

    try:
        _perf_ready_pages.add(page)
    except TypeError:
        pass


async def _close_unwanted_popups(page) -> dict:
    """Đóng popup/overlay không mong muốn và xác minh kết quả.

    Trả về {"closed": số nút đã click, "stuck": còn overlay hiển thị sau khi
    thử đóng hay không}. "stuck" cho phép _quick_clean_page() phát hiện popup
    cứng đầu (animation chưa xong lúc click, nút nằm ngoài các selector/từ
    khoá đã biết...) và escalate sang full reload ngay lập tức thay vì chờ
    đủ FULL_RELOAD_EVERY_N lần submit mới dọn được DOM.
    """
    try:
        result = await page.evaluate(
            """
            () => {
                const OVERLAY_SEL = [
                    '.modal', '[class*="modal" i]', '[class*="popup" i]',
                    '[class*="overlay" i]', '[class*="dialog" i]',
                    '[role="dialog"]', '[role="alertdialog"]',
                    '[class*="notification" i]', '[class*="toast" i]',
                    '[class*="alert" i]:not(.alert-success):not(.alert-info)',
                    '[class*="banner" i]', '[class*="announcement" i]',
                ];
                const isVisible = (el) => {
                    const style = window.getComputedStyle(el);
                    if (style.display === 'none' || style.visibility === 'hidden') return false;
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                };
                // Container có ô nhập là FORM của trang (.modal-code-anchor),
                // không phải popup thông báo -> không đóng và không tính là "kẹt".
                const hasInput = (el) => !!el.querySelector(
                    'input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]), textarea'
                );
                const hasOverlay = [...document.querySelectorAll(
                    '.modal, [class*="modal" i], [class*="popup" i], [role="dialog"]'
                )].some((el) => isVisible(el) && !hasInput(el));
                if (!hasOverlay) return {closed: 0, stuck: false};
                const CLOSE_KEYWORDS = ['đóng', 'close', 'x', 'cancel', 'hủy', 'dismiss', 'got it', 'ok', 'thoát'];
                const SKIP_TEXT = ['xác thực', 'xac thuc', 'submit', 'kiểm tra', 'áp dụng', 'nhận'];
                const ICON_CLOSE_PATHS = ['M6 18L18 6M6 6l12 12'];
                let count = 0;
                for (const sel of OVERLAY_SEL) {
                    const els = [...document.querySelectorAll(sel)];
                    for (const el of els) {
                        const style = window.getComputedStyle(el);
                        if (style.display === 'none' || style.visibility === 'hidden') continue;
                        const rect = el.getBoundingClientRect();
                        if (rect.width === 0 || rect.height === 0) continue;
                        if (hasInput(el)) continue;
                        const btns = [...el.querySelectorAll('button, [role="button"], a, span')];
                        for (const btn of btns) {
                            const txt = (btn.innerText || btn.textContent || btn.getAttribute('aria-label') || '').trim().toLowerCase();
                            if (SKIP_TEXT.some(s => txt.includes(s))) continue;
                            if (CLOSE_KEYWORDS.some(k => txt === k || txt.startsWith(k + ' '))) {
                                btn.click();
                                count++;
                                break;
                            }
                        }
                    }
                }
                const paths = [...document.querySelectorAll('svg path')];
                for (const p of paths) {
                    const d = (p.getAttribute('d') || '').trim();
                    if (!ICON_CLOSE_PATHS.includes(d)) continue;
                    const clickable = p.closest('button, [role="button"], a');
                    if (!clickable) continue;
                    const rect = clickable.getBoundingClientRect();
                    if (rect.width === 0 || rect.height === 0) continue;
                    clickable.click();
                    count++;
                }
                // Sau khi click, kiểm tra lại: overlay có thực sự biến mất
                // chưa. Một click "thành công" (đúng selector, đúng từ khoá)
                // vẫn có thể không đóng được overlay nếu nó cần animation,
                // một sự kiện khác ngoài click, hoặc nút đóng thật nằm ngoài
                // CLOSE_KEYWORDS/ICON_CLOSE_PATHS đã biết.
                const stuck = OVERLAY_SEL.some(
                    (sel) => [...document.querySelectorAll(sel)].some((el) => isVisible(el) && !hasInput(el))
                );
                return {closed: count, stuck};
            }
            """
        )
        closed = int((result or {}).get("closed", 0)) if isinstance(result, dict) else 0
        stuck = bool((result or {}).get("stuck", False)) if isinstance(result, dict) else False
        if closed > 0:
            logger.debug(f"🧹 Đóng {closed} popup không mong muốn")
        if stuck:
            logger.debug("⚠️ Popup/overlay vẫn còn sau khi thử đóng")
        return {"closed": closed, "stuck": stuck}
    except Exception:
        return {"closed": 0, "stuck": False}


_DISMISS_RESULT_POPUP_JS = r"""
async ([selectors, texts]) => {
    const isVisible = (el) => {
        if (!el || !el.isConnected) return false;
        const st = getComputedStyle(el);
        if (st.display === 'none' || st.visibility === 'hidden') return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    };
    // Nút phải nằm trong overlay (fixed/dialog): tránh bấm nhầm nút cùng chữ
    // "Tiếp tục"/"Đồng ý" của chính trang.
    const OVERLAY_CLASS = /modal|popup|overlay|dialog|backdrop|alert/i;
    const inOverlay = (el) => {
        for (let n = el; n && n !== document.body && n !== document.documentElement; n = n.parentElement) {
            const role = n.getAttribute && n.getAttribute('role');
            if (role === 'dialog' || role === 'alertdialog') return true;
            if (n.getAttribute && n.getAttribute('aria-modal') === 'true') return true;
            const st = getComputedStyle(n);
            if (st.position === 'fixed') return true;
            // absolute + z-index > 0 (kiểu popup căn giữa không dùng fixed)
            if (st.position === 'absolute' && parseInt(st.zIndex, 10) > 0) return true;
            if (typeof n.className === 'string' && OVERLAY_CLASS.test(n.className)) return true;
        }
        return false;
    };
    const norm = (s) => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
    const groups = () => {
        const out = [];
        for (const sel of selectors) {
            const els = [];
            try { for (const el of document.querySelectorAll(sel)) if (isVisible(el)) els.push(el); } catch (e) {}
            if (els.length) out.push(els);
        }
        if (texts.length) {
            const els = [];
            for (const el of document.querySelectorAll('button, [role="button"]')) {
                if (!isVisible(el) || !texts.includes(norm(el.innerText || el.textContent))) continue;
                if (inOverlay(el)) els.push(el);
            }
            if (els.length) out.push(els);
        }
        return out;
    };
    // <img> nút (btn-retry.png...) -> bấm phần tử cha dạng button để chắc chắn
    // kích hoạt handler React; fallback bấm chính ảnh.
    const clickEl = (el) => {
        const t = (el.tagName === 'IMG' && el.closest('button, [role="button"], a')) || el;
        try { t.click(); } catch (e) { try { el.click(); } catch (e2) {} }
    };
    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
    let clicked = 0;
    // Mỗi lượt bấm 1 nhóm (nút ưu tiên cao nhất đang hiện: Thử lại -> Xác nhận
    // -> X). Nếu popup chưa đóng thì sang nhóm kế (vd X) thay vì reload trang.
    for (let pass = 0; pass < 3; pass++) {
        const g = groups();
        if (!g.length) break;
        const target = g[Math.min(pass, g.length - 1)];
        for (const el of target) { clickEl(el); clicked++; }
        const t0 = Date.now();
        while (groups().length && Date.now() - t0 < 200) await sleep(25);
        if (!groups().length) break;
    }
    return {clicked, remaining: groups().length};
}
"""


async def _dismiss_result_popup(page, domain: str) -> dict:
    """Bấm nút đóng popup thông báo kết quả theo profile của site.

    CHỈ gọi sau khi kết quả đã được đọc (bước dọn trang). Không có cấu hình cho
    domain → không làm gì. Lỗi/timeout → trả mặc định, caller rơi về logic cũ.
    """
    profile = get_site_profile(domain)
    selectors = list(getattr(profile, "popup_dismiss_selectors", ()) or ()) if profile else []
    texts = [t.strip().lower() for t in (getattr(profile, "popup_dismiss_texts", ()) or ())] if profile else []
    if not selectors and not texts:
        return {"clicked": 0, "remaining": 0}
    try:
        res = await page.evaluate(_DISMISS_RESULT_POPUP_JS, [selectors, texts])
        if isinstance(res, dict):
            if res.get("clicked"):
                logger.debug(f"🧹 [{domain}] đóng popup kết quả: clicked={res.get('clicked')} còn={res.get('remaining')}")
            return {"clicked": int(res.get("clicked", 0)), "remaining": int(res.get("remaining", 0))}
    except Exception as e:
        logger.debug(f"⚠️ [{domain}] dismiss popup kết quả lỗi: {e}")
    return {"clicked": 0, "remaining": 0}


async def _wake_tab_for_submit(
    page, domain: str = "", *, keep_focus: bool = False, skip_popup_scan: bool = False
):
    # Các lệnh CDP độc lập: chạy song song và bỏ qua quét popup nếu tab vừa dọn sạch.
    try:
        tasks = []
        if not (keep_focus or domain in _SKIP_FRONT_DOMAINS):
            tasks.append(page.bring_to_front())
        if not skip_popup_scan:
            tasks.append(
                page.evaluate(
                    "Object.defineProperty(document, 'visibilityState', { get: () => 'visible', configurable: true });"
                )
            )
            tasks.append(_close_unwanted_popups(page))
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
    except Exception:
        pass


# ============================================================
# TAB POOL
# ============================================================
def mark_account_exhausted(domain: str, account: str) -> None:
    if _tab_pool is not None:
        _tab_pool.mark_account_exhausted(domain, account)


def reset_exhausted_accounts() -> None:
    if _tab_pool is not None:
        _tab_pool.reset_exhausted()


def get_prefilled_accounts(domain: str) -> list[str]:
    """Tài khoản đang điền sẵn trên các tab của domain (rỗng nếu chưa biết)."""
    if _tab_pool is None:
        return []
    return _tab_pool.prefilled_accounts(domain)


def get_account_tab_load(domain: str, account: str) -> tuple[bool, float]:
    """(tab đang bận?, số giây từ lần tiêu token Turnstile gần nhất) của tab gắn với tài khoản."""
    if _tab_pool is None:
        return False, 1e9
    try:
        return _tab_pool.account_tab_load(domain, account)
    except Exception:
        return False, 1e9


async def refresh_open_account_pages(domain: str, target_url: str, usernames: list[str]) -> list[str]:
    if _tab_pool is None:
        return []
    return await _tab_pool.refresh_open_pages(domain, target_url, usernames)


def same_account_parallel_slots(domain: str) -> bool:
    """Only profiles explicitly providing extra panels may use duplicate account tabs."""
    enabled = str(os.getenv("SAME_ACCOUNT_PARALLEL_TABS", "true")).strip().lower() not in {
        "0", "false", "no", "off",
    }
    return enabled and int(_site_profile_value(domain, "tab_slots", 2)) > 2


def domain_panel_limit(domain: str) -> int:
    if domain == "llwincode.com":
        auto_bg = bool(getattr(Config, "LLWIN_AUTO_SLIDER", True)) and bool(
            getattr(Config, "LLWIN_DRAG_WITHOUT_FOREGROUND", True)
        )
        default_slots = 2 if auto_bg else 1
        try:
            ll_slots = int(os.getenv("LLWIN_PARALLEL_SLOTS", str(default_slots)) or str(default_slots))
        except (TypeError, ValueError):
            ll_slots = default_slots
        return max(1, min(2, ll_slots, int(getattr(Config, "MAX_TAB_PER_DOMAIN_CAP", 5))))
    ceiling = 4 if same_account_parallel_slots(domain) else 2
    return max(1, min(ceiling, int(_site_profile_value(domain, "tab_slots", 2)),
                      int(getattr(Config, "TAB_POOL_SIZE", 4)),
                      int(getattr(Config, "MAX_TAB_PER_DOMAIN_CAP", 5))))


def get_account_panel_count(domain: str, account: str) -> int:
    if _tab_pool is None:
        return 0
    return len(_tab_pool._matching_account_entries(domain, account))


class _NonRetryableTabError(RuntimeError):
    """Lỗi thiếu tab cố định — không lặp chờ TAB_ACQUIRE_WAIT_SECONDS vô ích."""


class TabPool:
    def __init__(self, max_per_domain: int = 3, per_domain_overrides: dict | None = None):
        self.max_per_domain = max(1, int(max_per_domain))
        self._per_domain_max: dict = dict(per_domain_overrides or {})
        self._domains: dict = {}
        self._account_tabs: dict[str, dict[str, dict]] = {}
        self._rr_idx: dict = {}
        self._allowed_panel_accounts: dict[str, dict[str, str]] = {}
        self._setup_lock = asyncio.Lock()
        self._open_page_scans: dict[str, tuple[tuple, float]] = {}
        self._availability: dict[str, asyncio.Event] = {}
        self._saved_domain_url_map: dict[str, str] = {}
        self._saved_domain_accounts: dict[str, list[str]] = {}
        # Tài khoản đã SUCCESS hôm nay theo domain: tab của chúng được nhường
        # cho tài khoản dự phòng (vd MM88: 4 tài khoản / 3 tab).
        self._exhausted: dict[str, set[str]] = {}
        # RAM watchdog: never reload several domains in one pass. A global
        # cooldown avoids CPU/RAM spikes from many simultaneous reloads.
        self._last_memory_reload_global: float = 0.0

    def mark_account_exhausted(self, domain: str, account: str) -> None:
        if domain and account:
            self._exhausted.setdefault(domain, set()).add(str(account))
            self._notify_available(domain)

    def reset_exhausted(self) -> None:
        self._exhausted.clear()

    def prefilled_accounts(self, domain: str) -> list[str]:
        """Tài khoản đang điền sẵn trong ô username của các tab (đã biết)."""
        seen: list[str] = []
        for entry in self._domains.get(domain, []):
            name = entry.get("prefilled")
            if name and name not in seen and not safe_is_closed(entry["page"]):
                seen.append(name)
        return seen

    def account_tab_load(self, domain: str, account: str) -> tuple[bool, float]:
        """Tải của tab gắn với tài khoản: (đang bận?, giây kể từ lần tiêu token gần nhất).

        Sau khi tiêu token, Turnstile cần ~5-7s để sinh token mới trên cùng tab. Hàm này cho
        phép chọn tài khoản có tab rảnh và token đã sẵn thay vì dồn mọi mã vào tab đầu tiên.
        """
        candidates = self._matching_account_entries(domain, account)
        if not candidates:
            return False, 1e9
        idle = [entry for entry in candidates if self._entry_idle(entry)]
        if not idle:
            return True, 0.0
        now = time.monotonic()
        if any(self._has_fresh_cached_token(entry, now) for entry in idle):
            return False, 1e9
        return False, max(
            (now - float(entry["token_consumed_at"])) if entry.get("token_consumed_at") else 1e9
            for entry in idle
        )

    def _matching_account_entries(self, domain: str, account: str) -> list[dict]:
        wanted = str(account or "").strip().casefold()
        entries = self._domains.get(domain, [])
        if domain in self._allowed_panel_accounts:
            if wanted not in self._allowed_panel_accounts[domain]:
                return []
            return [e for e in entries if not safe_is_closed(e["page"])
                    and str(e.get("prefilled") or e.get("assigned_account") or "").casefold() == wanted]
        for name, entry in self._account_tabs.get(domain, {}).items():
            if str(name).casefold() == wanted and entry in entries and not safe_is_closed(entry["page"]):
                return [entry]
        return [e for e in entries if str(e.get("prefilled") or "").casefold() == wanted
                and not safe_is_closed(e["page"])][:1]

    @staticmethod
    def _has_fresh_cached_token(entry: dict, now: float | None = None) -> bool:
        token = str(entry.get("cached_token") or "")
        seen = float(entry.get("token_seen_at") or 0.0)
        age = (time.monotonic() if now is None else now) - seen
        ttl = min(230.0, float(getattr(Config, "TURNSTILE_TOKEN_MAX_AGE_SECONDS", 240.0)))
        return bool(len(token) > 20 and token[:48] not in entry.get("consumed_tokens", set())
                    and seen > 0 and 0 <= age < ttl)

    async def _read_ready_token(self, entry: dict) -> None:
        """Read state of an already verified panel. Never solve a challenge here."""
        if not self._entry_idle(entry):
            return
        try:
            state = await asyncio.wait_for(entry["page"].evaluate(_READ_TURNSTILE_STATE_JS), timeout=0.5)
        except Exception:
            return
        if not self._entry_idle(entry):
            return
        token = str(state.get("token") or "").strip() if isinstance(state, dict) else ""
        if len(token) <= 20 or token[:48] in entry.get("consumed_tokens", set()):
            entry.pop("cached_token", None)
            return
        if entry.get("last_token") != token[:48]:
            entry["last_token"] = token[:48]
            entry["token_seen_at"] = time.monotonic()
        elif not entry.get("token_seen_at"):
            return
        entry["cached_token"] = token

    @staticmethod
    async def _read_prefilled(page, sels: list) -> str:
        try:
            value = await asyncio.wait_for(
                page.evaluate(
                    """(sels) => {
                        for (const sel of sels) {
                            try {
                                const el = document.querySelector(sel);
                                if (el && el.getClientRects().length) return (el.value || '').trim();
                            } catch (e) {}
                        }
                        return '';
                    }""",
                    sels,
                ),
                timeout=0.5,
            )
            return str(value or "").strip()
        except Exception:
            return ""

    @staticmethod
    def _tab_wait_reason(entry) -> str:
        if safe_is_closed(entry["page"]):
            return "closed"
        if _verification_pending(entry["page"]):
            return "verifying"
        if entry["lock"].locked():
            return "locked"
        if entry.get("reserved"):
            return "reserved"
        return ""

    @staticmethod
    def _entry_idle(entry) -> bool:
        return not TabPool._tab_wait_reason(entry)

    async def refresh_prefilled(self, domain: str) -> None:
        sels = list(_get_domain_username_selectors(domain))
        entries = [entry for entry in self._domains.get(domain, []) if self._entry_idle(entry)]
        names = await asyncio.gather(*(self._read_prefilled(entry["page"], sels) for entry in entries))
        for entry, name in zip(entries, names):
            if name and self._entry_idle(entry):
                entry["prefilled"] = name

    def _uses_named_panels(self, domain: str) -> bool:
        return domain == "xx88code.com" or same_account_parallel_slots(domain)

    async def _refresh_named_panels(self, domain: str, target_url: str, usernames: list[str], context) -> list[str]:
        """Scan all context.pages, not just the first Edge window; admit at most two accounts."""
        allowed = {}
        for name in usernames:
            name = str(name).strip()
            if name and name.casefold() not in allowed and len(allowed) < 2:
                allowed[name.casefold()] = name
        pages = [p for p in context.pages if not safe_is_closed(p)
                 and _page_matches_target(p.url, target_url, domain)]
        signature = tuple(id(page) for page in pages) + tuple(allowed)
        def registered_names():
            return [e["prefilled"] for e in self._domains.get(domain, [])
                    if e.get("manual") and str(e.get("prefilled") or "").casefold() in allowed
                    and not safe_is_closed(e["page"]) and id(e["page"]) in signature]
        last_sig, last_scan = self._open_page_scans.get(domain, ((), 0.0))
        if signature == last_sig and time.monotonic() - last_scan < 15.0:
            return registered_names()
        async with self._setup_lock:
            self._allowed_panel_accounts[domain] = allowed
            self._forget_closed_tabs(domain)
            entries = self._domains.setdefault(domain, [])
            last_sig, last_scan = self._open_page_scans.get(domain, ((), 0.0))
            if signature != last_sig or time.monotonic() - last_scan >= 15.0:
                # Do not remove or reassign an active entry. All free manual pages are
                # inspected, including those beyond the old two-entry cutoff.
                claimed = {id(e["page"]) for d, rows in self._domains.items() if d != domain for e in rows}
                existing = {id(e["page"]): e for e in entries}
                eligible = [p for p in pages if id(p) not in claimed
                            and (id(p) not in existing or self._entry_idle(existing[id(p)]))]
                sels = list(_get_domain_username_selectors(domain))
                names = await asyncio.gather(*(self._read_prefilled(p, sels) for p in eligible))
                read_names = dict(zip((id(p) for p in eligible), names))
                limit = self._max_for(domain)
                account_limit = 2 if same_account_parallel_slots(domain) else 1
                # Set up eligible new pages before the final atomic reconciliation.
                # Existing entries may be acquired while DOM reads/setup are awaiting.
                prepared = {}
                prepare_counts = {}
                for page in eligible:
                    key = read_names[id(page)].casefold()
                    if key not in allowed or id(page) in existing or prepare_counts.get(key, 0) >= account_limit:
                        continue
                    try:
                        await _setup_page_performance(page, f"existing-{domain}")
                    except Exception as exc:
                        logger.debug("[TabPool] %s panel setup: %s", domain, exc)
                    prepared[id(page)] = self._new_entry(page, manual=True)
                    prepare_counts[key] = prepare_counts.get(key, 0) + 1
                # No awaits from this point until the reconciled entries are published.
                kept = []
                counts = {}
                for entry in entries:
                    if not self._entry_idle(entry):
                        kept.append(entry)
                        k = str(entry.get("prefilled") or entry.get("assigned_account") or "").casefold()
                        counts[k] = counts.get(k, 0) + 1
                # Prioritize one panel per account before taking the second copy.
                groups = {k: [] for k in allowed}
                for page in eligible:
                    key = read_names[id(page)].casefold()
                    if key in allowed and not safe_is_closed(page) and not any(e["page"] is page for e in kept):
                        groups[key].append(page)
                for _ in range(account_limit):
                    for key, name in allowed.items():
                        if len(kept) >= limit or counts.get(key, 0) >= account_limit or not groups[key]:
                            continue
                        page = groups[key].pop(0)
                        entry = existing.get(id(page))
                        if entry is None:
                            entry = prepared.get(id(page)) or self._new_entry(page, manual=True)
                        if not self._entry_idle(entry):
                            continue
                        if str(entry.get("prefilled") or "").casefold() != key:
                            entry.pop("cached_token", None)
                            entry.pop("token_seen_at", None)
                        entry["prefilled"] = name
                        entry["assigned_account"] = name
                        kept.append(entry)
                        counts[key] = counts.get(key, 0) + 1
                # Keep lazily opened, assigned blank panels only when capacity remains.
                for entry in entries:
                    if entry in kept or entry.get("manual") or len(kept) >= limit:
                        continue
                    key = str(entry.get("assigned_account") or "").casefold()
                    if key in allowed and counts.get(key, 0) < account_limit and self._entry_idle(entry):
                        if id(entry["page"]) in read_names and read_names[id(entry["page"])] and read_names[id(entry["page"])].casefold() != key:
                            continue
                        kept.append(entry)
                        counts[key] = counts.get(key, 0) + 1
                # Keep a representative mapping for legacy diagnostics; acquire uses all entries.
                self._domains[domain] = kept
                self._account_tabs[domain] = {}
                for entry in kept:
                    key = str(entry.get("prefilled") or entry.get("assigned_account") or "").casefold()
                    if key in allowed:
                        self._account_tabs[domain].setdefault(allowed[key], entry)
                self._open_page_scans[domain] = signature, time.monotonic()
                self._notify_available(domain)
            return registered_names()

    async def refresh_open_pages(self, domain: str, target_url: str, usernames: list[str]) -> list[str]:
        """Register open pages independently of the browser's window or split layout."""
        if domain not in BROWSER_DOMAINS or not is_domain_enabled(domain):
            return []
        context = await get_or_launch_browser_context("shared")
        if self._uses_named_panels(domain):
            return await self._refresh_named_panels(domain, target_url, usernames, context)
        # Fast-path không giữ _setup_lock: nếu tập tab đang mở chưa đổi và lần
        # quét gần nhất còn mới (<15s), trả ngay danh sách đã cache để không
        # chặn chéo mọi domain khi mã về liên tục.
        fast_pages = [
            page for page in context.pages
            if not safe_is_closed(page) and _page_matches_target(page.url, target_url, domain)
        ]
        fast_sig = tuple(id(page) for page in fast_pages)
        last_sig, last_scan = self._open_page_scans.get(domain, ((), 0.0))
        if fast_sig == last_sig and time.monotonic() - last_scan < 15.0:
            return [
                entry["prefilled"] for entry in self._domains.get(domain, [])
                if entry.get("manual") and entry.get("prefilled")
                and id(entry["page"]) in fast_sig
            ]
        async with self._setup_lock:
            self._forget_closed_tabs(domain)
            pages = [page for page in context.pages if not safe_is_closed(page)
                     and _page_matches_target(page.url, target_url, domain)]
            signature = tuple(id(page) for page in pages)
            last_sig, last_scan = self._open_page_scans.get(domain, ((), 0.0))
            if signature != last_sig or time.monotonic() - last_scan >= 15.0:
                claimed = {id(entry["page"]) for entries in self._domains.values() for entry in entries}
                entries = self._domains.setdefault(domain, [])
                mapping = self._account_tabs.setdefault(domain, {})
                for entry in list(entries):
                    if (entry.get("manual") and id(entry["page"]) not in signature
                            and self._entry_idle(entry)):
                        entries.remove(entry)
                        for name, bound in list(mapping.items()):
                            if bound is entry:
                                mapping.pop(name)
                limit = self._max_for(domain)
                for page in pages:
                    if len(entries) >= limit:
                        break
                    if id(page) not in claimed:
                        entries.append(self._new_entry(page, manual=True))
                await self.refresh_prefilled(domain)
                canonical = {name.casefold(): name for name in usernames}
                for entry in entries:
                    name = entry.get("prefilled")
                    if not name or not entry.get("manual") or not self._entry_idle(entry):
                        continue
                    name = canonical.get(name.casefold(), name)
                    for previous, bound in list(mapping.items()):
                        if bound is entry and previous != name:
                            mapping.pop(previous)
                    old = mapping.get(name)
                    if old is None or (not old.get("manual") and self._entry_idle(old)):
                        mapping[name] = entry
                self._open_page_scans[domain] = signature, time.monotonic()
                self._notify_available(domain)
            return [entry["prefilled"] for entry in self._domains.get(domain, [])
                    if entry.get("manual") and entry.get("prefilled")
                    and id(entry["page"]) in signature]

    def _event_for(self, domain: str) -> asyncio.Event:
        return self._availability.setdefault(domain, asyncio.Event())

    def _notify_available(self, domain: str) -> None:
        self._event_for(domain).set()

    @staticmethod
    def _new_entry(page, *, manual: bool = False):
        now = time.monotonic()
        return {
            "page": page,
            "lock": asyncio.Lock(),
            "created_at": now,
            "last_used": now,
            "last_memory_maintenance": now,
            "last_memory_reload": now,
            "reserved": False,
            "manual": manual,
        }

    @staticmethod
    def _touch(entry):
        entry["last_used"] = time.monotonic()

    def _max_for(self, domain: str) -> int:
        return min(domain_panel_limit(domain), self.max_per_domain,
                   max(1, int(self._per_domain_max.get(domain, self.max_per_domain))))

    def _bind_accounts(self, domain: str, accounts: list[str] | None = None):
        """Gắn tài khoản vào tab. Tab đang điền sẵn tài khoản nào thì ưu tiên
        gắn đúng tài khoản đó; phần còn lại gắn theo thứ tự vào tab còn trống."""
        if not accounts:
            return
        entries = self._domains.get(domain, [])
        mapping = self._account_tabs.setdefault(domain, {})
        by_lower = {str(a).lower(): str(a) for a in accounts if a}
        used = {id(e) for e in mapping.values()}
        for entry in entries:
            name = by_lower.get(str(entry.get("prefilled") or "").strip().lower())
            if name and name not in mapping and id(entry) not in used:
                mapping[name] = entry
                used.add(id(entry))
                logger.debug("📌 [TabPool] %s: tab đang điền sẵn '%s' → ưu tiên tài khoản này", domain, name)
        free = [e for e in entries if id(e) not in used and not e.get("prefilled")]
        for account in accounts:
            if not account or str(account) in mapping:
                continue
            if not free:
                break
            mapping[str(account)] = free.pop(0)

    @staticmethod
    def _is_blank_reusable_page(page) -> bool:
        if page is None or safe_is_closed(page):
            return False
        try:
            low = str(page.url or "").strip().lower()
        except Exception:
            return False
        return (
            not low
            or low in {"about:blank", "about:newtab"}
            or low.startswith(("edge://newtab", "chrome://newtab", "edge://startpage"))
        )

    @staticmethod
    def _build_dual_window_plan(
        domain_url_map: dict[str, str],
        domain_accounts: dict[str, list[str]],
        max_per_domain_fn,
    ) -> list[dict]:
        """Lập kế hoạch chia tab sang 2 cửa sổ Trái/Phải theo cấu hình .env (khớp bố cục 2 cửa sổ)."""
        preopen_filter = {
            _normalize_domain(d)
            for d in (getattr(Config, "PREOPEN_DOMAINS", ()) or ())
            if str(d).strip()
        }
        split_domains = [
            _normalize_domain(d)
            for d in (getattr(Config, "DUAL_WINDOW_SPLIT_DOMAINS", ("llwincode.com",)) or ())
            if str(d).strip()
        ]
        left_domains = [
            _normalize_domain(d)
            for d in (
                getattr(
                    Config,
                    "DUAL_WINDOW_LEFT_DOMAINS",
                    ("v79code.com", "e39code.com", "b33code.net", "rr88live02.com", "s8.codes"),
                )
                or ()
            )
            if str(d).strip()
        ]
        right_domains = [
            _normalize_domain(d)
            for d in (
                getattr(
                    Config,
                    "DUAL_WINDOW_RIGHT_DOMAINS",
                    ("gg88live.tv", "xx88code.com", "livemm88.net", "getcodexx8bonus.pages.dev", "codecm88.com"),
                )
                or ()
            )
            if str(d).strip()
        ]

        eligible = {
            d: url
            for d, url in (domain_url_map or {}).items()
            if d and d in BROWSER_DOMAINS and is_domain_enabled(d)
            and (not preopen_filter or d in preopen_filter)
        }
        default_per_dom = max(1, int(getattr(Config, "PREOPEN_TABS_PER_DOMAIN", 2) or 2))
        hybrid_enabled = bool(getattr(Config, "HYBRID_HARVESTER_ENABLED", True))
        hybrid_domains = {
            _normalize_domain(d)
            for d in (getattr(Config, "HYBRID_HARVESTER_DOMAINS", ()) or ())
            if str(d).strip()
        } if hybrid_enabled else set()
        hybrid_per_dom = max(1, int(getattr(Config, "PREOPEN_TABS_PER_HYBRID_DOMAIN", 1) or 1))

        def _tabs_for_domain(dom: str) -> int:
            want = hybrid_per_dom if (hybrid_enabled and dom in hybrid_domains) else default_per_dom
            return min(max_per_domain_fn(dom), want)

        def _acc_list(dom: str, n: int) -> list[str]:
            accs = [str(a).strip() for a in (domain_accounts or {}).get(dom, []) if str(a).strip()]
            out: list[str] = []
            for idx in range(n):
                out.append(accs[idx] if idx < len(accs) else (accs[0] if accs else ""))
            return out

        plan: list[dict] = []
        used_domains: set[str] = set()
        side_counts = {"left": 0, "right": 0}

        # 1) Các site tách đôi (vd: llwincode.com -> 1 tab Trái + 1 tab Phải, đứng đầu cả 2 cửa sổ)
        for dom in split_domains:
            if dom not in eligible or dom in used_domains:
                continue
            used_domains.add(dom)
            target_n = _tabs_for_domain(dom)
            accs = _acc_list(dom, target_n)
            # Khớp bố cục thực tế của LLwin: Atm20063 bên trái, kaoboy012 bên phải nếu đủ 2 tài khoản
            if dom == "llwincode.com" and len(accs) >= 2 and accs[1].casefold() == "atm20063":
                ordered_pairs = [("left", accs[1]), ("right", accs[0])]
                for extra_idx in range(2, len(accs)):
                    side = "left" if extra_idx % 2 == 0 else "right"
                    ordered_pairs.append((side, accs[extra_idx]))
            else:
                ordered_pairs = [
                    ("left" if idx % 2 == 0 else "right", acc)
                    for idx, acc in enumerate(accs)
                ]
            for side, acc in ordered_pairs:
                plan.append({"domain": dom, "url": eligible[dom], "side": side, "account": acc, "pin_first": True})
                side_counts[side] += 1

        # 2) Nhóm cửa sổ TRÁI theo đúng thứ tự cấu hình
        for dom in left_domains:
            if dom not in eligible or dom in used_domains:
                continue
            used_domains.add(dom)
            target_n = _tabs_for_domain(dom)
            for acc in _acc_list(dom, target_n):
                plan.append({"domain": dom, "url": eligible[dom], "side": "left", "account": acc, "pin_first": False})
                side_counts["left"] += 1

        # 3) Nhóm cửa sổ PHẢI theo đúng thứ tự cấu hình
        for dom in right_domains:
            if dom not in eligible or dom in used_domains:
                continue
            used_domains.add(dom)
            target_n = _tabs_for_domain(dom)
            for acc in _acc_list(dom, target_n):
                plan.append({"domain": dom, "url": eligible[dom], "side": "right", "account": acc, "pin_first": False})
                side_counts["right"] += 1

        # 4) Các site đang bật còn lại: tự động cân bằng vào cửa sổ nào đang ít tab hơn
        for dom, url in eligible.items():
            if dom in used_domains:
                continue
            used_domains.add(dom)
            side = "left" if side_counts["left"] <= side_counts["right"] else "right"
            target_n = _tabs_for_domain(dom)
            for acc in _acc_list(dom, target_n):
                plan.append({"domain": dom, "url": url, "side": side, "account": acc, "pin_first": False})
                side_counts[side] += 1

        return plan

    async def _prefill_startup_username(self, page, domain: str, username: str) -> bool:
        """Điền sẵn tên tài khoản vào ô username lúc khởi động (tuyệt đối không bấm submit)."""
        if not username or not bool(getattr(Config, "PREOPEN_PREFILL_USERNAMES", True)):
            return False
        try:
            u_inp, _ = await _wait_for_form_inputs_ready(page, domain, timeout_s=2.0)
            if u_inp is None:
                u_inp, _ = await find_input_fields(page, cache_key=None, domain=domain)
            if u_inp is None:
                return False
            cur = str(await page.evaluate("(el) => (el && el.value || '').trim()", u_inp) or "").strip()
            if cur:
                return True
            await page.evaluate(REACT_FILL_JS, [u_inp, str(username).strip()])
            return True
        except Exception as exc:
            logger.debug("⚠️ [TabPool-Preopen] %s prefill '%s' bỏ qua: %s", domain, username, exc)
            return False

    async def _prepare_startup_page(
        self,
        page,
        domain: str,
        target_url: str,
        account: str = "",
        *,
        is_reused: bool = False,
    ) -> bool:
        """Điều hướng, mở form, dọn popup và điền sẵn tài khoản trên tab đã tạo."""
        try:
            await _setup_page_performance(page, f"preopen-{domain}")
            already_on_target = bool(is_reused and _page_matches_target(page.url or "", target_url, domain))
            if not already_on_target:
                await _goto_domain_with_fallback(
                    page, domain, target_url,
                    timeout_ms=int(float(_site_profile_value(domain, "navigation_timeout_seconds", 12.0)) * 1000),
                )
                if domain in ("livemm88.net", "rr88live02.com"):
                    await open_mm88_code_form(page)
                await open_site_form_if_needed(page, domain)
            await _close_unwanted_popups(page)
            if account:
                await self._prefill_startup_username(page, domain, account)
            logger.info(
                "[TabPool-Preopen] %s: sẵn sàng (account=%s)",
                domain,
                account or "-",
            )
            return True
        except Exception as exc:
            logger.warning("[TabPool-Preopen] %s: chuẩn bị tab lỗi (%s)", domain, type(exc).__name__)
            return False

    async def _open_startup_page(self, context, domain: str, target_url: str, account: str = ""):
        """Open a site page during preload without submitting a form."""
        page = None
        ready = False
        try:
            page = await context.new_page()
            ready = await self._prepare_startup_page(page, domain, target_url, account=account, is_reused=False)
            return page if ready else None
        except Exception as exc:
            logger.warning("[TabPool-Preopen] %s: startup page failed (%s)", domain, type(exc).__name__)
            return None
        finally:
            if page is not None and not ready:
                try:
                    await page.close()
                except Exception:
                    pass

    async def recover_after_reconnect(self) -> None:
        """Dọn toàn bộ handle tab cũ và khôi phục lại TabPool ngay sau khi Edge CDP reconnect."""
        async with self._setup_lock:
            self._domains.clear()
            self._account_tabs.clear()
            self._rr_idx.clear()
            self._open_page_scans.clear()
            bot_state.account_pages.clear()
            bot_state._input_cache.clear()
        if not self._saved_domain_url_map:
            return
        await self.init(
            domain_url_map=dict(self._saved_domain_url_map),
            domain_accounts={k: list(v) for k, v in self._saved_domain_accounts.items()},
        )
        for dom in tuple(self._domains):
            self._notify_available(dom)
        logger.info(
            "🔄 [Browser-Watchdog] Đã khôi phục TabPool cho %s domain sau khi CDP kết nối lại",
            len(self._domains),
        )

    async def init(self, domain_url_map: dict | None = None, domain_accounts: dict | None = None):
        """Tự động tách 2 cửa sổ Edge Trái/Phải, chia đều tab theo site và điền sẵn tài khoản."""
        context = await get_or_launch_browser_context("shared")
        preopen_enabled = bool(getattr(Config, "PREOPEN_DOMAIN_TABS", True))
        dual_enabled = bool(getattr(Config, "AUTO_SPLIT_DUAL_WINDOWS", True))
        domain_url_map = dict(domain_url_map or {})
        domain_accounts = dict(domain_accounts or {})
        if domain_url_map:
            self._saved_domain_url_map = dict(domain_url_map)
        if domain_accounts:
            self._saved_domain_accounts = {k: list(v) for k, v in domain_accounts.items()}

        if preopen_enabled and dual_enabled and domain_url_map:
            try:
                geom_spec = str(getattr(Config, "DUAL_WINDOW_GEOMETRY", "792x689") or "792x689")
                left_wid, right_wid, new_right_page = await ensure_second_window(
                    _edge_browser,
                    context,
                    url="about:blank",
                    profile_dir=str(getattr(Config, "EDGE_PROFILE_DIR", "") or ""),
                    cdp_port=int(getattr(Config, "EDGE_CDP_PORT", 9224) or 9224),
                    geometry=geom_spec,
                )
                windows_map = await discover_windows(list(context.pages))
                left_pages_init = list((windows_map.get(left_wid) or {}).get("pages") or []) if left_wid is not None else []
                right_pages_init = list((windows_map.get(right_wid) or {}).get("pages") or []) if right_wid is not None else []
                if new_right_page is not None and new_right_page not in right_pages_init:
                    right_pages_init.append(new_right_page)

                # Chỉ sắp lại vị trí 2 cửa sổ 1 lần duy nhất ở Bước 4 sau khi mở xong tab

                plan = self._build_dual_window_plan(domain_url_map, domain_accounts, self._max_for)
                win_by_side = {
                    "left": left_wid,
                    "right": right_wid if right_wid is not None else left_wid,
                }
                blank_by_win: dict[int, list] = {}
                existing_by_dom_win: dict[tuple[str, int | None], list] = {}
                existing_by_dom_any: dict[str, list] = {}
                anchor_by_win: dict[int, object] = {}

                for wid, info in windows_map.items():
                    for pg in info.get("pages") or []:
                        if safe_is_closed(pg):
                            continue
                        anchor_by_win.setdefault(wid, pg)
                        if self._is_blank_reusable_page(pg):
                            blank_by_win.setdefault(wid, []).append(pg)
                            continue
                        try:
                            phost = _normalize_domain(pg.url or "")
                        except Exception:
                            phost = ""
                        for dom in domain_url_map:
                            if phost == dom or phost in _url_fb.fallback_hosts(dom):
                                existing_by_dom_win.setdefault((dom, wid), []).append(pg)
                                existing_by_dom_any.setdefault(dom, []).append(pg)
                                break

                claimed_ids: set[int] = {id(e["page"]) for entries in self._domains.values() for e in entries}
                allocated: list[dict] = []
                first_page_by_side: dict[str, object] = {}

                # Bước 1: Tạo/gán đúng tab vào đúng cửa sổ (tuần tự theo thứ tự tab Trái/Phải)
                for slot in plan:
                    dom = slot["domain"]
                    url = slot["url"]
                    side = slot["side"]
                    acc = slot["account"]
                    target_wid = win_by_side.get(side)
                    page = None
                    is_reused = False

                    # Ưu tiên tái sử dụng tab cùng site đang mở sẵn ở đúng cửa sổ
                    for cand in existing_by_dom_win.get((dom, target_wid), []):
                        if id(cand) not in claimed_ids and not safe_is_closed(cand):
                            page = cand
                            is_reused = True
                            break
                    # Nếu chưa có ở đúng cửa sổ nhưng đã mở sẵn ở cửa sổ kia (tránh nhân đôi khi restart bot)
                    if page is None:
                        for cand in existing_by_dom_any.get(dom, []):
                            if id(cand) not in claimed_ids and not safe_is_closed(cand):
                                page = cand
                                is_reused = True
                                break
                    # Tận dụng tab trống about:blank / newtab sẵn có của cửa sổ đích
                    if page is None and target_wid is not None:
                        for cand in blank_by_win.get(target_wid, []):
                            if id(cand) not in claimed_ids and not safe_is_closed(cand):
                                page = cand
                                is_reused = False
                                break
                    # Mở tab mới ĐÚNG vào cửa sổ đích
                    if page is None:
                        anchor = anchor_by_win.get(target_wid) if target_wid is not None else None
                        try:
                            page = await open_tab_in_window(context, target_wid, anchor, url="about:blank")
                        except Exception as exc:
                            logger.warning("⚠️ [DualWindow] Mở tab %s (%s) lỗi: %s", dom, side, exc)
                            continue
                    if page is None:
                        continue

                    claimed_ids.add(id(page))
                    if target_wid is not None:
                        anchor_by_win[target_wid] = page
                    if side not in first_page_by_side:
                        first_page_by_side[side] = page
                    allocated.append({
                        "page": page,
                        "domain": dom,
                        "url": url,
                        "side": side,
                        "account": acc,
                        "is_reused": is_reused,
                    })

                # Bước 2: Nạp trang + mở form + điền sẵn tài khoản song song (tối đa 8 tab cùng lúc)
                conc = max(1, min(8, int(getattr(Config, "PREOPEN_DOMAIN_TABS_CONCURRENCY", 6) or 6)))
                sem = asyncio.Semaphore(conc)

                async def _prep_one(item: dict) -> tuple[dict, bool]:
                    async with sem:
                        ok = await self._prepare_startup_page(
                            item["page"],
                            item["domain"],
                            item["url"],
                            account=item["account"],
                            is_reused=item["is_reused"],
                        )
                        return item, ok

                prep_results = await asyncio.gather(*(_prep_one(it) for it in allocated), return_exceptions=True)

                # Bước 3: Đăng ký vào TabPool & gắn đúng tài khoản
                for res in prep_results:
                    if not isinstance(res, tuple) or len(res) != 2:
                        continue
                    item, ok = res
                    dom = item["domain"]
                    pg = item["page"]
                    acc = item["account"]
                    if safe_is_closed(pg):
                        continue
                    if self._uses_named_panels(dom):
                        # _refresh_named_panels bên dưới sẽ đọc trực tiếp tên tài khoản đã điền sẵn và đăng ký
                        continue
                    entry = self._new_entry(pg, manual=bool(item["is_reused"] or acc))
                    if acc:
                        entry["prefilled"] = acc
                        entry["assigned_account"] = acc
                    self._domains.setdefault(dom, []).append(entry)

                # Đăng ký lại song song các site named-panel và refresh_prefilled (thay vì tuần tự 3s)
                async def _reg_named(d: str, u: str) -> None:
                    await self._refresh_named_panels(d, u, domain_accounts.get(d, []), context)
                    logger.info(
                        "[TabPool] %s: có %s/%s tab hợp lệ",
                        d,
                        len(self._domains.get(d, [])),
                        self._max_for(d),
                    )

                async def _reg_regular(d: str, accs: list[str]) -> None:
                    if self._domains.get(d):
                        try:
                            await self.refresh_prefilled(d)
                        except Exception as exc:
                            logger.debug("⚠️ [TabPool] refresh_prefilled %s: %s", d, exc)
                    self._bind_accounts(d, [str(a) for a in accs if a])

                reg_tasks = []
                for dom, url in domain_url_map.items():
                    if dom not in BROWSER_DOMAINS or not is_domain_enabled(dom):
                        continue
                    if self._uses_named_panels(dom):
                        reg_tasks.append(_reg_named(dom, url))
                for dom, accounts in domain_accounts.items():
                    if not self._uses_named_panels(dom):
                        reg_tasks.append(_reg_regular(dom, accounts))
                if reg_tasks:
                    await asyncio.gather(*reg_tasks, return_exceptions=True)

                # Bước 4: Đưa tab đầu tiên của mỗi cửa sổ (LLwin Trái & Phải) lên trên cùng và chốt lại vị trí 2 cửa sổ
                left_top = first_page_by_side.get("left")
                right_top = first_page_by_side.get("right")
                if left_top is not None and not safe_is_closed(left_top):
                    try:
                        await left_top.bring_to_front()
                    except Exception:
                        pass
                if right_top is not None and not safe_is_closed(right_top):
                    try:
                        await right_top.bring_to_front()
                    except Exception:
                        pass
                if left_top is not None:
                    await arrange_dual_windows(
                        left_top,
                        right_top,
                        geometry=geom_spec,
                    )

                left_n = sum(1 for it in allocated if it["side"] == "left")
                right_n = sum(1 for it in allocated if it["side"] == "right")
                logger.info(
                    "✅ TabPool (DualWindow): đã tách 2 cửa sổ (Trái=%s tab | Phải=%s tab) cho %s domain",
                    left_n,
                    right_n,
                    len(self._domains),
                )
                return
            except Exception as exc:
                logger.warning("⚠️ [DualWindow] Khởi tạo 2 cửa sổ lỗi (%s) — rơi về chế độ 1 cửa sổ", exc)

        existing = list(context.pages)
        claimed = {id(e["page"]) for entries in self._domains.values() for e in entries}
        for domain, target_url in domain_url_map.items():
            if not domain or domain in self._domains or domain not in BROWSER_DOMAINS or not is_domain_enabled(domain):
                continue
            count = self._max_for(domain)
            _is_hyb = bool(getattr(Config, "HYBRID_HARVESTER_ENABLED", True)) and domain in {
                _normalize_domain(d) for d in (getattr(Config, "HYBRID_HARVESTER_DOMAINS", ()) or ()) if str(d).strip()
            }
            _want_tabs = (
                max(1, int(getattr(Config, "PREOPEN_TABS_PER_HYBRID_DOMAIN", 1) or 1))
                if _is_hyb
                else max(1, int(getattr(Config, "PREOPEN_TABS_PER_DOMAIN", 2) or 2))
            )
            target_preopen = min(count, _want_tabs)
            accs_for_dom = [str(a).strip() for a in domain_accounts.get(domain, []) if str(a).strip()]
            if self._uses_named_panels(domain):
                pages = [page for page in context.pages if not safe_is_closed(page)
                         and _page_matches_target(page.url, target_url, domain)]
                if preopen_enabled:
                    for idx in range(len(pages), target_preopen):
                        acc_name = accs_for_dom[idx] if idx < len(accs_for_dom) else ""
                        if await self._open_startup_page(context, domain, target_url, account=acc_name) is None:
                            break
                await self._refresh_named_panels(domain, target_url, domain_accounts.get(domain, []), context)
                claimed.update(id(e["page"]) for e in self._domains.get(domain, []))
                logger.info("[TabPool] %s: có %s/%s tab hợp lệ", domain, len(self._domains.get(domain, [])), self._max_for(domain))
                continue
            for page in existing:
                if id(page) in claimed or safe_is_closed(page):
                    continue
                try:
                    page_host = _normalize_domain(page.url or "")
                    matches = page_host == domain or page_host in _url_fb.fallback_hosts(domain)
                except Exception:
                    continue
                if not matches:
                    continue
                claimed.add(id(page))
                await _setup_page_performance(page, f"existing-{domain}")
                self._domains.setdefault(domain, []).append(self._new_entry(page, manual=True))
                try:
                    if not _page_matches_target(page.url, target_url, domain):
                        await _goto_domain_with_fallback(
                            page, domain, target_url,
                            timeout_ms=int(float(_site_profile_value(domain, "navigation_timeout_seconds", 12.0)) * 1000),
                        )
                        await scroll_to_input_fields(page)
                    await _close_unwanted_popups(page)
                except Exception as exc:
                    logger.warning("⚠️ [Existing-Tab] %s setup: %s", domain, exc)
                if len(self._domains[domain]) >= count:
                    break
            available = len(self._domains.get(domain, []))
            if preopen_enabled and available < target_preopen:
                for idx in range(available, target_preopen):
                    acc_name = accs_for_dom[idx] if idx < len(accs_for_dom) else ""
                    new_page = await self._open_startup_page(context, domain, target_url, account=acc_name)
                    if new_page is None:
                        break
                    entry = self._new_entry(new_page, manual=bool(acc_name))
                    if acc_name:
                        entry["prefilled"] = acc_name
                        entry["assigned_account"] = acc_name
                    self._domains.setdefault(domain, []).append(entry)
                available = len(self._domains.get(domain, []))
            if available < count:
                action = (
                    "Sẽ mở tab khi có mã."
                    if Config.AUTO_OPEN_MISSING_TABS
                    else "Tự mở tab còn thiếu trong Edge."
                )
                logger.info("[TabPool] %s: có %s/%s tab. %s", domain, available, count, action)
        for domain, accounts in domain_accounts.items():
            if self._uses_named_panels(domain):
                continue
            try:
                await self.refresh_prefilled(domain)
            except Exception as exc:
                logger.debug("⚠️ [TabPool] refresh_prefilled %s: %s", domain, exc)
            self._bind_accounts(domain, [str(a) for a in accounts if a])
        _geom_fallback = str(getattr(Config, "DUAL_WINDOW_GEOMETRY", "792x689") or "792x689")
        _live_pages = [pg for pg in context.pages if not safe_is_closed(pg)]
        if _live_pages and _geom_fallback.lower() != "auto":
            try:
                _wins = await discover_windows(_live_pages)
                _ordered = sorted(
                    _wins.keys(),
                    key=lambda w: (int((_wins[w].get("bounds") or {}).get("left", 0) or 0), w),
                )
                if len(_ordered) >= 2:
                    await arrange_dual_windows(
                        _wins[_ordered[0]]["pages"][0],
                        _wins[_ordered[1]]["pages"][0],
                        geometry=_geom_fallback,
                    )
                elif len(_ordered) == 1:
                    await resize_browser_window(_wins[_ordered[0]]["pages"][0], geometry=_geom_fallback)
            except Exception as exc:
                logger.debug("⚠️ [WindowSize] resize fallback bỏ qua: %s", exc)
        logger.info("✅ TabPool: đăng ký %s domain từ tab đang mở", len(self._domains))

    def _find_existing_page(self, domain: str, context):
        claimed = {id(e["page"]) for entries in self._domains.values() for e in entries}
        fb_hosts = _url_fb.fallback_hosts(domain)
        for page in context.pages:
            if id(page) in claimed or safe_is_closed(page):
                continue
            try:
                host = _normalize_domain(page.url or "")
                if host == domain or host in fb_hosts:
                    return page
            except Exception:
                continue
        return None

    async def _claim_existing_or_new(self, domain: str) -> dict | None:
        """Reuse an unassigned page, or allocate a tab for an enabled site on demand."""
        if domain not in BROWSER_DOMAINS or not is_domain_enabled(domain):
            return None
        context = await get_or_launch_browser_context("shared")
        page = self._find_existing_page(domain, context)
        manual = page is not None
        if page is None:
            if not Config.AUTO_OPEN_MISSING_TABS:
                return None
            # The reserved tab follows the normal navigation and form setup in
            # submit_code_browser, outside the shared pool setup lock.
            page = await context.new_page()
            logger.debug("🌐 [TabPool] Tự mở tab thiếu cho %s khi có mã", domain)
        else:
            await _setup_page_performance(page, f"existing-{domain}")
        entry = self._new_entry(page, manual=manual)
        self._domains.setdefault(domain, []).append(entry)
        return entry

    async def _new_tab_for_domain(self, domain: str) -> dict:
        entry = await self._claim_existing_or_new(domain)
        if entry is None:
            raise RuntimeError(f"No spare tab for {domain}; check whether the site and automatic tab opening are enabled")
        return entry


    async def acquire(self, domain: str = "", account: str | None = None):
        """Acquire a usable tab, waiting briefly through transient contention."""
        wait_limit = max(0.0, float(getattr(Config, "TAB_ACQUIRE_WAIT_SECONDS", 2.0)))
        deadline = time.monotonic() + wait_limit
        started = time.monotonic()
        retries = 0
        wait_reasons: set[str] = set()
        while True:
            wake = self._event_for(domain)
            wake.clear()
            try:
                result = await self._try_acquire(domain, account=account, wait_reasons=wait_reasons)
            except _NonRetryableTabError:
                logger.info(
                    "[TabDiag] %s acquire=%.0fms | retries=%d | chờ=no_tab | status=unavailable",
                    domain, (time.monotonic() - started) * 1000, retries,
                )
                raise
            except RuntimeError:
                retries += 1
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    logger.info(
                        "[TabDiag] %s acquire=%.0fms | retries=%d | chờ=%s | status=unavailable",
                        domain, (time.monotonic() - started) * 1000, retries,
                        ",".join(sorted(wait_reasons)) or "-",
                    )
                    raise
                try:
                    await asyncio.wait_for(wake.wait(), timeout=min(0.25, remaining))
                except asyncio.TimeoutError:
                    pass
                continue
            elapsed = time.monotonic() - started
            if elapsed > 0.3:
                logger.info(
                    "[TabDiag] %s acquire=%.0fms | retries=%d | chờ=%s | status=ready",
                    domain, elapsed * 1000, retries, ",".join(sorted(wait_reasons)) or "-",
                )
            return result

    async def _try_acquire_named(self, domain: str, account: str | None, wait_reasons: set[str]):
        allowed = self._allowed_panel_accounts[domain]
        wanted = str(account or "").casefold()
        if account and wanted not in allowed:
            raise _NonRetryableTabError(f"Account not configured for '{domain}'")
        entries = self._matching_account_entries(domain, account) if account else [
            e for e in self._domains.get(domain, [])
            if str(e.get("prefilled") or e.get("assigned_account") or "").casefold() in allowed]
        if not entries and account:
            # Không tự mở tab cho panel có tên: tab mới chưa đăng nhập nên không xác nhận
            # được danh tính tài khoản, và khởi động cũng bỏ qua domain này (_uses_named_panels).
            raise _NonRetryableTabError(
                f"Chưa có tab đăng nhập của '{account}' trên {domain}; "
                "mở tab và đăng nhập thủ công rồi chạy lại"
            )
        idle = [e for e in entries if self._entry_idle(e)]
        # Snapshot existing ready state if needed; each reservation below is atomic.
        if _direct_inpage_api_enabled(domain) and len(idle) > 1:
            await asyncio.gather(*(self._read_ready_token(e) for e in idle if not self._has_fresh_cached_token(e)))
        now = time.monotonic()
        idle.sort(key=lambda e: (not self._has_fresh_cached_token(e, now),
                                 float(e.get("token_consumed_at") or 0.0),
                                 float(e.get("last_used") or 0.0)))
        for entry in idle:
            if not self._entry_idle(entry) or entry not in self._domains.get(domain, []):
                continue
            if account and str(entry.get("prefilled") or entry.get("assigned_account") or "").casefold() != wanted:
                continue
            entry["reserved"] = True
            try:
                blocked = (bool(getattr(Config, "TAB_ACQUIRE_PROBE_CLOUDFLARE", False))
                           and domain != "rr88live02.com"
                           and await is_cloudflare_present(entry["page"], domain=domain))
            except BaseException:
                entry["reserved"] = False
                self._notify_available(domain)
                raise
            if blocked:
                entry["reserved"] = False
                wait_reasons.add("verifying")
                continue
            self._touch(entry)
            return entry, entry["page"], entry["lock"]
        wait_reasons.update(reason for entry in entries if (reason := self._tab_wait_reason(entry)))
        raise RuntimeError(f"No available non-blocked tab for domain '{domain}' ({len(entries)} account entries)")

    async def _try_acquire(self, domain: str = "", account: str | None = None, *,
                           wait_reasons: set[str] | None = None):
        domain = domain or "unknown"
        if wait_reasons is None:
            wait_reasons = set()

        if self._forget_closed_tabs(domain):
            wait_reasons.add("closed")
        if domain in self._allowed_panel_accounts:
            return await self._try_acquire_named(domain, account, wait_reasons)
        entries = self._domains.get(domain)
        if not entries:
            async with self._setup_lock:
                entries = self._domains.get(domain)
                if not entries:
                    entry = await self._claim_existing_or_new(domain)
                    entries = self._domains.get(domain, [])
                    if entry is None:
                        raise _NonRetryableTabError(f"No tab for '{domain}'; check whether the site and automatic tab opening are enabled")

        if account:
            bound = self._account_tabs.setdefault(domain, {}).get(str(account))
            if bound is None:
                # A late-created account gets the first unbound slot, without
                # ever stealing a slot already pinned to another account.
                bound_accounts = {id(item) for item in self._account_tabs[domain].values()}
                for candidate in entries:
                    prefilled = candidate.get("prefilled") if candidate.get("manual") else None
                    if (id(candidate) not in bound_accounts and not safe_is_closed(candidate["page"])
                            and (not prefilled or prefilled.casefold() == str(account).casefold())):
                        self._account_tabs[domain][str(account)] = candidate
                        bound = candidate
                        break
            if bound is None:
                wait_reasons.update(reason for entry in entries if (reason := self._tab_wait_reason(entry)))
            if bound is None and len(entries) >= self._max_for(domain):
                # Hết tab trống: nhường tab của tài khoản đã hết lượt hôm nay;
                # nếu không có thì mượn tab rảnh lâu nhất (chỉ đổi tên đăng
                # nhập trong ô username, không mở/đóng tab).
                mapping = self._account_tabs[domain]
                exhausted = self._exhausted.get(domain, set())
                idle_all = [
                    (name, cand) for name, cand in mapping.items()
                    if not cand["lock"].locked() and not cand.get("reserved")
                    and not safe_is_closed(cand["page"])
                    and not _verification_pending(cand["page"])
                ]
                idle_non_manual = [
                    (name, cand) for name, cand in idle_all
                    if not (cand.get("manual") and cand.get("prefilled"))
                ]
                # Site form thường (không khóa phiên đăng nhập như LLwin) cho phép mượn tab rảnh
                # để xoay sang tài khoản thứ 3 (vd kaoboy0123) mà không phải mở tab thứ 3.
                idle = idle_non_manual or (idle_all if not self._uses_named_panels(domain) else [])
                pick = next(((n, c) for n, c in idle if n in exhausted), None)
                if pick is None and idle:
                    pick = min(idle, key=lambda nc: nc[1].get("last_used", 0.0))
                if pick is not None:
                    old_name, cand = pick
                    mapping.pop(old_name, None)
                    mapping[str(account)] = cand
                    cand["prefilled"] = ""
                    cand["manual"] = False
                    bound = cand
                    logger.info(
                        "🔁 [TabPool] %s: tab của '%s'%s chuyển sang '%s'",
                        domain, old_name,
                        " (đã SUCCESS)" if old_name in exhausted else "", account,
                    )
            if (
                bound is None
                and not (bool(getattr(Config, "AUTO_OPEN_MISSING_TABS", True)) and len(entries) < self._max_for(domain))
                and any(candidate.get("manual") and candidate.get("prefilled") for candidate in entries)
            ):
                raise RuntimeError(f"No selected panel for account '{account}' on domain '{domain}'")
            if bound is None and len(entries) >= self._max_for(domain):
                raise RuntimeError(
                    f"No dedicated tab slot for account '{account}' on domain '{domain}'"
                )
            if bound is not None:
                entries = [bound]
            else:
                entries = []

        for entry in entries:
            page = entry["page"]
            if reason := self._tab_wait_reason(entry):
                wait_reasons.add(reason)
                continue
            # Đặt chỗ NGAY (trước mọi await): nếu không, 2 coroutine cùng thấy
            # tab #1 rảnh, cùng chọn nó và xếp hàng trên 1 tab trong khi tab #2
            # ngồi không.
            entry["reserved"] = True
            try:
                # RR88 luôn render Turnstile trong form; widget hiện diện không
                # đồng nghĩa tab bị chặn. Chỉ kiểm tra challenge tự động ở các
                # domain có modal xác minh sau khi bấm submit.
                probe_cf = bool(getattr(Config, "TAB_ACQUIRE_PROBE_CLOUDFLARE", False))
                cf_blocked = (
                    probe_cf
                    and domain != "rr88live02.com"
                    and await is_cloudflare_present(page, domain=domain)
                )
            except BaseException:
                entry["reserved"] = False
                self._notify_available(domain)
                raise
            if cf_blocked:
                entry["reserved"] = False
                wait_reasons.add("verifying")
                continue
            self._touch(entry)
            return entry, page, entry["lock"]

        domain_cap = self._max_for(domain)
        entries = self._domains.get(domain, [])
        if (
            account
            and not self._account_tabs.get(domain, {}).get(str(account))
            and any(e.get("manual") and e.get("prefilled") for e in entries)
        ):
            # Panel do người dùng tự mở và đã đăng nhập: tài khoản chưa có panel thì không mở
            # tab mới (tab mới chưa đăng nhập nên không xác nhận được danh tính tài khoản).
            raise RuntimeError(f"No selected panel for account '{account}' on domain '{domain}'")
        if len(entries) < domain_cap and not (account and self._account_tabs.get(domain, {}).get(str(account))):
            async with self._setup_lock:
                entries = self._domains.get(domain, [])
                # Another coroutine may have created or bound this account while
                # we waited for the setup lock. Probe again without adding a tab.
                if len(entries) >= domain_cap or (account and self._account_tabs.get(domain, {}).get(str(account))):
                    raise RuntimeError(f"Tab setup changed for {domain}; retry acquisition")
                entry = await self._new_tab_for_domain(domain)
                if account:
                    self._account_tabs.setdefault(domain, {})[str(account)] = entry
                entry["reserved"] = True
                self._touch(entry)
                return entry, entry["page"], entry["lock"]

        fallback_entries = entries
        if account:
            bound = self._account_tabs.get(domain, {}).get(str(account))
            if bound is None:
                raise RuntimeError(
                    f"No dedicated tab slot for account '{account}' on domain '{domain}'"
                )
            fallback_entries = [bound]
        for candidate in fallback_entries:
            if candidate is None:
                continue
            if reason := self._tab_wait_reason(candidate):
                wait_reasons.add(reason)
                continue
            candidate["reserved"] = True
            try:
                if (
                    bool(getattr(Config, "TAB_ACQUIRE_PROBE_CLOUDFLARE", False))
                    and domain != "rr88live02.com"
                    and await is_cloudflare_present(candidate["page"], domain=domain)
                ):
                    candidate["reserved"] = False
                    wait_reasons.add("verifying")
                    continue
            except BaseException:
                candidate["reserved"] = False
                self._notify_available(domain)
                raise
            self._touch(candidate)
            return candidate, candidate["page"], candidate["lock"]

        # Không điều hướng tab đang bận hoặc đang xác minh.
        raise RuntimeError(
            f"No available non-blocked tab for domain '{domain}' "
            f"({len(entries)} entries are busy, closed, or under verification)"
        )

    def _forget_closed_tabs(self, domain: str) -> int:
        entries = self._domains.get(domain, [])
        removed = 0
        for entry in list(entries):
            page = entry["page"]
            if not safe_is_closed(page) or entry["lock"].locked() or entry.get("reserved") or _verification_pending(page):
                continue
            entries.remove(entry)
            removed += 1
            _invalidate_page_input_cache(page)
            for key, cached in list(bot_state.account_pages.items()):
                if cached is page:
                    bot_state.account_pages.pop(key, None)
            mapping = self._account_tabs.get(domain, {})
            for account, bound in list(mapping.items()):
                if bound is entry:
                    mapping.pop(account, None)
        if removed:
            if not entries:
                self._domains.pop(domain, None)
                self._rr_idx.pop(domain, None)
            self._notify_available(domain)
        return removed

    async def collect_garbage(self, *, idle_ttl: float = 900.0, min_tabs_per_domain: int = 1) -> dict:
        """Forget closed tabs only; preserve user tabs and active entries."""
        async with self._setup_lock:
            removed = sum(self._forget_closed_tabs(domain) for domain in tuple(self._domains))
        return {"removed": removed, "closed": 0, "remaining": sum(len(v) for v in self._domains.values())}

    async def cleanup_idle_memory(
        self,
        *,
        compact_idle_seconds: float = 120.0,
        reload_idle_seconds: float = 900.0,
        reload_min_gap_seconds: float = 45.0,
        max_reloads_per_pass: int = 1,
        max_compacts_per_pass: int = 2,
        force: bool = False,
    ) -> dict:
        """Release Edge page memory without touching active/manual-verification tabs.

        Normal mode lightly compacts idle tabs, pauses/unloads non-form audio/video,
        clears performance buffers, then asks V8 to collect garbage through CDP.
        Long-idle tabs may be reloaded, but *globally* at most one per watchdog
        pass and with a cooldown between reloads. This avoids the old 4-6 tab
        reload bursts that caused visible Edge CPU/RAM spikes.

        ``force=True`` is used only after the system health monitor reports high
        RAM. It ignores the normal compact cadence, but still never touches a
        locked/reserved/verification tab and still respects the global reload cap.
        """
        now = time.monotonic()
        compacted = 0
        gc_runs = 0
        media_unloaded = 0
        reloaded = 0
        skipped = 0
        max_reloads = max(0, int(max_reloads_per_pass))
        max_compacts = max(1, int(max_compacts_per_pass))
        if force:
            max_compacts = max(max_compacts, 4)
        global_gap = max(5.0, float(reload_min_gap_seconds))
        compact_interval = max(30.0, float(compact_idle_seconds))
        reload_threshold_normal = max(compact_interval, float(reload_idle_seconds))
        pressure_reload_idle = max(
            60.0,
            float(getattr(Config, "TAB_POOL_MEMORY_PRESSURE_RELOAD_IDLE_SECONDS", 300.0)),
        )
        unload_media = bool(getattr(Config, "EDGE_IDLE_UNLOAD_MEDIA", True))

        async def _page_gc(target_page) -> bool:
            session = None
            try:
                session = await target_page.context.new_cdp_session(target_page)
                await session.send("HeapProfiler.collectGarbage")
                return True
            except Exception:
                return False
            finally:
                if session is not None:
                    try:
                        await session.detach()
                    except Exception:
                        pass

        for domain, entries in list(self._domains.items()):
            for entry in entries:
                page = entry.get("page")
                lock = entry.get("lock")
                if (
                    lock is None
                    or lock.locked()
                    or entry.get("reserved")
                    or _verification_pending(page)
                    or safe_is_closed(page)
                ):
                    skipped += 1
                    continue

                idle = now - float(entry.get("last_used", now))
                last_maintenance = float(
                    entry.get("last_memory_maintenance", entry.get("last_used", now))
                )
                due_compact = force or (
                    idle >= compact_interval and now - last_maintenance >= compact_interval
                )
                if not due_compact:
                    continue
                if compacted >= max_compacts and reloaded >= max_reloads:
                    # Leave remaining due tabs for the next watchdog pass.
                    continue

                entry["reserved"] = True
                try:
                    # Never disturb a live Cloudflare/Turnstile challenge.
                    try:
                        if await is_cloudflare_present(page, domain=domain):
                            skipped += 1
                            continue
                    except Exception:
                        skipped += 1
                        continue

                    last_reload = float(
                        entry.get("last_memory_reload", entry.get("last_used", now))
                    )
                    reload_threshold = (
                        min(reload_threshold_normal, pressure_reload_idle)
                        if force
                        else reload_threshold_normal
                    )
                    can_reload = (
                        reloaded < max_reloads
                        and idle >= reload_threshold
                        and now - last_reload >= reload_threshold
                        and now - self._last_memory_reload_global >= global_gap
                    )
                    if can_reload:
                        try:
                            await page.reload(
                                wait_until="domcontentloaded",
                                timeout=int(getattr(Config, "PAGE_NAVIGATION_TIMEOUT", 10000)),
                            )
                            await _close_unwanted_popups(page)
                            maintenance_at = time.monotonic()
                            entry["last_memory_maintenance"] = maintenance_at
                            entry["last_memory_reload"] = maintenance_at
                            self._last_memory_reload_global = maintenance_at
                            reloaded += 1
                            continue
                        except Exception as exc:
                            logger.debug("⚠️ [TabPool-Memory] reload %s lỗi: %s", domain, exc)

                    if compacted >= max_compacts:
                        continue

                    try:
                        stats = await page.evaluate(
                            """
                            (unloadMedia) => {
                                let removed = 0;
                                let media = 0;
                                const transient = [
                                    '.toast', '[class*="toast" i]', '[class*="snackbar" i]',
                                    '[role="alert"]', '[role="status"]'
                                ];
                                for (const selector of transient) {
                                    for (const el of document.querySelectorAll(selector)) {
                                        if (el && !el.matches('input,textarea,form') &&
                                            !el.closest('form,[role="dialog"],[class*="captcha" i],[class*="turnstile" i]')) {
                                            el.remove();
                                            removed++;
                                        }
                                    }
                                }
                                if (unloadMedia) {
                                    for (const el of document.querySelectorAll('video,audio')) {
                                        if (el.closest('form,[role="dialog"],[class*="captcha" i],[class*="turnstile" i]')) continue;
                                        try { el.pause(); } catch (_) {}
                                        try { el.autoplay = false; el.preload = 'none'; } catch (_) {}
                                        try {
                                            // Preserve source in data-* only for diagnostics; normal navigation/reload
                                            // reconstructs the original DOM. Emptying sources releases decoder/buffer RAM.
                                            if (el.currentSrc || el.getAttribute('src')) {
                                                el.dataset.autobotMediaSrc = el.currentSrc || el.getAttribute('src') || '';
                                            }
                                            el.removeAttribute('src');
                                            for (const src of el.querySelectorAll('source')) {
                                                if (src.getAttribute('src')) src.dataset.autobotMediaSrc = src.getAttribute('src');
                                                src.removeAttribute('src');
                                            }
                                            el.load();
                                            media++;
                                        } catch (_) {}
                                    }
                                }
                                try { performance.clearResourceTimings(); } catch (_) {}
                                try { performance.clearMarks(); performance.clearMeasures(); } catch (_) {}
                                return {removed, media};
                            }
                            """,
                            unload_media,
                        )
                        media_unloaded += int((stats or {}).get("media", 0) or 0)
                        if await _page_gc(page):
                            gc_runs += 1
                        entry["last_memory_maintenance"] = time.monotonic()
                        compacted += 1
                    except Exception as exc:
                        entry["last_memory_maintenance"] = time.monotonic()
                        logger.debug("⚠️ [TabPool-Memory] compact %s lỗi: %s", domain, exc)
                finally:
                    entry["reserved"] = False
                    self._notify_available(domain)
        return {
            "compacted": compacted,
            "gc": gc_runs,
            "media_unloaded": media_unloaded,
            "reloaded": reloaded,
            "skipped": skipped,
            "pressure": bool(force),
        }


_tab_pool: TabPool | None = None


def _check_edge_cdp_port_reachable(port: int, timeout: float = 1.5) -> bool:
    import socket
    try:
        host = getattr(Config, "EDGE_CDP_HOST", "127.0.0.1")
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


async def _check_edge_cdp_port_reachable_async(port: int, timeout: float = 1.5) -> bool:
    """Chạy socket.create_connection ngoài event loop để probe CDP không block."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None, _check_edge_cdp_port_reachable, port, timeout
    )


async def preload_browsers_and_accounts(account_targets: list):
    """account_targets: danh sách item {"key","domain","target_url","accounts"}
    ĐÃ ĐƯỢC LỌC SẴN chỉ gồm domain đang bật thuộc BROWSER_DOMAINS — main_script.py
    tính toán và truyền vào (dùng chung build_unique_account_targets())."""
    global _tab_pool

    if not account_targets:
        logger.info("ℹ️ [Browser] Không có kênh nào thuộc domain trình duyệt đang bật — bỏ qua preload")
        return

    pool_size = max(1, min(10, int(getattr(Config, "TAB_POOL_SIZE", 3) or 3)))

    domain_channel_count: dict = {}
    for item in account_targets:
        d = item["domain"]
        domain_channel_count[d] = domain_channel_count.get(d, 0) + 1

    domain_tab_cap = max(1, int(getattr(Config, "MAX_TAB_PER_DOMAIN_CAP", 5)))
    per_domain_overrides = {}
    for d, count in domain_channel_count.items():
        # Apply the cap to every configured domain. Without this override,
        # TAB_POOL_SIZE could accidentally allow many tabs for domains that
        # have fewer configured account targets than the global pool size.
        profile_slots = int(_site_profile_value(d, "tab_slots", domain_tab_cap))
        if d == "llwincode.com":
            profile_slots = max(profile_slots, domain_panel_limit(d))
        elif d == "tangquaqq88.com":
            profile_slots = min(
                profile_slots,
                max(1, int(getattr(Config, "QQ88_PARALLEL_SLOTS", 2))),
            )
        account_capacity = min(2, count)
        per_domain_overrides[d] = min(
            domain_tab_cap, max(1, profile_slots), domain_panel_limit(d),
            max(1, account_capacity * (2 if same_account_parallel_slots(d) else 1)),
        )

    _tab_pool = TabPool(max_per_domain=pool_size, per_domain_overrides=per_domain_overrides)

    domain_url_map: dict = {}
    domain_accounts: dict[str, list[str]] = {}
    for item in account_targets:
        d = item["domain"]
        if d not in domain_url_map:
            domain_url_map[d] = item["target_url"]
        for account in item.get("accounts", []) or []:
            username = str(account.get("username", "")).strip() if isinstance(account, dict) else str(account).strip()
            if username and username not in domain_accounts.setdefault(d, []):
                domain_accounts[d].append(username)

    _tab_pool._saved_domain_url_map = dict(domain_url_map)
    _tab_pool._saved_domain_accounts = {k: list(v) for k, v in domain_accounts.items()}

    for item in account_targets:
        key = item.get("key", item["domain"])
        bot_state.context_locks[key] = asyncio.Lock()
        bot_state.cf_verified[key] = True
        bot_state.submission_count[key] = 0

    site_count = len({item.get("domain") for item in account_targets if item.get("domain")})
    logger.info(
        "✅ [Browser] %s target domain+tài khoản (%s site trình duyệt) đăng ký xong",
        len(account_targets),
        site_count,
    )

    cdp_port = getattr(Config, "EDGE_CDP_PORT", 9222)
    cdp_ready = await _check_edge_cdp_port_reachable_async(cdp_port)
    if not cdp_ready:
        max_retries = 7
        for attempt in range(1, max_retries + 1):
            logger.info(f"⏳ [Edge-CDP] Cổng {cdp_port} chưa phản hồi — thử lại ({attempt}/{max_retries}, mỗi 2s)...")
            await asyncio.sleep(2.0)
            if await _check_edge_cdp_port_reachable_async(cdp_port):
                cdp_ready = True
                break

    if cdp_ready:
        logger.info(f"✅ [Edge-CDP] Cổng {cdp_port} đang mở — Edge sẵn sàng nhận kết nối")
        try:
            await _tab_pool.init(domain_url_map=domain_url_map, domain_accounts=domain_accounts)
            logger.info(f"✅ [TabPool] Đã gán tab riêng cho {len(domain_url_map)} domain")
        except Exception as e:
            logger.warning(f"⚠️ [TabPool] Không init được ngay lúc preload ({e}) — sẽ tự thử lại kiểu lazy")
    else:
        # Keep the pool so it can recover and acquire a tab on a later retry.
        logger.error(
            f"❌ [Edge-CDP] Cổng {cdp_port} KHÔNG phản hồi — Edge CHƯA chạy ở chế độ debug! "
            f"Các submit sẽ fail-fast cho tới khi Edge được khởi động đúng chế độ debug."
        )


# ============================================================
# PAGE CLEAN-UP AFTER SUBMIT
# ============================================================
async def _wait_for_form_inputs_ready(page, domain: str, timeout_s: float = 5.0):
    """Chờ trang SPA (như llwincode.com) dựng xong ô nhập code sau reload."""
    deadline = time.monotonic() + max(0.2, float(timeout_s))
    username_input = None
    code_input = None
    while not safe_is_closed(page):
        username_input, code_input = await find_input_fields(page, cache_key=None, domain=domain)
        if code_input is not None:
            return username_input, code_input
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.10)
    return username_input, code_input


async def _reload_page_and_refill(page, domain: str, target_url: str, key: str):
    try:
        edge_restore()
        await _goto_domain_with_fallback(
            page,
            domain,
            target_url,
            timeout_ms=int(float(_site_profile_value(
                domain,
                "navigation_timeout_seconds",
                float(getattr(Config, "PAGE_NAVIGATION_TIMEOUT", 10000)) / 1000.0,
            )) * 1000),
        )
        if domain in ("livemm88.net", "rr88live02.com"):
            await open_mm88_code_form(page)
        await open_site_form_if_needed(page, domain)
        settle = float(_site_profile_value(
            domain,
            "form_settle_seconds",
            getattr(Config, "MM88_FORM_SETTLE_SECONDS", 0.05)
            if domain == "livemm88.net"
            else getattr(Config, "FORM_SETTLE_SECONDS", 0.03),
        ))
        await asyncio.sleep(max(0.02, settle))
        # Chờ ô nhập code thực sự hiện trên DOM (thoát ngay 0ms nếu đã sẵn sàng,
        # tránh trả tab khi SPA như llwincode.com còn đang hydrate gây SITE_UI_CHANGED).
        wait_inputs_s = 6.0 if domain == "llwincode.com" else 2.5
        username_input, _code_input = await _wait_for_form_inputs_ready(
            page, domain, timeout_s=wait_inputs_s
        )
        await scroll_to_input_fields(page)
        await _close_unwanted_popups(page)
        # Khôi phục tên tài khoản trên ô username nếu sau reload bị trống
        expected_user = key.split("|", 1)[1].strip() if "|" in str(key or "") else ""
        if username_input is not None and expected_user:
            try:
                cur_val = await page.evaluate("(el) => (el && el.value || '').trim()", username_input)
                if not cur_val:
                    await page.evaluate(REACT_FILL_JS, [username_input, expected_user])
            except Exception:
                pass
        _invalidate_page_input_cache(page)
        return True
    except Exception as e:
        logger.warning(f"⚠️ [{domain}] Lỗi reload trang sau submit: {e}")
        return False


async def _quick_clean_page(page, key: str, domain: str = "") -> bool:
    try:
        # Đóng popup kết quả bằng nút đã biết TRƯỚC (Đồng ý / Tiếp tục / Xác
        # nhận). Trước đây các nút này không nằm trong danh sách từ khoá nên
        # popup bị coi là "kẹt" và MỖI LẦN submit đều bị reload cả trang.
        dismissed = {"clicked": 0, "remaining": 0}
        profile = get_site_profile(domain) if domain else None
        targeted_dismiss = bool(
            profile and (profile.popup_dismiss_selectors or profile.popup_dismiss_texts)
        )
        if domain:
            dismissed = await _dismiss_result_popup(page, domain)
        # Site có selector popup chính xác (XX88/RR88/...) không cần quét lại
        # toàn DOM ngay sau đó. Nếu selector vẫn báo popup còn tồn tại thì mới
        # chạy fallback generic. _wake_tab_for_submit vẫn có một lớp dọn dự phòng.
        popup_state = {"closed": 0, "stuck": False}
        if not targeted_dismiss or dismissed.get("remaining"):
            popup_state = await _close_unwanted_popups(page)
        # Nút đóng đã biết mà popup vẫn còn (vd xx88: popup không có class
        # modal/popup nên _close_unwanted_popups không nhìn thấy) -> escalate.
        if dismissed.get("remaining"):
            logger.debug(f"⚠️ [{key}] Popup kết quả còn sau khi bấm nút đóng — escalate reload")
            return False
        if popup_state.get("stuck"):
            # Riêng LLwin: toast thông báo tự tắt không che form; thử nhấn Escape và kiểm tra
            # nếu ô nhập vẫn sẵn sàng & không kẹt GoCaptcha thì KHÔNG reload cả SPA (tránh đơ 4-6s!).
            if domain == "llwincode.com":
                try:
                    await asyncio.wait_for(page.keyboard.press("Escape"), timeout=0.6)
                    await asyncio.sleep(0.10)
                except Exception:
                    pass
                still_verify = await _llwin_verification_visible(page)
                if not still_verify:
                    try:
                        _, c_inp = await find_input_fields(page, cache_key=None, domain=domain)
                    except Exception:
                        c_inp = None
                    if c_inp is not None:
                        popup_state["stuck"] = False
            if popup_state.get("stuck"):
                logger.debug(f"⚠️ [{key}] Popup còn cứng đầu sau quick-clean — escalate reload")
                return False
        await page.evaluate(
            """
            () => {
                const inputs = document.querySelectorAll('input:not([type="hidden"])');
                for (const inp of inputs) {
                    try {
                        const placeholder = (inp.placeholder || '').toLowerCase();
                        const isUsername = placeholder.includes('tài khoản')
                            || placeholder.includes('tên người dùng')
                            || placeholder.includes('tai khoan')
                            || placeholder.includes('ten nguoi dung')
                            || inp.id === 'account-code'
                            || inp.name === 'username';
                        if (isUsername && (inp.value || '').trim()) continue;
                        const proto = inp.tagName === 'TEXTAREA'
                            ? window.HTMLTextAreaElement.prototype
                            : window.HTMLInputElement.prototype;
                        const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
                        setter.call(inp, '');
                        inp.dispatchEvent(new Event('input', {bubbles: true}));
                        inp.dispatchEvent(new Event('change', {bubbles: true}));
                    } catch (e) {}
                }
            }
            """
        )
        return True
    except Exception as e:
        logger.debug(f"⚠️ [{key}] Quick-clean lỗi: {e}")
        return False


async def _clean_page_after_submit(page, domain: str, target_url: str, key: str, force_full: bool = False):
    count = bot_state._submits_since_full_reload.get(key, 0) + 1
    threshold = int(_site_profile_value(
        domain,
        "full_reload_every",
        getattr(Config, "FULL_RELOAD_EVERY_N", 100),
    ))

    if not force_full and count < threshold:
        ok = await _quick_clean_page(page, key, domain)
        if ok:
            bot_state._submits_since_full_reload[key] = count
            return True

    bot_state._submits_since_full_reload[key] = 0
    return await _reload_page_and_refill(page, domain, target_url, key)


# ============================================================
# SUBMIT (bản trình duyệt) — điểm vào chính của module này
# ============================================================
def _page_matches_target(page_url: str, target_url: str, domain: str = "") -> bool:
    """Wrapper: tab đang ở link dự phòng đang dùng vẫn được coi là khớp."""
    try:
        if domain and _url_fb.is_fallback_page(domain, page_url, target_url):
            return True
    except Exception:
        pass
    return _page_matches_target_base(page_url, target_url, domain)


async def _goto_domain_with_fallback(page, domain: str, target_url: str, *, timeout_ms: int) -> str:
    """Mở link đích; RR88/MM88 học redirect sau fingerprint.

    PATCH_MARKER_2026-12-15-url-auto-learn
    """
    return await _url_fb.goto_candidate_urls(
        page,
        domain,
        target_url,
        timeout_ms=timeout_ms,
        open_form=open_mm88_code_form if domain in ("livemm88.net", "rr88live02.com") else None,
        log=logger,
    )


async def submit_code_browser(
    user: str, code: str, target_url: str, systems: dict, *, sync_expected: int = 1, skip_direct_api: bool = False
) -> dict:
    """Serialize form mutations for one ``(domain, account)`` pair.

    A page keeps the username and code in shared DOM state. Without this
    outer lock, two fanout tasks for the same account can overwrite each
    other's inputs between fill and click, producing validation errors.
    """
    return await _submit_code_browser_locked(
        user, code, target_url, systems, sync_expected=sync_expected, skip_direct_api=skip_direct_api
    )


def _is_decisive_result(text: str) -> bool:
    """Text đủ rõ để kết luận (thành công / thất bại / rate-limit / captcha). Text mơ hồ
    hoặc rỗng → vẫn phải đối chiếu DOM, không được coi là kết quả."""
    if not text:
        return False
    return classify_result(text) in (
        ResultStatus.SUCCESS_POINTS,
        ResultStatus.SUCCESS_NO_POINTS,
        ResultStatus.FAILED,
        ResultStatus.RATE_LIMITED,
        ResultStatus.ACCOUNT_LIMIT,
        ResultStatus.CAPTCHA_EXPIRED,
    )


async def _resolve_result(
    api_fut, dom_coro, api_pending=None, *, prefer_api_points=False, api_deadline=None,
) -> str:
    """Chạy đua response API (api_fut, có thể None) với quét DOM (dom_coro).

    - API có kết quả RÕ RÀNG trước → dùng ngay, huỷ quét DOM (tiết kiệm thời gian).
    - DOM xong trước → dùng DOM; nếu DOM chỉ ra text rác/mơ hồ ("Close"…) thì
      cho API đang xử lý thêm tối đa 1s để trả kết quả hoặc dùng ngân sách riêng của site.
      XX88 cũng chờ JSON khi popup báo thành công nhưng chưa có số điểm.
    - API không bao giờ tới → không chặn: DOM vẫn chạy hết nhịp của nó.
    """
    if api_fut is None:
        return await dom_coro
    dom_task = asyncio.ensure_future(dom_coro)
    try:
        await asyncio.wait({api_fut, dom_task}, return_when=asyncio.FIRST_COMPLETED)
        if api_fut.done() and _is_decisive_result(api_fut.result()):
            return api_fut.result()
        text = await dom_task
        waiting_for_points = prefer_api_points and classify_result(text) == ResultStatus.SUCCESS_NO_POINTS
        if ((waiting_for_points or not _is_decisive_result(text)) and not api_fut.done()
                and (api_pending is None or api_pending())):
            wait_seconds = 1.0 if api_deadline is None else api_deadline - time.perf_counter()
            if wait_seconds > 0:
                try:
                    await asyncio.wait_for(asyncio.shield(api_fut), timeout=wait_seconds)
                except TimeoutError:
                    pass
        if api_fut.done() and _is_decisive_result(api_fut.result()):
            return api_fut.result()
        return text
    finally:
        if not dom_task.done():
            dom_task.cancel()
        await asyncio.gather(dom_task, return_exceptions=True)



# ============================================================
# DIRECT IN-PAGE API + SAFE TURNSTILE-FRESH (v4.7)
# ============================================================
_DIRECT_API_SPECS_PATH = Path("data/direct_api_specs.json")
_DIRECT_API_EXCLUDED_DOMAINS = frozenset({"tangquaqq88.com", "hi88-freecode.pages.dev", "llwincode.com"})
_DIRECT_API_DEFAULT_SPECS: dict[str, dict] = {
    "xx88code.com": {
        "url": XX88_RESULT_ENDPOINT,
        "method": "POST",
        "user_field": "username",
        "code_field": "code",
        "token_field": "captchaToken",
        "extra": {},
    },
    "rr88live02.com": {
        "url": "https://api.rr88code.com/codes/use-code-public",
        "method": "POST",
        "user_field": "username",
        "code_field": "code",
        "token_field": "captchaToken",
        "extra": {},
    },
}


def _load_direct_api_specs() -> dict[str, dict]:
    specs = {k: dict(v) for k, v in _DIRECT_API_DEFAULT_SPECS.items()}
    try:
        if _DIRECT_API_SPECS_PATH.exists():
            saved = json.loads(_DIRECT_API_SPECS_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for dom, item in saved.items():
                    if isinstance(item, dict) and item.get("url") and item.get("code_field"):
                        specs[str(dom).lower()] = dict(item)
    except Exception:
        pass
    return specs


_DIRECT_API_SPECS: dict[str, dict] = _load_direct_api_specs()


def _save_direct_api_specs() -> None:
    try:
        _DIRECT_API_SPECS_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _DIRECT_API_SPECS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(_DIRECT_API_SPECS, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, _DIRECT_API_SPECS_PATH)
    except Exception as exc:
        logger.debug("⚠️ [DirectAPI] không lưu được specs: %s", exc)


def _direct_inpage_api_enabled(domain: str) -> bool:
    if not domain or domain in _DIRECT_API_EXCLUDED_DOMAINS:
        return False
    if not bool(getattr(Config, "DIRECT_INPAGE_API_ENABLED", True)):
        return False
    disabled_raw = str(getattr(Config, "DIRECT_INPAGE_API_DISABLED_DOMAINS", "") or "")
    disabled = {d.strip().lower() for d in disabled_raw.split(",") if d.strip()}
    return domain.lower() not in disabled


def _learn_direct_api_from_request(domain: str, request, expected_user: str, expected_code: str) -> bool:
    """Tự học endpoint + schema JSON từ chính request POST của trang ở lượt submit thường."""
    if not _direct_inpage_api_enabled(domain):
        return False
    try:
        if str(request.method or "").upper() != "POST":
            return False
        raw_body = request.post_data
        if not raw_body:
            return False
        payload = json.loads(raw_body)
        if not isinstance(payload, dict):
            return False
    except Exception:
        return False

    exp_code = str(expected_code or "").strip().upper()
    exp_user = str(expected_user or "").strip().lower()
    if not exp_code:
        return False

    code_field = None
    user_field = None
    token_field = None
    extra: dict = {}

    for k, v in payload.items():
        if isinstance(v, str):
            val_s = v.strip()
            if code_field is None and val_s.upper() == exp_code:
                code_field = k
                continue
            if user_field is None and exp_user and val_s.lower() == exp_user:
                user_field = k
                continue
            if token_field is None and (
                len(val_s) > 25 and any(h in k.lower() for h in ("captcha", "turnstile", "token", "cf"))
            ):
                token_field = k
                continue
        extra[k] = v

    if not code_field:
        return False

    url = str(request.url or "").strip()
    if not url.startswith("https://"):
        return False
    spec = {
        "url": url,
        "method": "POST",
        "user_field": user_field,
        "code_field": code_field,
        "token_field": token_field,
        "extra": extra,
    }
    prev = _DIRECT_API_SPECS.get(domain)
    if prev != spec:
        _DIRECT_API_SPECS[domain] = spec
        _save_direct_api_specs()
        logger.info(
            "🧠 [DirectAPI|%s] Đã tự học API thành công: POST %s (user=%s, code=%s, token=%s) — từ lượt sau bắn thẳng API!",
            domain, url, user_field or "-", code_field, token_field or "-",
        )
    try:
        from hybrid_token_harvester import register_learned_api_config
        register_learned_api_config(
            domain,
            url=url,
            field_user=user_field or "",
            field_code=code_field,
            field_token=token_field or "",
            content_type="json",
            extra_body=extra,
        )
    except Exception:
        pass
    return True


_READ_TURNSTILE_STATE_JS = r"""
() => {
    let token = '';
    try {
        if (window.turnstile && typeof window.turnstile.getResponse === 'function') {
            const r = window.turnstile.getResponse();
            if (typeof r === 'string' && r.trim().length > 20) token = r.trim();
        }
    } catch (_) {}
    if (!token) {
        const nodes = document.querySelectorAll(
            'input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"], [data-cf-turnstile-response]'
        );
        for (const el of nodes) {
            const v = String(el.value || el.textContent || el.getAttribute('data-cf-turnstile-response') || '').trim();
            if (v.length > 20) { token = v; break; }
        }
    }
    const hasWidget = Boolean(document.querySelector(
        "iframe[src*='turnstile'], iframe[src*='challenges.cloudflare.com'], .cf-turnstile, [data-sitekey], "
        + "input[name='cf-turnstile-response'], textarea[name='cf-turnstile-response']"
    ));
    return {hasWidget, token};
}
"""

_SOFT_RESET_TURNSTILE_JS = r"""
() => {
    let acted = false;
    try {
        if (window.turnstile && typeof window.turnstile.reset === 'function') {
            window.turnstile.reset();
            acted = true;
        }
    } catch (_) {}
    try {
        const nodes = document.querySelectorAll(
            'input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"]'
        );
        for (const el of nodes) {
            if (el.value) el.value = '';
        }
    } catch (_) {}
    return acted;
}
"""

_DIRECT_FETCH_JS = r"""
async ([url, payload, timeoutMs, credMode]) => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort('direct_api_timeout'), Math.max(2000, timeoutMs));
    const t0 = performance.now();
    const doFetch = async (mode) => {
        const res = await fetch(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'Accept': 'application/json, text/plain, */*' },
            body: JSON.stringify(payload),
            credentials: mode,
            signal: controller.signal,
        });
        const text = await res.text();
        return { ok: true, status: res.status, text, ms: performance.now() - t0, usedCreds: mode };
    };
    const firstMode = credMode === 'omit' ? 'omit' : 'include';
    try {
        return await doFetch(firstMode);
    } catch (err) {
        const msg = String((err && err.message) || err || 'fetch_error');
        if (firstMode === 'include' && !controller.signal.aborted && /failed to fetch|cors|network/i.test(msg)) {
            try {
                return await doFetch('omit');
            } catch (err2) {
                return { ok: false, error: String((err2 && err2.message) || err2 || msg), ms: performance.now() - t0 };
            }
        }
        return { ok: false, error: msg, ms: performance.now() - t0 };
    } finally {
        clearTimeout(timer);
    }
}
"""


async def _soft_reset_turnstile(page) -> bool:
    try:
        return bool(await asyncio.wait_for(page.evaluate(_SOFT_RESET_TURNSTILE_JS), timeout=1.5))
    except Exception:
        return False


def _format_direct_api_body(domain: str, status_code: int, raw_text: str) -> str:
    if status_code == 429:
        return "HTTP 429"
    is_xx88 = domain == "xx88code.com"
    try:
        payload = json.loads(raw_text)
    except Exception:
        return (raw_text or "").strip()[:4000]

    xx88_data = payload.get("data") if is_xx88 and isinstance(payload, dict) else None
    xx88_points = xx88_data.get("pointsAdded") if isinstance(xx88_data, dict) else None
    preferred_keys = ("message", "msg", "error", "detail", "result", "status", "content", "description")
    parts: list[str] = []

    def collect(value, depth: int = 0) -> None:
        if value is None or depth > 3:
            return
        if isinstance(value, dict):
            for key in preferred_keys:
                if key in value:
                    collect(value[key], depth + 1)
            for key, item in value.items():
                if value is xx88_data and key == "pointsAdded":
                    continue
                if key not in preferred_keys:
                    collect(item, depth + 1)
        elif isinstance(value, (list, tuple)):
            for item in value[:20]:
                collect(item, depth + 1)
        elif isinstance(value, (str, int, float, bool)):
            s = str(value).strip()
            if s and s not in parts:
                parts.append(s)

    collect(payload)
    text = " ".join(parts)[:4000]
    if is_xx88 and classify_result(text) in (ResultStatus.SUCCESS_POINTS, ResultStatus.SUCCESS_NO_POINTS):
        if not 200 <= status_code < 300:
            return ""
        if type(xx88_points) is int and xx88_points >= 0:
            return f"Sử dụng code thành công! Đã cộng {xx88_points} điểm" if xx88_points else "Sử dụng code thành công!"
    return text


async def _wait_fresh_turnstile_token(
    page, domain: str, tab_entry: dict, timeout_s: float, *, require_token: bool = True
) -> tuple[bool, str]:
    """Đọc token Turnstile tươi chưa dùng; nếu require_token=True thì không thoát sớm khi widget chưa mount."""
    consumed: set[str] = tab_entry.setdefault("consumed_tokens", set())
    if len(consumed) > 128:
        keep = set(list(consumed)[-64:])
        consumed.clear()
        consumed.update(keep)
    holder = {"has_widget": False, "token": ""}

    async def _probe() -> bool:
        try:
            st = await asyncio.wait_for(page.evaluate(_READ_TURNSTILE_STATE_JS), timeout=1.5)
        except Exception:
            return False
        if not isinstance(st, dict):
            return False
        holder["has_widget"] = bool(st.get("hasWidget"))
        tok = str(st.get("token") or "").strip()
        if tok and tok[:48] not in consumed:
            holder["token"] = tok
            tab_entry["last_token"] = tok[:48]
            tab_entry.setdefault("token_seen_at", time.monotonic())
            return True
        if not require_token and not holder["has_widget"]:
            return True
        return False

    if await _probe():
        return holder["has_widget"], holder["token"]

    if _tab_awake is not None and _tab_awake.hop_enabled():
        await _tab_awake.hop_until(
            page,
            domain,
            _probe,
            budget_s=max(0.5, float(timeout_s)),
            tag="direct-api",
        )
        return holder["has_widget"], holder["token"]

    deadline = time.monotonic() + max(0.0, float(timeout_s))
    poll = max(0.05, float(getattr(Config, "CF_POLL_INTERVAL", 0.10)))
    while time.monotonic() < deadline:
        await asyncio.sleep(poll)
        if await _probe():
            return holder["has_widget"], holder["token"]
    return holder["has_widget"], holder["token"]



# ============================================================
# IN-PAGE TURNSTILE TOKEN POOL (cho 4 site xả nhiều mã: XX88, V79, E39, B33)
# ============================================================
_DEFAULT_TOKEN_POOL_DOMAINS = "rr88live02.com,xx88code.com,gg88live.tv,livemm88.net,b33code.net,e39code.com,v79code.com"
_TOKEN_POOL: dict[str, list[tuple[str, float]]] = {}


def _token_pool_domains() -> frozenset[str]:
    raw = str(os.getenv("TOKEN_POOL_DOMAINS", _DEFAULT_TOKEN_POOL_DOMAINS) or "")
    return frozenset(d.strip().lower() for d in raw.split(",") if d.strip())


def _token_pool_target_size() -> int:
    try:
        default_sz = int(getattr(Config, "HYBRID_HARVESTER_TARGET_TOKENS", 8) or 8)
        return max(1, min(16, int(os.getenv("TOKEN_POOL_TARGET_SIZE", str(default_sz)) or str(default_sz))))
    except (TypeError, ValueError):
        return 8


def _token_pool_ttl() -> float:
    try:
        return max(60.0, min(260.0, float(os.getenv("TOKEN_POOL_TTL_SECONDS", "220") or "220")))
    except (TypeError, ValueError):
        return 220.0


def _token_pool_reset_cooldown() -> float:
    try:
        return max(1.5, float(os.getenv("TOKEN_POOL_RESET_COOLDOWN_SECONDS", "3.0") or "3.0"))
    except (TypeError, ValueError):
        return 3.0


def _token_pool_prune(domain: str, now: float | None = None) -> list[tuple[str, float]]:
    now = time.monotonic() if now is None else now
    ttl = _token_pool_ttl()
    items = _TOKEN_POOL.get(domain, [])
    fresh = [(tok, ts) for tok, ts in items if len(tok) > 20 and 0 <= (now - ts) < ttl]
    _TOKEN_POOL[domain] = fresh
    return fresh


def _token_pool_size(domain: str) -> int:
    return len(_token_pool_prune(domain))


def _token_pool_push(domain: str, token: str, now: float | None = None) -> bool:
    if not token or len(token) <= 20:
        return False
    now = time.monotonic() if now is None else now
    items = _token_pool_prune(domain, now)
    prefix = token[:48]
    if any(t[:48] == prefix for t, _ in items):
        return False
    target = _token_pool_target_size()
    items.append((token, now))
    if len(items) > target + 2:
        del items[: len(items) - (target + 2)]
    return True


def _token_pool_pop(domain: str, consumed_set: set[str] | None = None) -> str:
    items = _token_pool_prune(domain)
    consumed = consumed_set or set()
    # Lấy token còn hạn (FIFO để token cũ hơn dùng trước khi hết hạn)
    while items:
        tok, _ts = items.pop(0)
        if tok[:48] not in consumed:
            return tok
    return ""


async def _try_direct_inpage_api_submit(
    *,
    page,
    tab_entry: dict,
    domain: str,
    target_url: str,
    user: str,
    code: str,
    key: str,
    systems: dict,
    start_time: float,
    submit_perf_start: float,
    timings: dict,
) -> dict | None:
    """Thử bắn thẳng API trong ngữ cảnh trang Edge. Trả dict kết quả nếu đã xử lý xong, hoặc None để rơi về luồng form."""
    if not _direct_inpage_api_enabled(domain):
        return None
    spec = _DIRECT_API_SPECS.get(domain)
    if not spec or not spec.get("url") or not spec.get("code_field"):
        return None

    # Đọc trực tiếp tên tài khoản đang điền trên ô nhập của tab Edge
    try:
        _prof = get_site_profile(domain)
        _u_sels = list(_prof.username_selectors) if _prof else []
        _live_user = await asyncio.wait_for(
            page.evaluate(
                """(sels) => {
                    for (const sel of sels) {
                        try {
                            const el = document.querySelector(sel);
                            if (el && (el.value || '').trim()) return el.value.trim();
                        } catch (_) {}
                    }
                    return '';
                }""",
                _u_sels,
            ),
            timeout=0.5,
        )
        _live_user = str(_live_user or "").strip()
        if _live_user:
            if (_tab_pool is not None and domain in _tab_pool._allowed_panel_accounts
                    and _live_user.casefold() != str(user).casefold()):
                return {"success": False, "message": "Panel account changed; refresh required",
                        "_infra_failure": True, "dispatched": False}
            user = _live_user
            key = f"{domain}|{user}"
            tab_entry["prefilled"] = _live_user
    except Exception:
        pass

    cf_start = time.perf_counter()
    token = ""
    used_pooled_token = False
    if spec.get("token_field"):
        consumed_set = tab_entry.setdefault("consumed_tokens", set())
        pooled_tok = _token_pool_pop(domain, consumed_set) if domain in _token_pool_domains() else ""
        cached_tok = "" if pooled_tok else str(tab_entry.pop("cached_token", "") or "")
        tok_age = time.monotonic() - float(tab_entry.get("token_seen_at", 0.0) or 0.0)
        if pooled_tok:
            token = pooled_tok
            used_pooled_token = True
            timings["cf_wait_ms"] = 0.0
        elif cached_tok and len(cached_tok) > 20 and cached_tok[:48] not in consumed_set and tok_age < 230.0:
            token = cached_tok
            timings["cf_wait_ms"] = 0.0
        else:
            wait_s = max(
                float(getattr(Config, "DIRECT_API_TURNSTILE_WAIT_SECONDS", 6.5)),
                float(getattr(Config, "XX88_TURNSTILE_READY_TIMEOUT_SECONDS", 4.0)),
            )
            if domain == "rr88live02.com":
                wait_s = max(wait_s, float(getattr(Config, "TAB_HOP_RR88_BUDGET_SECONDS", 3.0)))
            _has_widget, token = await _wait_fresh_turnstile_token(
                page, domain, tab_entry, wait_s, require_token=True
            )
            timings["cf_wait_ms"] = round((time.perf_counter() - cf_start) * 1000.0, 2)
        if not token:
            now_mono = time.monotonic()
            if now_mono - float(tab_entry.get("last_soft_reset_at", 0.0)) >= 8.0:
                await _soft_reset_turnstile(page)
                tab_entry["last_soft_reset_at"] = now_mono
            misses = int(tab_entry.get("direct_token_miss", 0)) + 1
            tab_entry["direct_token_miss"] = misses
            if misses >= 2:
                tab_entry["direct_token_miss"] = 0
                logger.warning(
                    "↩️ [DirectAPI|%s|%s] Thiếu token %s lần liên tiếp — rơi về luồng form cho %s",
                    domain, user, misses, code,
                )
                return None
            logger.warning(
                "⏸️ [DirectAPI|%s|%s] Chưa có token Turnstile tươi sau %.1fs — defer %s",
                domain, user, wait_s, code,
            )
            timings["total_submit_ms"] = round((time.perf_counter() - submit_perf_start) * 1000.0, 2)
            return {
                "success": False,
                "message": f"{domain} Turnstile token not ready",
                "status": "TOKEN_NOT_READY",
                "failure_kind": "TOKEN_NOT_READY",
                "keep_page": True,
                "latency_ms": dict(timings),
            }
        tab_entry["direct_token_miss"] = 0
    else:
        timings["cf_wait_ms"] = 0.0

    payload = dict(spec.get("extra") or {})
    if spec.get("user_field"):
        payload[spec["user_field"]] = str(user).strip()
    payload[spec["code_field"]] = str(code).strip()
    if spec.get("token_field") and token:
        payload[spec["token_field"]] = token
        tab_entry.setdefault("consumed_tokens", set()).add(token[:48])
        if not used_pooled_token:
            tab_entry.pop("token_seen_at", None)
            # Mốc tiêu token: main_script dùng để ưu tiên tab đã sinh lại token mới.
            tab_entry["token_consumed_at"] = time.monotonic()

    fetch_timeout_ms = int(max(3.0, float(getattr(Config, "DIRECT_INPAGE_API_TIMEOUT_SECONDS", 12.0))) * 1000)
    cred_mode = str(spec.get("credentials") or ("omit" if domain == "getcodexx8bonus.pages.dev" else "include"))
    try:
        res = await asyncio.wait_for(
            page.evaluate(_DIRECT_FETCH_JS, [spec["url"], payload, fetch_timeout_ms, cred_mode]),
            timeout=(fetch_timeout_ms / 1000.0) + 2.0,
        )
    except Exception as exc:
        logger.warning("⚠️ [DirectAPI|%s|%s] evaluate lỗi (%s) — rơi về luồng form", domain, user, exc)
        return None

    if isinstance(res, dict) and res.get("ok") and res.get("usedCreds") == "omit" and spec.get("credentials") != "omit":
        spec["credentials"] = "omit"
        _save_direct_api_specs()

    if not isinstance(res, dict) or not res.get("ok"):
        err = (res or {}).get("error", "unknown") if isinstance(res, dict) else "invalid_response"
        logger.warning("⚠️ [DirectAPI|%s|%s] fetch lỗi (%s) — rơi về luồng form", domain, user, err)
        return None

    status_code = int(res.get("status", 0) or 0)
    api_ms = round(float(res.get("ms", 0.0) or 0.0), 1)
    raw_text = str(res.get("text") or "")
    result_text = _format_direct_api_body(domain, status_code, raw_text)
    if status_code in (404, 405):
        if domain not in _DIRECT_API_DEFAULT_SPECS:
            _DIRECT_API_SPECS.pop(domain, None)
            _save_direct_api_specs()
        logger.warning(
            "⚠️ [DirectAPI|%s|%s] HTTP %s endpoint không còn hợp lệ — rơi về luồng form",
            domain, user, status_code,
        )
        return None
    if status_code >= 500 or not result_text:
        logger.warning(
            "⚠️ [DirectAPI|%s|%s] HTTP %s phản hồi rỗng/5xx — rơi về luồng form",
            domain, user, status_code,
        )
        return None

    # Chỉ reset mềm Turnstile khi vừa dùng token của chính tab hiện tại (không phá token tươi khi lấy từ TokenPool)
    if spec.get("token_field") and token and not used_pooled_token:
        async def _bg_reset(_pg=page, _entry=tab_entry):
            if not safe_is_closed(_pg):
                await _soft_reset_turnstile(_pg)
                _entry["last_soft_reset_at"] = time.monotonic()
        tab_entry["clean_task"] = asyncio.create_task(_bg_reset(), name=f"turnstile-soft-reset-{domain}")

    timings["api_ms"] = api_ms
    timings["api_status"] = status_code
    logger.info(
        "⚡ [DirectAPI|%s|%s] %s → HTTP %s (%.0fms) | %s",
        domain, user, code, status_code, api_ms, result_text[:140],
    )

    elapsed = time.time() - start_time
    status = classify_result(result_text)
    callbacks = {
        "take_screenshot": take_result_screenshot,
        "clean_page": None,  # DirectAPI không mở popup DOM
        "append_history": _append_code_history_safe,
    }
    outcome = await record_outcome(
        status=status,
        page=page,
        user=user,
        code=code,
        target_url=target_url,
        domain=domain,
        key=key,
        elapsed=elapsed,
        result_text=result_text,
        systems=systems,
        callbacks=callbacks,
    )
    result = dict(outcome.result)
    timings["total_submit_ms"] = round((time.perf_counter() - submit_perf_start) * 1000.0, 2)
    result["latency_ms"] = dict(timings)
    update_latency(domain, user, code, timings)
    return result


class _ApiTimer:
    """Quan sát request do CHÍNH TRANG phát ra (không tự gọi API, không bypass
    Turnstile) để:
      * đo RTT API thật: từ lúc trang gửi POST tới lúc nhận response;
      * (nếu profile có public_api_endpoint) đọc sẵn nội dung response vào
        `text_future`, để bot không phải chờ popup DOM hiện ra.
    KHÔNG chặn: nếu response không bao giờ tới thì DOM observer vẫn chạy bình
    thường, không mất thêm giây nào."""

    _SKIP = ("challenges.cloudflare.com", "turnstile", "cdn-cgi")

    def __init__(
        self,
        page,
        endpoint: str | None = None,
        *,
        domain: str = "",
        user: str = "",
        code: str = "",
        capture_any_decisive: bool = False,
    ):
        self._page = page
        self._endpoint = endpoint or None
        self._domain = domain
        self._user = user
        self._code = code
        self._capture_any_decisive = bool(capture_any_decisive)
        self._t0: dict = {}
        self._tasks: set = set()
        self.api_ms: float | None = None
        self.status: int | None = None
        self.request_error: str | None = None
        self.click_t: float | None = None
        self.pre_api_ms: float | None = None  # click -> trang phát POST
        self.text_future = (
            asyncio.get_running_loop().create_future()
            if (self._endpoint or self._capture_any_decisive)
            else None
        )

    def _wanted(self, url: str, method: str) -> bool:
        if self._endpoint == XX88_RESULT_ENDPOINT:
            return method.upper() == "POST" and url.partition("?")[0] == self._endpoint
        if method.upper() not in ("POST", "PUT", "PATCH"):
            return False
        low = url.lower()
        if any(s in low for s in self._SKIP):
            return False
        return self._endpoint in url if self._endpoint else True

    def _on_request(self, request):
        try:
            if request.resource_type in ("fetch", "xhr") and self._wanted(request.url, request.method):
                now = time.perf_counter()
                self._t0[id(request)] = now
                if self.click_t is not None and self.pre_api_ms is None:
                    self.pre_api_ms = (now - self.click_t) * 1000.0
                if self._domain and self._code:
                    _learn_direct_api_from_request(self._domain, request, self._user, self._code)
        except Exception:
            pass

    def _on_response(self, response):
        try:
            req = response.request
            t0 = self._t0.pop(id(req), None)
            if self._endpoint == XX88_RESULT_ENDPOINT and t0 is None:
                return  # Bỏ phản hồi của lượt trước khi listener được gắn.
            if t0 is not None and self.api_ms is None:
                self.api_ms = (time.perf_counter() - t0) * 1000.0
                self.status = response.status
            if (
                self.text_future is not None
                and not self.text_future.done()
                and self._wanted(response.url, req.method)
            ):
                task = asyncio.ensure_future(self._read(response))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
        except Exception:
            pass

    def _on_request_failed(self, request):
        if self._t0.pop(id(request), None) is not None:
            self.request_error = request.failure or "request failed"

    async def _read(self, response):
        try:
            text = await _response_to_result_text(response)
        except Exception:
            text = ""
        decisive = (
            _is_llwin_decisive_outcome(text)
            if (self._domain == "llwincode.com" or self._capture_any_decisive)
            else _is_decisive_result(text)
        )
        if self.text_future is not None and not self.text_future.done() and decisive:
            self.text_future.set_result(text)

    def mark_click(self):
        self.click_t = time.perf_counter()

    def attach(self):
        try:
            self._page.on("request", self._on_request)
            self._page.on("response", self._on_response)
            self._page.on("requestfailed", self._on_request_failed)
        except Exception:
            pass

    def detach(self):
        for evt, fn in (("request", self._on_request), ("response", self._on_response),
                        ("requestfailed", self._on_request_failed)):
            try:
                self._page.remove_listener(evt, fn)
            except Exception:
                pass
        for t in list(self._tasks):
            t.cancel()


async def _submit_code_browser_locked(
    user: str, code: str, target_url: str, systems: dict, *, sync_expected: int = 1, skip_direct_api: bool = False
) -> dict:
    domain = _normalize_domain(target_url)
    try:
        return await _submit_code_browser_locked_inner(
            user, code, target_url, systems, sync_expected=sync_expected, skip_direct_api=skip_direct_api
        )
    finally:
        if domain == "tangquaqq88.com":
            _qq88_sync_leave(code, user, sync_expected)


async def _submit_code_browser_locked_inner(
    user: str, code: str, target_url: str, systems: dict, *, sync_expected: int = 1, skip_direct_api: bool = False
) -> dict:
    """Trả về kết quả submit chuẩn hóa gồm {"success", "message",
    "has_points", "is_wrong_code", ...}. Khi gặp lỗi HẠ TẦNG (mất tab, mất
    CDP, không tìm thấy input, Cloudflare/captcha chặn...) trả thêm khoá
    "_infra_failure": True — main_script.py.submit_code_safe() dựa vào cờ
    này để ghi nhận lỗi sang browser ngay, không đứng chờ."""
    start_time = time.time()
    phase_start = time.perf_counter()
    submit_perf_start = phase_start
    timings: dict[str, float] = {}
    domain = _normalize_domain(target_url)
    if not is_domain_enabled(domain):
        return {"success": False, "message": "Site disabled", "status": "SITE_DISABLED"}
    key = f"{domain}|{user}"

    def mark_phase(name: str) -> None:
        nonlocal phase_start
        now = time.perf_counter()
        timings[name] = round((now - phase_start) * 1000.0, 2)
        phase_start = now

    def timed_result(payload: dict) -> dict:
        timings["total_submit_ms"] = round((time.perf_counter() - submit_perf_start) * 1000.0, 2)
        payload["latency_ms"] = dict(timings)
        return payload

    if _tab_pool is None:
        return {"success": False, "message": "Browser chưa sẵn sàng (no TabPool)", "_infra_failure": True, "dispatched": False}

    if key not in bot_state.context_locks:
        bot_state.context_locks[key] = asyncio.Lock()
        bot_state.cf_verified[key] = True
        bot_state.submission_count.setdefault(key, 0)

    try:
        tab_entry, page, tab_lock = await _tab_pool.acquire(domain=domain, account=user)
    except Exception as e:
        logger.warning(f"⚠️ [Browser|{domain}] Không lấy được tab: {e}")
        return {"success": False, "message": f"No tab: {e}", "_infra_failure": True, "dispatched": False}

    api_timer = None
    try:
        async with tab_lock:
            tab_entry["reserved"] = False
            _pending_clean = tab_entry.pop("clean_task", None)
            if _pending_clean is not None and not _pending_clean.done():
                base_wait = max(0.1, float(getattr(Config, "DEFERRED_CLEAN_WAIT_SECONDS", 1.0)))
                clean_wait = max(4.5, base_wait) if domain == "xx88code.com" else base_wait
                try:
                    await asyncio.wait_for(asyncio.shield(_pending_clean), timeout=clean_wait)
                except asyncio.TimeoutError:
                    # Không để một cleanup/reload chậm tạo gap 3-4s giữa hai mã.
                    # Hủy task cũ trước khi tiếp tục để tránh hai coroutine cùng
                    # mutate một page. Lượt submit mới sẽ tự dọn popup/form lại.
                    _pending_clean.cancel()
                    await asyncio.gather(_pending_clean, return_exceptions=True)
                    logger.debug(
                        "⚡ [%s] deferred clean quá %.1fs — hủy để nhường mã kế tiếp",
                        key, clean_wait,
                    )
                except Exception:
                    pass
            mark_phase("tab_wait_ms")
            bot_state.account_pages[key] = page

            if page.is_closed():
                return timed_result({
                    "success": False, "message": "Account tab closed before submit",
                    "_infra_failure": True, "dispatched": False,
                })

            if domain in _tab_pool._allowed_panel_accounts and tab_entry.get("manual"):
                live_name = await _tab_pool._read_prefilled(page, _get_domain_username_selectors(domain))
                if not live_name or live_name.casefold() != str(user).casefold():
                    _tab_pool._open_page_scans.pop(domain, None)
                    return timed_result({"success": False, "message": "Panel account changed or unavailable; refresh required",
                                         "_infra_failure": True, "dispatched": False})

            input_key = f"{key}|{id(page)}"
            show_llwin_window = (
                domain == "llwincode.com"
                and Config.FOREGROUND_ON_VERIFICATION_SUBMIT
                and not _llwin_auto_slider_enabled()
            )

            try:
                page_url = page.url
            except Exception:
                page_url = ""

            if not _page_matches_target(page_url, target_url, domain):
                if tab_entry.get("manual") and tab_entry.get("prefilled"):
                    return timed_result({
                        "success": False, "message": "Panel đã rời trang nhập mã",
                        "_infra_failure": True, "dispatched": False,
                    })
                logger.info(f"🌐 [{domain}] Điều hướng tới {target_url}")
                if not show_llwin_window:
                    edge_restore()
                try:
                    used_url = await _goto_domain_with_fallback(
                        page, domain, target_url,
                        timeout_ms=int(float(_site_profile_value(
                            domain,
                            "navigation_timeout_seconds",
                            float(getattr(Config, "PAGE_NAVIGATION_TIMEOUT", 10000)) / 1000.0,
                        )) * 1000),
                    )
                    if _normalize_domain(page.url or "") not in (
                        {domain, _normalize_domain(used_url)} | _url_fb.fallback_hosts(domain)
                    ):
                        return timed_result({
                            "success": False, "message": "Navigation left the configured site",
                            "failure_kind": "SITE_UI_CHANGED", "dispatched": False,
                        })
                    if domain in ("livemm88.net", "rr88live02.com"):
                        await open_mm88_code_form(page)
                    await open_site_form_if_needed(page, domain)
                    await scroll_to_input_fields(page)
                    settle = float(_site_profile_value(
                        domain,
                        "form_settle_seconds",
                        getattr(Config, "MM88_FORM_SETTLE_SECONDS", 0.05)
                        if domain == "livemm88.net"
                        else getattr(Config, "FORM_SETTLE_SECONDS", 0.03),
                    ))
                    await asyncio.sleep(max(0.02, settle))
                    _invalidate_page_input_cache(page)
                    tab_entry["clean_ok"] = False
                    tab_entry.pop("has_turnstile", None)
                except Exception as e:
                    return {"success": False, "message": f"Goto failed: {e}", "_infra_failure": True, "dispatched": False}

                # Không kiểm tra widget ngay sau goto. Nhiều site render
                # Turnstile thường trực trong form, vì vậy chỉ thấy iframe/
                # .cf-turnstile chưa đủ để kết luận trang bị chặn. Kiểm tra
                # challenge sau khi thử tìm form; nếu không có ô code thì mới
                # phân loại là Cloudflare interstitial.

            if bool(getattr(Config, "BRING_ALL_BROWSER_WINDOWS_ON_SUBMIT", True)):
                focus_started = time.perf_counter()
                await _raise_browser_windows_for_domain(page, domain)
                timings["window_focus_ms"] = round((time.perf_counter() - focus_started) * 1000, 2)
            elif show_llwin_window:
                focus_started = time.perf_counter()
                await show_page_window(page)
                timings["window_focus_ms"] = round((time.perf_counter() - focus_started) * 1000, 2)

            llwin_fast_clicked = False
            pre_click_text = ""
            clicked = False
            _profile = get_site_profile(domain)
            if domain == "llwincode.com" and _llwin_auto_slider_enabled():
                # Gắn _ApiTimer TRƯỚC khi bấm (1-shot atomic Fill+Click cắt bỏ 5 round-trip CDP thừa!)
                api_timer = _ApiTimer(
                    page,
                    getattr(_profile, "public_api_endpoint", None),
                    domain=domain,
                    user=user,
                    code=code,
                    capture_any_decisive=True,
                )
                api_timer.attach()
                _ll_user_sels = _get_domain_username_selectors(domain) + [
                    "#account-code", "#username-input", "input#username", "input[name='username']",
                    "input[placeholder*='tài khoản' i]", "input[placeholder*='người dùng' i]",
                ]
                _ll_code_sels = (list(_profile.code_selectors) if _profile else []) + [
                    "#enter-code-code", "#promo-code", "#giftcode-input", "input[placeholder='Nhập mã']",
                    "input#code", "input[name='code']", "input[placeholder*='mã' i]", "input[placeholder*='code' i]",
                ]
                _ll_submit_sel = _profile.submit_selector if _profile else ""
                _ll_manual = bool(tab_entry.get("manual"))
                _ll_preserve = bool(getattr(Config, "PRESERVE_PREFILLED_USERNAME", True))
                try:
                    api_timer.mark_click()
                    click_started_perf = time.perf_counter()
                    atomic_res = await asyncio.wait_for(
                        page.evaluate(
                            _LLWIN_ATOMIC_FILL_CLICK_JS,
                            [
                                _ll_user_sels, _ll_code_sels, _ll_submit_sel,
                                _LLWIN_VERIFICATION_SELECTOR, user, code, _ll_preserve, _ll_manual,
                            ],
                        ),
                        timeout=2.0,
                    )
                except Exception:
                    atomic_res = None

                if isinstance(atomic_res, dict) and atomic_res.get("status") == "verify_open":
                    if await _dismiss_llwin_verification_if_stale(page):
                        try:
                            api_timer.mark_click()
                            click_started_perf = time.perf_counter()
                            atomic_res = await asyncio.wait_for(
                                page.evaluate(
                                    _LLWIN_ATOMIC_FILL_CLICK_JS,
                                    [
                                        _ll_user_sels, _ll_code_sels, _ll_submit_sel,
                                        _LLWIN_VERIFICATION_SELECTOR, user, code, _ll_preserve, _ll_manual,
                                    ],
                                ),
                                timeout=2.0,
                            )
                        except Exception:
                            atomic_res = None
                    else:
                        return timed_result({
                            "success": False,
                            "message": "LLWIN còn hộp xác minh của lượt trước. Hãy xử lý trên tab đang mở.",
                            "_infra_failure": True, "dispatched": False,
                        })

                if isinstance(atomic_res, dict) and atomic_res.get("status") == "account_changed":
                    return timed_result({
                        "success": False, "message": "Tài khoản trên panel đã thay đổi",
                        "_infra_failure": True, "dispatched": False,
                    })

                if isinstance(atomic_res, dict) and atomic_res.get("status") == "ok":
                    llwin_fast_clicked = True
                    clicked = True
                    pre_click_text = str(atomic_res.get("preText") or "")
                    tab_entry["prefilled"] = str(atomic_res.get("actualUser") or user)
                    timings["submit_click_start_offset_ms"] = round(
                        (click_started_perf - submit_perf_start) * 1000.0, 2
                    )
                    mark_phase("submit_click_ms")
                else:
                    # Fallback sạch sang luồng chuẩn nếu SPA chưa dựng xong form
                    api_timer.detach()
                    api_timer = None
            elif domain == "llwincode.com" and await _llwin_verification_visible(page):
                if not await _dismiss_llwin_verification_if_stale(page):
                    return timed_result({
                        "success": False,
                        "message": "LLWIN còn hộp xác minh của lượt trước. Hãy xử lý trên tab đang mở.",
                        "_infra_failure": True, "dispatched": False,
                    })

            if not llwin_fast_clicked and not skip_direct_api:
                direct_result = await _try_direct_inpage_api_submit(
                    page=page,
                    tab_entry=tab_entry,
                    domain=domain,
                    target_url=target_url,
                    user=user,
                    code=code,
                    key=key,
                    systems=systems,
                    start_time=start_time,
                    submit_perf_start=submit_perf_start,
                    timings=timings,
                )
                if direct_result is not None:
                    return direct_result

            if not llwin_fast_clicked:
                # LLwin chạy song song 2 cửa sổ Trái/Phải cố định — KHÔNG cướp focus/gọi edge_restore khi tự kéo slider
                # để tránh 2 tab giành cửa sổ gây khựng/đơ giao diện Edge.
                llwin_bg_parallel = domain == "llwincode.com" and _llwin_auto_slider_enabled()
                await _wake_tab_for_submit(
                    page,
                    domain,
                    keep_focus=llwin_bg_parallel or show_llwin_window or bool(tab_entry.get("manual")),
                    skip_popup_scan=bool(tab_entry.get("clean_ok")),
                )
                if not (llwin_bg_parallel or show_llwin_window or tab_entry.get("manual")):
                    edge_restore()
                mark_phase("navigation_ms")
                cached_entry = bot_state._input_cache.get(input_key)
                cache_was_fresh = bool(cached_entry and (time.time() - cached_entry[2]) < bot_state._input_cache_ttl)
                username_input, code_input = await find_input_fields(page, cache_key=input_key, domain=domain)

                if not code_input:
                    _invalidate_input_cache(input_key)
                    cache_was_fresh = False
                    # Chờ SPA dựng xong form (tối đa 3.5s cho llwincode.com, 1.5s cho site khác;
                    # thoát ngay khi thấy ô code) để tránh báo giả SITE_UI_CHANGED ngay sau reload.
                    hydrate_wait = 3.5 if domain == "llwincode.com" else 1.5
                    username_input, code_input = await _wait_for_form_inputs_ready(
                        page, domain, timeout_s=hydrate_wait
                    )
                    if code_input:
                        bot_state._input_cache[input_key] = (username_input, code_input, time.time())

                if not code_input and domain in ("rr88live02.com", "livemm88.net", "llwincode.com"):
                    # RR88/MM88/LLWIN can leave a stale shell/tab without the form after a reload.
                    # Với RR88/MM88, goto này còn kích hoạt URL candidate/redirect đã học.
                    # Reload once and wait for SPA inputs before classifying as SITE_UI_CHANGED.
                    try:
                        await _goto_domain_with_fallback(
                            page, domain, target_url,
                            timeout_ms=int(float(_site_profile_value(domain, "navigation_timeout_seconds", 12.0)) * 1000),
                        )
                        await _wake_tab_for_submit(page, keep_focus=bool(tab_entry.get("manual")))
                        _invalidate_input_cache(input_key)
                        username_input, code_input = await _wait_for_form_inputs_ready(
                            page, domain, timeout_s=5.0
                        )
                        if code_input:
                            bot_state._input_cache[input_key] = (username_input, code_input, time.time())
                        await scroll_to_input_fields(page)
                    except Exception:
                        pass

                if not code_input:
                    if domain in ("livemm88.net", "rr88live02.com") and await open_mm88_code_form(page):
                        _invalidate_input_cache(input_key)
                        username_input, code_input = await find_input_fields(page, cache_key=input_key, domain=domain)

                if not code_input:
                    if await open_site_form_if_needed(page, domain):
                        _invalidate_input_cache(input_key)
                        username_input, code_input = await find_input_fields(page, cache_key=input_key, domain=domain)

                if not code_input:
                    if await is_cloudflare_present(page, domain=domain):
                        logger.warning(f"⚠️ [{domain}] Cloudflare challenge không có form — cần xác minh thủ công")
                        return timed_result({
                            "success": False,
                            "message": "Cloudflare challenge",
                            "failure_kind": "CLOUDFLARE_CHALLENGE",
                            "_infra_failure": True,
                            "keep_page": True,
                            "dispatched": False,
                        })
                    return timed_result({
                        "success": False,
                        "message": "Không tìm thấy ô nhập code sau reload (site có thể đã đổi UI)",
                        "failure_kind": "SITE_UI_CHANGED",
                        "_infra_failure": True,
                        "dispatched": False,
                    })

                if not cache_was_fresh:
                    await scroll_to_input_fields(page)

                preserve_prefilled = False
                manual = bool(tab_entry.get("manual"))
                if manual and tab_entry.get("prefilled") and not username_input:
                    return timed_result({
                        "success": False, "message": "Chưa tìm thấy ô tài khoản trên panel",
                        "_infra_failure": True, "dispatched": False,
                    })
                try:
                    # Gộp đọc ô tài khoản + fill + xác minh vào MỘT round-trip CDP.
                    verify = await page.evaluate(
                        REACT_FILL_PRESERVE_JS,
                        [username_input, code_input, user, code,
                         bool(getattr(Config, "PRESERVE_PREFILLED_USERNAME", True)), manual],
                    )
                    if verify.get("accountChanged"):
                        return timed_result({
                            "success": False, "message": "Tài khoản trên panel đã thay đổi",
                            "_infra_failure": True, "dispatched": False,
                        })
                    preserve_prefilled = bool(verify.get("preserved"))
                    if preserve_prefilled:
                        logger.debug(f"✅ [{domain}|{user}] giữ tài khoản đã điền sẵn, chỉ nhập code")
                    mark_phase("input_fill_ms")
                    actual_user = (verify.get("actualUser") or "").strip()
                    actual_code = (verify.get("actualCode") or "").strip()
                    if username_input and not preserve_prefilled and actual_user != str(user).strip():
                        raise RuntimeError(
                            f"Account input mismatch: expected={user!r} actual={actual_user!r}"
                        )
                    if actual_code.upper() != str(code).strip().upper():
                        raise RuntimeError(
                            f"Code input mismatch: expected={code!r} actual={actual_code!r}"
                        )
                    tab_entry["prefilled"] = actual_user
                except Exception as e:
                    if manual:
                        return timed_result({
                            "success": False, "message": f"Không kiểm tra được tài khoản trên panel: {e}",
                            "_infra_failure": True, "dispatched": False,
                        })
                    _invalidate_input_cache(input_key)
                    username_input, code_input = await find_input_fields(page, cache_key=input_key, domain=domain)
                    if code_input:
                        try:
                            verify = await page.evaluate(
                                REACT_FILL_VERIFY_JS,
                                [username_input, code_input, user, code, not preserve_prefilled],
                            )
                            actual_user = (verify.get("actualUser") or "").strip()
                            actual_code = (verify.get("actualCode") or "").strip()
                            if username_input and not preserve_prefilled and actual_user != str(user).strip():
                                return timed_result({
                                    "success": False,
                                    "message": f"Account input mismatch after retry: {actual_user!r}",
                                    "_infra_failure": True,
                                    "dispatched": False,
                                })
                            if actual_code.upper() != str(code).strip().upper():
                                return timed_result({
                                    "success": False,
                                    "message": f"Code input mismatch after retry: {actual_code!r}",
                                    "_infra_failure": True,
                                    "dispatched": False,
                                })
                        except Exception as e2:
                            return timed_result({"success": False, "message": f"Fill error: {e2}", "_infra_failure": True, "dispatched": False})
                    else:
                        return timed_result({"success": False, "message": f"Fill error: {e}", "_infra_failure": True, "dispatched": False})

                # RR88 dùng Turnstile ngay trong form; API sẽ trả HTTP 400 nếu
                # gửi khi chưa có captchaToken. Không submit mù: giữ nguyên tab
                # để người dùng hoàn tất xác minh trong Edge.
                if domain == "rr88live02.com":
                    try:
                        rr88_challenge_pending = await is_cloudflare_present(page, domain=domain)
                    except Exception:
                        rr88_challenge_pending = True
                    if rr88_challenge_pending:
                        logger.warning(
                            "⏸️ [RR88] Chưa xác minh Turnstile — giữ tab, không gửi request lỗi 400"
                        )
                        mark_phase("challenge_wait_ms")
                        return timed_result({
                            "success": False,
                            "message": "RR88 Turnstile verification pending",
                            "status": "PENDING_VERIFICATION",
                            "failure_kind": "PENDING_VERIFICATION",
                            "keep_page": True,
                        })

                # QQ88/HI88 expose the Cloudflare verification button only after
                # the user clicks "Kiểm tra ngay". Their required order is:
                # fill code -> click check -> wait for Xác thực -> click Xác thực.
                if domain not in {"tangquaqq88.com", "hi88-freecode.pages.dev", "rr88live02.com", "llwincode.com"}:
                    if domain == "xx88code.com" or tab_entry.get("has_turnstile") is not False:
                        wait_s = float(getattr(Config, "CF_WAIT_SECONDS", 1.0))
                        if domain == "xx88code.com":
                            wait_s = float(getattr(Config, "XX88_TURNSTILE_READY_TIMEOUT_SECONDS", 8.0))
                        cf_ready = await _wait_for_turnstile_ready(page, domain, wait_s)
                        if domain != "xx88code.com" and cf_ready:
                            tab_entry.setdefault("has_turnstile", False)
                    else:
                        cf_ready = True
                    if domain == "xx88code.com" and not cf_ready:
                        mark_phase("cf_wait_ms")
                        logger.warning(
                            "⏸️ [xx88code.com|%s] Turnstile chưa có token mới sau %.1fs — không submit %s",
                            user, wait_s, code,
                        )
                        return timed_result({
                            "success": False,
                            "message": "XX88 Turnstile token not ready",
                            "status": "TOKEN_NOT_READY",
                            "failure_kind": "TOKEN_NOT_READY",
                            "keep_page": True,
                        })

                mark_phase("cf_wait_ms")
                try:
                    # HI88/QQ88 chỉ cần snapshot form/modal để loại stale result.
                    # Không gửi toàn bộ main/#app (thường chứa banner/link dài) qua
                    # CDP trước mỗi submit; các site khác vẫn giữ snapshot rộng để
                    # tương thích với layout cũ.
                    pre_click_scopes = (
                        'form, [role="dialog"], .modal, [role="alert"], [role="status"], '
                        '.swal2-container, [data-sonner-toast]'
                    )
                    pre_click_text = await page.evaluate(
                        """
                        (scopeSelector) => {
                            const scopes = document.querySelectorAll(scopeSelector);
                            let text = '';
                            for (const scope of scopes) {
                                text += (scope.innerText || '') + '\n';
                                if (text.length >= 8000) break;
                            }
                            return text.slice(0, 8000);
                        }
                        """,
                        pre_click_scopes,
                    )
                except Exception:
                    pre_click_text = ""

                mark_phase("snapshot_ms")

                # Đăng ký listener TRƯỚC khi bấm (bắt được cả POST do nút Xác thực
                # của QQ88/HI88 phát ra). Không chặn: chỉ quan sát.
                _profile = get_site_profile(domain)
                api_timer = _ApiTimer(
                    page,
                    getattr(_profile, "public_api_endpoint", None),
                    domain=domain,
                    user=user,
                    code=code,
                    capture_any_decisive=(domain == "llwincode.com"),
                )
                api_timer.attach()
                if (
                    (
                        domain in {"tangquaqq88.com", "hi88-freecode.pages.dev"}
                        or (domain == "llwincode.com" and not _llwin_auto_slider_enabled())
                    )
                    and bool(getattr(Config, "FOREGROUND_ON_VERIFICATION_SUBMIT", True))
                ):
                    await _show_manual_verification_page(
                        page, domain, f"[Submit|{domain}|{user}|{code}]"
                    )

                if (
                    domain == "tangquaqq88.com"
                    and int(sync_expected or 1) > 1
                    and bool(getattr(Config, "QQ88_SYNC_BARRIER", True))
                ):
                    if not await _submit_button_ready(page, domain):
                        return timed_result({
                            "success": False,
                            "message": "QQ88 sync: submit button chưa READY",
                            "failure_kind": "SUBMIT_BUTTON_UNAVAILABLE",
                            "_infra_failure": True,
                            "dispatched": False,
                        })
                    barrier_ok, barrier_wait_ms = await _wait_qq88_sync_barrier(
                        code, user, int(sync_expected)
                    )
                    timings["sync_barrier_wait_ms"] = round(barrier_wait_ms, 2)
                    if not barrier_ok:
                        return timed_result({
                            "success": False,
                            "message": "QQ88 sync barrier timeout/cancelled",
                            "status": "SYNC_ABORTED",
                            "failure_kind": "SYNC_ABORTED",
                            "keep_page": True,
                        })

                if manual and (timings.get("cf_wait_ms", 0.0) >= 200.0 or timings.get("sync_barrier_wait_ms", 0.0) > 0.0):
                    try:
                        still_selected = await page.evaluate(
                            "([field, codeField, name, code]) => "
                            "(!field || field.value.trim().toLowerCase() === name.toLowerCase()) "
                            "&& codeField.value.trim().toUpperCase() === code.toUpperCase()",
                            [username_input, code_input, str(user).strip(), str(code).strip()],
                        )
                    except Exception:
                        still_selected = False
                    if not still_selected:
                        return timed_result({
                            "success": False, "message": "Thông tin trên panel đã thay đổi trước khi gửi",
                            "_infra_failure": True, "dispatched": False,
                        })

                api_timer.mark_click()
                click_started_perf = time.perf_counter()
                clicked = await click_submit_fast(page, domain=domain)
                if clicked and domain == "tangquaqq88.com" and int(sync_expected or 1) > 1:
                    skew_ms = await _note_qq88_sync_click(code, user)
                    if skew_ms is not None:
                        timings["sync_click_skew_ms"] = round(skew_ms, 2)
                timings.setdefault(
                    "submit_click_start_offset_ms",
                    round((click_started_perf - submit_perf_start) * 1000.0, 2),
                )
                mark_phase("submit_click_ms")
                if not clicked:
                    return timed_result({
                        "success": False, "message": "No usable submit button",
                        "failure_kind": "SUBMIT_BUTTON_UNAVAILABLE", "_infra_failure": True,
                        "dispatched": False,
                    })


            # HI88/QQ88 can render an image/manual captcha immediately after
            # the primary click. Probe once before the normal Turnstile wait;
            # this turns a ~3s blind wait into an immediate visible hand-off.
            if domain in {"tangquaqq88.com", "hi88-freecode.pages.dev"}:
                await asyncio.sleep(0.05)  # allow the React modal one paint cycle
                manual_hint = await _manual_verify_hint_now(page)
                if manual_hint:
                    logger.warning(
                        "🖐️ [%s] phát hiện xác minh thủ công ngay sau submit — chuyển thẳng sang watcher",
                        domain,
                    )
                    mark_phase("challenge_wait_ms")
                    arm_verification_watcher(
                        page, domain=domain, code=code, user=user,
                        target_url=target_url, key=key, systems=systems,
                    )
                    return timed_result({
                        "success": False,
                        "message": "Cần xác thực thủ công",
                        "status": "PENDING_VERIFICATION",
                        "failure_kind": "PENDING_VERIFICATION",
                        "keep_page": True,
                    })

            verified_clicked = await click_verification_button_if_present(page, domain=domain)
            if verified_clicked:
                logger.info(f"✅ [Browser|{domain}] đã bấm nút Xác thực và Cloudflare đã xác minh")
            elif domain in {"tangquaqq88.com", "hi88-freecode.pages.dev"}:
                # Trang có thể đã xác minh từ trước và không còn render lại
                # nút Xác thực. Khi đó chỉ dọn popup không cần thiết rồi đọc
                # kết quả; không click lại một nút đã biến mất.
                if await _cf_already_passed(page, domain=domain):
                    await _close_unwanted_popups(page)
                    logger.info(f"✅ [Browser|{domain}] Cloudflare đã xác minh từ trước")
                    verified_clicked = True
                else:
                # Turnstile may still be verifying after the check button was
                # clicked. Stop this attempt before result recording: that
                # callback can clean/reload the page and restart the widget.
                # Keep the current page alive so a human can finish the
                # verification in the same Edge profile.
                    try:
                        challenge_pending = await is_cloudflare_present(page, domain=domain)
                    except Exception:
                        challenge_pending = False
                    if challenge_pending:
                        logger.warning(
                            f"⚠️ [{domain}] Turnstile chưa hoàn tất — giữ nguyên trang, "
                            "không reload và chờ xác minh thủ công"
                        )
                        mark_phase("challenge_wait_ms")
                        arm_verification_watcher(
                            page, domain=domain, code=code, user=user,
                            target_url=target_url, key=key, systems=systems,
                        )
                        return timed_result({
                            "success": False,
                            "message": "Turnstile verification pending",
                            "status": "PENDING_VERIFICATION",
                            "failure_kind": "PENDING_VERIFICATION",
                            "keep_page": True,
                        })
            mark_phase("challenge_wait_ms")
            click_elapsed = time.time() - start_time
            logger.info(f"🚀 [Browser|{user}] SUBMIT {code} ({click_elapsed:.2f}s)")

            result_text = ""
            timeout_by_domain = getattr(Config, "RESULT_DETECTION_TIMEOUT_BY_DOMAIN", {})
            default_timeout_ms = getattr(Config, "RESULT_DETECTION_TIMEOUT", 5000)
            profile_timeout_ms = _site_profile_value(
                domain,
                "result_timeout_ms",
                default_timeout_ms,
            )
            result_timeout_ms = timeout_by_domain.get(domain, default_timeout_ms)
            if domain not in timeout_by_domain:
                result_timeout_ms = profile_timeout_ms
            result_timeout_s = float(result_timeout_ms) / 1000.0
            fast_window_ms = int(max(0.0, float(_site_profile_value(
                domain,
                "selector_fast_window_seconds",
                getattr(Config, "RESULT_SELECTOR_FAST_WINDOW_SECONDS", 0.80),
            ))) * 1000)

            abort_token = f"w{time.monotonic_ns()}"
            ignored_labels = [
                "nhập tên tài khoản", "nhap ten tai khoan",
                "nhập mã code", "nhap ma code", "mã code", "ma code",
                "kiểm tra ngay", "kiem tra ngay", "nhận code ngay", "nhan code ngay",
            ] if domain == "xx88code.com" else []

            async def _dom_wait() -> str:
                # Chờ ngay trong page để giảm round-trip CDP; selector theo
                # domain được ưu tiên, sau fast window mới dùng selector chung.
                try:
                    handle = await page.wait_for_function(
                        _RESULT_WAIT_JS,
                        arg=[
                            _get_domain_result_selectors(domain),
                            _PRIORITY_RESULT_SELECTORS,
                            pre_click_text or "",
                            list(_TRANSIENT_CF_PATTERNS),
                            fast_window_ms,
                            int(time.time() * 1000),
                            list(_RESULT_KEYWORDS),
                            abort_token,
                            ignored_labels,
                            _LLWIN_VERIFICATION_SELECTOR if domain == "llwincode.com" else "",
                        ],
                        timeout=max(300.0, result_timeout_s * 1000.0),
                        polling=25.0 if domain == "llwincode.com" else max(20.0, float(_site_profile_value(
                            domain,
                            "result_poll_interval",
                            0.10,
                        )) * 1000.0),
                    )
                    try:
                        _v = str(await handle.json_value() or "").strip()
                        return "" if _v == "__ABORTED__" else _v
                    finally:
                        try:
                            await handle.dispose()
                        except Exception:
                            pass
                except Exception:
                    # Timeout hoặc page navigation: quét DOM rộng đúng một lần.
                    try:
                        text = await detect_result_text(
                            page, domain=domain, before_text=pre_click_text, selector_only=False
                        )
                        return "" if _normalize_ws(text) in ignored_labels else text
                    except Exception:
                        return ""

            result_text = await _resolve_result(
                api_timer.text_future if api_timer is not None else None,
                _dom_wait(),
                api_pending=lambda: bool(api_timer and (api_timer._t0 or api_timer._tasks)),
                prefer_api_points=domain == "xx88code.com",
                api_deadline=(
                    api_timer.click_t + _profile.api_response_timeout_ms / 1000.0
                    if domain == "xx88code.com" and api_timer and api_timer.click_t is not None and _profile
                    else None
                ),
            )

            # Dừng vòng poll còn chạy trong trang (huỷ task Python không dừng
            # được wait_for_function phía trình duyệt -> poll tiếp tới hết timeout
            # và làm đơ trang trong lúc popup đang animation).
            async def _abort_wait(_pg=page, _tok=abort_token):
                try:
                    await asyncio.wait_for(_pg.evaluate(
                        "t => { const m = (window.__botWaitAbort = window.__botWaitAbort || {}); "
                        "m[t] = 1; const ks = Object.keys(m); if (ks.length > 32) { "
                        "for (const k of ks.slice(0, ks.length - 16)) delete m[k]; } }",
                        _tok,
                    ), timeout=1.0)
                except Exception:
                    pass
            asyncio.ensure_future(_abort_wait())

            elapsed = time.time() - start_time
            mark_phase("result_wait_ms")
            if api_timer is not None and api_timer.api_ms is not None:
                timings["api_ms"] = round(api_timer.api_ms, 1)
                timings["api_status"] = api_timer.status
            if api_timer is not None and api_timer.pre_api_ms is not None:
                timings["pre_api_ms"] = round(api_timer.pre_api_ms, 1)
            if api_timer is not None and api_timer.request_error:
                timings["api_request_error"] = api_timer.request_error

            status = classify_result(result_text)
            llwin_verification = domain == "llwincode.com" and (
                result_text == _MANUAL_VERIFICATION_SIGNAL
                or _llwin_verification_text(result_text)
                or (not _is_decisive_result(result_text) and await _llwin_verification_visible(page))
            )
            if llwin_verification and _llwin_auto_slider_enabled():
                # Giải slider GoCaptcha TRỰC TIẾP NGAY TẠI ĐÂY (0ms handoff, giữ nguyên _ApiTimer, không vòng qua watcher)
                slider_tag = f"[LLWIN-Inline|{user}|{code}]"
                slider_solved = await _try_auto_llwin_slider(page, slider_tag)
                mark_phase("slider_ms")
                if slider_solved:
                    watch_deadline = time.monotonic() + max(
                        4.5, float(getattr(Config, "LLWIN_RESULT_WAIT_SECONDS", 5.5))
                    )
                    inline_text = await _watch_llwin_result(
                        page, domain, pre_click_text or "", watch_deadline, api_timer=api_timer
                    )
                    if inline_text:
                        result_text = inline_text
                        elapsed = time.time() - start_time
                        status = classify_result(result_text)
                        llwin_verification = False
                    else:
                        logger.warning("⌛ %s Đã kéo slider nhưng chưa thấy phản hồi rõ — reset nhẹ", slider_tag)
                        result_text = ""
                        status = ResultStatus.NO_RESULT
                        llwin_verification = False
                else:
                    logger.warning("🖐️ %s Tự kéo slider chưa xong — chuyển sang watcher kéo tay", slider_tag)

            if llwin_verification or (
                status in (ResultStatus.NO_RESULT, ResultStatus.AMBIGUOUS) and _needs_manual_verify(result_text)
            ):
                logger.warning(
                    "⚠️ [%s] Site yêu cầu xác minh thủ công — giữ tab đang mở", domain,
                )
                arm_verification_watcher(
                    page, domain=domain, code=code, user=user,
                    target_url=target_url, key=key, systems=systems,
                    before_text=pre_click_text or "",
                )
                return timed_result({
                    "success": False,
                    "message": "Cần xác thực thủ công",
                    "status": "PENDING_VERIFICATION",
                    "failure_kind": "PENDING_VERIFICATION",
                    "keep_page": True,
                })

            async def _sync_clean_cb(pg, dom, url, k, _entry=tab_entry):
                ok = await _clean_page_after_submit(pg, dom, url, k)
                _entry["clean_ok"] = bool(ok)
                return ok

            clean_cb = _sync_clean_cb
            if domain in _DEFER_CLEAN_DOMAINS:
                async def clean_cb(pg, dom, url, k, _entry=tab_entry):
                    # Trả kết quả ngay & nhả khóa submit/domain để tab khác bắn song song;
                    # lượt kế tiếp trên ĐÚNG tab này sẽ await _entry["clean_task"] trước khi điền.
                    _entry["clean_ok"] = False

                    async def _run():
                        try:
                            ok = await _clean_page_after_submit(pg, dom, url, k)
                            _entry["clean_ok"] = bool(ok)
                        except Exception as exc:
                            _entry["clean_ok"] = False
                            logger.debug(f"⚠️ [{k}] deferred clean lỗi: {exc}")

                    _entry["clean_task"] = asyncio.ensure_future(_run())
                    return True
            callbacks = {
                "take_screenshot": take_result_screenshot,
                "clean_page": clean_cb,
                "append_history": _append_code_history_safe,
            }
            debug_info = None
            if status.value == "NO_RESULT":
                debug_info = {
                    "code": code, "user": user, "domain": domain,
                    "clicked_submit_button": clicked,
                    "pre_click_text_len": len(pre_click_text or ""),
                    "result_timeout_s": result_timeout_s,
                    "page_url": page.url if page else None,
                }

            outcome = await record_outcome(
                status=status, page=page, user=user, code=code,
                target_url=target_url, domain=domain, key=key, elapsed=elapsed,
                result_text=result_text, systems=systems, callbacks=callbacks,
                debug_info=debug_info,
            )
            result = dict(outcome.result)
            mark_phase("cleanup_ms")
            timings["total_submit_ms"] = round((time.perf_counter() - submit_perf_start) * 1000.0, 2)
            result["latency_ms"] = dict(timings)
            # record_outcome() ghi dòng dashboard TRƯỚC khi các pha được chốt
            # → bổ sung lại cột Latency ở đây.
            update_latency(domain, user, code, timings)
            return result

    except Exception as e:
        elapsed = time.time() - start_time
        err_str = str(e)
        if "Target page, context or browser has been closed" in err_str or "TargetClosedError" in type(e).__name__:
            try:
                await get_or_launch_browser_context("shared", force_reconnect=True)
                _invalidate_input_cache(key)
            except Exception:
                pass
        try:
            systems["performance_monitor"].record_task("submit_code", elapsed, False)
        except Exception:
            pass
        logger.error(f"❌ [Browser|{domain}] {e}")
        return {"success": False, "message": str(e), "_infra_failure": True}
    finally:
        try:
            tab_entry["reserved"] = False
            if _tab_pool is not None:
                _tab_pool._notify_available(domain)
        except Exception:
            pass
        if api_timer is not None:
            api_timer.detach()


# ============================================================
# WATCHDOGS — chỉ giữ phần KHÔNG liên quan captcha (giữ Edge/tab sống)
# ============================================================
_edge_cdp_was_down = False


async def browser_watchdog():
    """Single ordered watchdog: CDP reachability/reconnect, then stale tabs."""
    interval = max(
        5.0,
        float(
            getattr(
                Config,
                "EDGE_CDP_WATCHDOG_INTERVAL",
                getattr(Config, "CDP_PING_INTERVAL", 30.0),
            )
        ),
    )
    port = getattr(Config, "EDGE_CDP_PORT", 9222)
    global _edge_cdp_was_down
    while bot_state.is_running:
        try:
            await asyncio.sleep(interval)
            reachable = await _check_edge_cdp_port_reachable_async(port, timeout=2.0)
            if not reachable or _shared_context is None or _edge_browser is None or not _edge_browser.is_connected():
                if not _edge_cdp_was_down:
                    logger.critical(f"❌ [Browser-Watchdog] Mất kết nối CDP {port}; đang reconnect")
                    _edge_cdp_was_down = True
                try:
                    await get_or_launch_browser_context("shared", force_reconnect=True)
                    _edge_cdp_was_down = False
                    logger.info(f"✅ [Browser-Watchdog] CDP {port} đã kết nối lại")
                    try:
                        from edge_supervisor import get_edge_supervisor
                        get_edge_supervisor().on_reconnected()
                    except Exception:
                        pass
                    if _tab_pool is not None:
                        try:
                            await _tab_pool.recover_after_reconnect()
                        except Exception as rec_exc:
                            logger.warning("⚠️ [Browser-Watchdog] Khôi phục TabPool sau reconnect lỗi: %s", rec_exc)
                except Exception as exc:
                    logger.warning(f"⚠️ [Browser-Watchdog] Reconnect thất bại: {exc}")
                    # PATCH 2026-12-13: Edge chết hẳn (ECONNREFUSED) thì tự mở lại, không đợi người dùng mở tay.
                    try:
                        from edge_supervisor import get_edge_supervisor
                        await get_edge_supervisor().on_reconnect_failed(int(port))
                    except Exception as sup_exc:
                        logger.debug("[Edge-Supervisor] bỏ qua lỗi: %s", sup_exc)
                continue
            if _edge_cdp_was_down:
                logger.info(f"✅ [Browser-Watchdog] CDP {port} phản hồi trở lại")
                _edge_cdp_was_down = False
            stale_keys = [key for key, page in list(bot_state.account_pages.items()) if safe_is_closed(page)]
            for key in stale_keys:
                # Drop stale references; acquisition uses a manually opened replacement.
                bot_state.account_pages.pop(key, None)
                bot_state._input_cache.pop(key, None)
                logger.info(
                    "♻️ [Browser-Watchdog] Tab stale %s đã được gỡ; "
                    "Hãy tự mở lại tab; TabPool sẽ nhận tab hiện có khi thử lại",
                    key,
                )
            if _tab_pool is not None:
                try:
                    global _browser_memory_pressure_requested
                    pressure = bool(_browser_memory_pressure_requested)
                    _browser_memory_pressure_requested = False
                    await _tab_pool.collect_garbage(
                        idle_ttl=getattr(Config, "TAB_POOL_IDLE_TTL", 900.0),
                        min_tabs_per_domain=getattr(Config, "TAB_POOL_MIN_TABS_PER_DOMAIN", 2),
                    )
                    memory_stats = await _tab_pool.cleanup_idle_memory(
                        compact_idle_seconds=getattr(Config, "TAB_POOL_MEMORY_COMPACT_IDLE_SECONDS", 120.0),
                        reload_idle_seconds=getattr(Config, "TAB_POOL_MEMORY_RELOAD_IDLE_SECONDS", 900.0),
                        reload_min_gap_seconds=getattr(Config, "TAB_POOL_MEMORY_RELOAD_MIN_GAP_SECONDS", 45.0),
                        max_reloads_per_pass=getattr(Config, "TAB_POOL_MEMORY_MAX_RELOADS_PER_PASS", 1),
                        max_compacts_per_pass=getattr(Config, "TAB_POOL_MEMORY_MAX_COMPACTS_PER_PASS", 2),
                        force=pressure,
                    )
                    if (
                        memory_stats.get("compacted")
                        or memory_stats.get("reloaded")
                        or memory_stats.get("gc")
                        or memory_stats.get("media_unloaded")
                    ):
                        logger.debug("🧹 [TabPool-Memory] %s", memory_stats)
                except Exception as exc:
                    logger.debug(f"⚠️ [TabPool-GC] cleanup lỗi: {exc}")
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.debug(f"⚠️ browser_watchdog error: {exc}")


async def cleanup_browsers():
    global _shared_context, _edge_browser, _pw_instance, _cdp_connect_task, _cdp_retry_at, _cdp_last_error

    if _cdp_connect_task is not None:
        if not _cdp_connect_task.done():
            _cdp_connect_task.cancel()
        try:
            await asyncio.wait_for(asyncio.gather(_cdp_connect_task, return_exceptions=True), timeout=1.5)
        except asyncio.TimeoutError:
            pass
        _cdp_connect_task = None
    _cdp_retry_at = 0.0
    _cdp_last_error = None
    extra_tasks = list(_PENDING_VERIFY_TASKS.values()) + list(_PREWARM_TASKS.values())
    if _tab_pool is not None:
        for entries in list(_tab_pool._domains.values()):
            for entry in list(entries):
                ct = entry.pop("clean_task", None)
                if ct is not None and not ct.done():
                    extra_tasks.append(ct)
    for task in extra_tasks:
        if not task.done():
            task.cancel()
    if extra_tasks:
        try:
            await asyncio.wait_for(asyncio.gather(*extra_tasks, return_exceptions=True), timeout=2.0)
        except asyncio.TimeoutError:
            pass
    _PENDING_VERIFY_TASKS.clear()
    _PREWARM_TASKS.clear()
    try:
        import sys as _sys
        _bda = _sys.modules.get("browser_direct_api")
        if _bda is not None and hasattr(_bda, "stop_turnstile_keepalive"):
            await asyncio.wait_for(_bda.stop_turnstile_keepalive(), timeout=1.5)
    except Exception:
        pass
    _shared_context = None

    # Disconnect the automation client, preserving the user's Edge/windows.
    _edge_browser = None

    if _pw_instance is not None:
        pw = _pw_instance
        _pw_instance = None
        try:
            await asyncio.wait_for(pw.stop(), timeout=3.0)
        except Exception:
            pass


_PREWARM_LAST_AT: dict[str, float] = {}
_PREWARM_TASKS: dict[str, asyncio.Task] = {}


def prewarm_domain_tabs_nowait(domain: str) -> None:
    """Kích hoạt prewarm nền (không chặn luồng nhận tin) cho các tab rảnh của domain.

    Chỉ hoạt động khi ``TAB_PREWARM_ON_MESSAGE=true`` và ``tab_awake.py`` sẵn sàng.
    Tự động nhường ngay nếu một lượt submit thật giành khóa tab.
    """
    dom = _normalize_domain(domain)
    if not dom or _tab_awake is None or _tab_pool is None or not bot_state.is_running:
        return
    if not bool(getattr(Config, "TAB_PREWARM_ON_MESSAGE", False)):
        return
    if not _tab_awake.keepalive_enabled():
        return

    now = time.monotonic()
    min_gap = max(0.5, float(getattr(Config, "TAB_PREWARM_MIN_GAP_SECONDS", 5.0)))
    if now - _PREWARM_LAST_AT.get(dom, 0.0) < min_gap:
        return
    existing = _PREWARM_TASKS.get(dom)
    if existing is not None and not existing.done():
        return

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    _PREWARM_LAST_AT[dom] = now
    budget = max(0.5, float(getattr(Config, "TAB_PREWARM_BUDGET_SECONDS", 2.0)))

    async def _run_prewarm() -> None:
        try:
            entries = list(_tab_pool._domains.get(dom, ()))
            if not entries:
                return
            for entry in entries:
                page = entry.get("page")
                lock = entry.get("lock")
                if (
                    page is None
                    or lock is None
                    or lock.locked()
                    or entry.get("reserved")
                    or _verification_pending(page)
                    or safe_is_closed(page)
                ):
                    continue
                await _tab_awake.awake_page(page, timeout=min(2.0, budget))
                if not _tab_awake.hop_enabled():
                    continue
                spec = _DIRECT_API_SPECS.get(dom)
                wants_ts = dom in {"xx88code.com", "rr88live02.com", "gg88live.tv", "livemm88.net", "v79code.com", "e39code.com", "b33code.net", "codecm88.com", "getcodexx8bonus.pages.dev", "s8.codes"} or bool(
                    spec and spec.get("token_field")
                )
                if not wants_ts:
                    continue
                consumed = entry.setdefault("consumed_tokens", set())

                async def _has_token(_pg=page, _consumed=consumed) -> bool:
                    st = await asyncio.wait_for(_pg.evaluate(_READ_TURNSTILE_STATE_JS), timeout=1.5)
                    if not isinstance(st, dict) or not st.get("hasWidget"):
                        return True
                    tok = str(st.get("token") or "").strip()
                    return bool(tok and tok[:48] not in _consumed)

                await _tab_awake.hop_until(
                    page,
                    dom,
                    _has_token,
                    budget_s=budget,
                    abort_if=lambda _l=lock, _e=entry: _l.locked() or bool(_e.get("reserved")),
                    tag="prewarm",
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("⚠️ [TabAwake|%s] prewarm lỗi: %s", dom, exc)
        finally:
            if _PREWARM_TASKS.get(dom) is asyncio.current_task():
                _PREWARM_TASKS.pop(dom, None)

    _PREWARM_TASKS[dom] = loop.create_task(_run_prewarm(), name=f"tab-prewarm-{dom}")


async def tab_keepalive_loop():
    """Giữ tab luôn thức (qua tab_awake.py) + làm mới Turnstile an toàn không gây bão reload."""
    if _tab_awake is None or not _tab_awake.keepalive_enabled():
        logger.info("ℹ️ [TabAwake] Tắt hoặc thiếu tab_awake.py")
        return

    interval = max(4.0, float(getattr(Config, "TAB_KEEPALIVE_INTERVAL_SECONDS", 8.0)))
    concurrency = max(1, int(getattr(Config, "TAB_KEEPALIVE_CONCURRENCY", 2)))
    proactive_s = max(60.0, float(getattr(Config, "TURNSTILE_PROACTIVE_REFRESH_SECONDS", 210.0)))
    allowed_domains = _tab_awake.keepalive_domains()
    sem = asyncio.Semaphore(concurrency)
    logger.info(
        "☀️ [TabAwake] giữ tab luôn thức mỗi %.0fs (hop=%s, proactive_refresh=%.0fs)",
        interval, _tab_awake.hop_enabled(), proactive_s,
    )

    turnstile_domains = {"xx88code.com", "rr88live02.com", "gg88live.tv", "livemm88.net", "v79code.com", "e39code.com", "b33code.net", "codecm88.com", "getcodexx8bonus.pages.dev", "s8.codes"}
    reload_threshold_s = max(proactive_s, 300.0)
    last_global_reload = 0.0

    async def _maintain_one(domain: str, entry: dict) -> None:
        nonlocal last_global_reload
        page = entry.get("page")
        lock = entry.get("lock")
        if (
            page is None
            or lock is None
            or lock.locked()
            or entry.get("reserved")
            or _verification_pending(page)
            or safe_is_closed(page)
        ):
            return
        async with sem:
            if lock.locked() or entry.get("reserved") or safe_is_closed(page):
                return
            await _tab_awake.awake_page(page, timeout=2.0)
            if not TabPool._entry_idle(entry):
                return

            spec = _DIRECT_API_SPECS.get(domain)
            wants_turnstile = domain in turnstile_domains or bool(spec and spec.get("token_field"))
            if not wants_turnstile:
                return

            now = time.monotonic()
            try:
                st = await asyncio.wait_for(page.evaluate(_READ_TURNSTILE_STATE_JS), timeout=1.5)
            except Exception:
                return
            if not TabPool._entry_idle(entry):
                return
            if not isinstance(st, dict) or not st.get("hasWidget"):
                entry.pop("cached_token", None)
                return

            tok = str(st.get("token") or "").strip()
            consumed = entry.setdefault("consumed_tokens", set())
            if tok and tok[:48] not in consumed:
                entry["cached_token"] = tok
                if entry.get("last_token") != tok[:48]:
                    entry["last_token"] = tok[:48]
                    entry["token_seen_at"] = now
                    entry.pop("no_token_since", None)
                # Đào sẵn kho Token cho 4 site xả nhiều mã (xx88, v79, e39, b33)
                if domain in _token_pool_domains():
                    target_sz = _token_pool_target_size()
                    if _token_pool_push(domain, tok, now):
                        cur_sz = _token_pool_size(domain)
                        _buf = f" (đệm +{cur_sz - target_sz})" if cur_sz > target_sz else ""
                        logger.info("🔋 [TokenPool|%s] Nạp sẵn %s/%s token tươi%s", domain, min(cur_sz, target_sz), target_sz, _buf)
                    if _token_pool_size(domain) < target_sz:
                        last_pool_rst = float(entry.get("last_pool_reset_at", 0.0))
                        if now - last_pool_rst >= _token_pool_reset_cooldown():
                            await _soft_reset_turnstile(page)
                            entry["last_pool_reset_at"] = now
                            entry["last_soft_reset_at"] = now
                            entry.pop("cached_token", None)
                        return
                age = now - float(entry.get("token_seen_at", now))
                if age >= proactive_s:
                    acted = await _soft_reset_turnstile(page)
                    entry["last_soft_reset_at"] = now
                    entry["token_seen_at"] = now
                    entry.pop("cached_token", None)
                    logger.debug(
                        "🔄 [Turnstile-Fresh|%s] Reset mềm (sắp hết hạn (%.0fs), acted=%s)",
                        domain, age, acted,
                    )
                return

            entry.pop("cached_token", None)
            # Chưa có token tươi: chống bão reload 45s — chỉ reset mềm tối đa 1 lần / 30s,
            # và chỉ reload tab rảnh tối đa 1 lần / 180s nếu vẫn không có token.
            no_tok_since = float(entry.setdefault("no_token_since", now))
            last_soft = float(entry.get("last_soft_reset_at", 0.0))
            last_reload = float(entry.get("last_turnstile_reload_at", 0.0))
            if now - last_soft >= 30.0:
                acted = await _soft_reset_turnstile(page)
                entry["last_soft_reset_at"] = now
                logger.debug("🔄 [Turnstile-Fresh|%s] Reset mềm (chưa có token, acted=%s)", domain, acted)
            elif now - no_tok_since >= reload_threshold_s and now - last_reload >= reload_threshold_s and now - last_global_reload >= 30.0:
                if lock.locked() or entry.get("reserved") or safe_is_closed(page):
                    return
                last_global_reload = now
                entry["reserved"] = True
                try:
                    await page.reload(
                        wait_until="domcontentloaded",
                        timeout=int(getattr(Config, "PAGE_NAVIGATION_TIMEOUT", 10000)),
                    )
                    await _close_unwanted_popups(page)
                    entry["last_turnstile_reload_at"] = time.monotonic()
                    entry["no_token_since"] = time.monotonic()
                    logger.info("♻️ [Turnstile-Fresh|%s] Đã reload tab rảnh sau %.0fs không có token", domain, reload_threshold_s)
                except Exception as exc:
                    logger.debug("⚠️ [Turnstile-Fresh|%s] reload lỗi: %s", domain, exc)
                finally:
                    entry["reserved"] = False
                    if _tab_pool is not None:
                        _tab_pool._notify_available(domain)

    while bot_state.is_running:
        try:
            await asyncio.sleep(interval)
            if not bot_state.is_running:
                break
            _tab_awake.prune_closed()
            if _tab_pool is None:
                continue
            tasks = []
            for dom, entries in list(_tab_pool._domains.items()):
                if allowed_domains and dom.lower() not in allowed_domains:
                    continue
                for entry in list(entries):
                    tasks.append(_maintain_one(dom, entry))
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.debug("⚠️ [TabAwake] watchdog lỗi: %s", exc)

tab_awake_watchdog = tab_keepalive_loop