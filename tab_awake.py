"""Tab luôn thức + nhảy tab + tự động đưa toàn bộ cửa sổ Edge CDP lên thao tác.

Ba chức năng, đều KHÔNG giải/bypass captcha và KHÔNG click vào widget:

1. ``awake_page`` - giữ renderer của tab không bị freeze/sleep/throttle để khi có
   mã bot bắn được ngay, không phải chờ tab "thức dậy":
     * ``Page.setWebLifecycleState(active)``  -> bỏ trạng thái frozen.
     * ``Emulation.setFocusEmulationEnabled`` -> trang luôn tin là đang có focus.
     * giữ một Web Lock không bao giờ nhả      -> Chromium không freeze trang đang
       giữ lock.
     * ping ``page.evaluate``; nếu tab không trả lời (Edge "sleeping tab"/discard)
       thì kích hoạt lại tab bằng ``Page.bringToFront`` rồi ping lại.

2. ``hop_until`` - Turnstile/Cloudflare chạy trong iframe cross-origin và chỉ chạy
   khi tab thật sự VISIBLE. Trong mỗi cửa sổ Edge chỉ một tab visible, nên khi tab
   cần token mà đang ở nền thì "nhảy" sang tab đó (``Page.bringToFront``) và chờ
   widget của chính trang tự hoàn tất.

3. ``raise_all_browser_windows`` - Tự động đưa TẤT CẢ cửa sổ Edge thuộc phiên
   CDP hiện tại (ví dụ cả 2 cửa sổ trên 2 màn hình) nổi lên trên các ứng dụng khác
   (YouTube, Telegram, CMD...) mỗi khi bot nhập mã, đồng thời chuyển đúng tab của
   site đang thao tác trên từng cửa sổ mà KHÔNG cướp bàn phím/IME.

Mọi lỗi CDP/Win32 đều nuốt và trả về giá trị an toàn: module này không bao giờ
được phép làm hỏng luồng submit.
"""
from __future__ import annotations

import asyncio
import ctypes
import ctypes.wintypes
import os
from pathlib import Path
import subprocess
import time
from typing import Awaitable, Callable

from config import Config
from logger_setup import logger

_KEEPALIVE_JS = """
() => {
    try {
        if (!window.__autobotKeepAwake && navigator.locks && navigator.locks.request) {
            window.__autobotKeepAwake = true;
            navigator.locks.request('autobot-keepawake', {mode: 'shared'}, () => new Promise(() => {}))
                .catch(() => { window.__autobotKeepAwake = false; });
        }
    } catch (e) { window.__autobotKeepAwake = false; }
    return document.readyState || 'unknown';
}
"""
_PING_JS = "() => document.readyState || 'unknown'"

_WINDOW_TTL_SECONDS = 30.0  # người dùng có thể kéo tab sang cửa sổ khác
_CDP_PID_CACHE: tuple[int, int, float] = (0, 0, 0.0)  # (port, pid, ts)
_LAST_RAISE_ALL_AT: float = 0.0


class _PageState:
    __slots__ = ("page", "session", "focus_set", "window_id", "window_at")

    def __init__(self, page) -> None:
        self.page = page  # giữ tham chiếu mạnh để id(page) không bị tái sử dụng
        self.session = None
        self.focus_set = False
        self.window_id: int | None = None
        self.window_at = 0.0


_STATE: dict[int, _PageState] = {}
_WINDOW_LOCKS: dict[object, asyncio.Lock] = {}
_STATS = {
    "awake_ok": 0,
    "revived": 0,
    "dead": 0,
    "hops": 0,
    "hop_solved": 0,
    "hop_timeout": 0,
    "windows_raised": 0,
}


def stats() -> dict:
    return dict(_STATS)


# ---------------------------------------------------------------- config
def _cfg_bool(name: str, default: bool) -> bool:
    return bool(getattr(Config, name, default))


def _cfg_float(name: str, default: float) -> float:
    try:
        return float(getattr(Config, name, default))
    except (TypeError, ValueError):
        return float(default)


def keepalive_enabled() -> bool:
    return _cfg_bool("TAB_KEEPALIVE_ENABLED", True)


def hop_enabled() -> bool:
    return _cfg_bool("TAB_HOP_ENABLED", True)


def keepalive_domains() -> frozenset:
    raw = str(getattr(Config, "TAB_KEEPALIVE_DOMAINS", "") or "")
    return frozenset(item.strip().lower() for item in raw.split(",") if item.strip())


# ---------------------------------------------------------------- helpers
def _is_closed(page) -> bool:
    try:
        return bool(page.is_closed())
    except Exception:
        return True


def _state(page) -> _PageState:
    key = id(page)
    st = _STATE.get(key)
    if st is None or st.page is not page:
        st = _PageState(page)
        _STATE[key] = st
    return st


async def _session_for(page, timeout: float = 2.0):
    """Một CDP session cho mỗi tab, giữ sống (Emulation.* mất khi detach)."""
    st = _state(page)
    if st.session is None:
        st.session = await asyncio.wait_for(page.context.new_cdp_session(page), timeout=timeout)
        st.focus_set = False
    return st.session


async def _send(page, method: str, params: dict | None = None, timeout: float = 2.0):
    session = await _session_for(page, timeout=timeout)
    try:
        return await asyncio.wait_for(session.send(method, params or {}), timeout=timeout)
    except asyncio.TimeoutError:
        raise
    except Exception:
        st = _state(page)
        if st.session is session:
            st.session = None
            st.focus_set = False
        raise


async def window_id_of(page) -> int | None:
    """windowId của cửa sổ Edge chứa tab (Browser.getWindowForTarget), cache ngắn."""
    st = _state(page)
    now = time.monotonic()
    if st.window_at and now - st.window_at < _WINDOW_TTL_SECONDS:
        return st.window_id
    wid = None
    try:
        res = await _send(page, "Browser.getWindowForTarget", timeout=1.5)
        value = (res or {}).get("windowId")
        wid = int(value) if value is not None else None
    except Exception:
        wid = None
    st.window_id = wid
    st.window_at = now
    return wid


def _lease_lock(window_id: int | None, page) -> asyncio.Lock:
    key: object = ("win", window_id) if window_id is not None else ("page", id(page))
    lock = _WINDOW_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _WINDOW_LOCKS[key] = lock
    return lock


def prune_closed() -> int:
    """Gỡ state của tab đã đóng (gọi mỗi nhịp keep-alive)."""
    removed = 0
    for key, st in list(_STATE.items()):
        if _is_closed(st.page):
            _STATE.pop(key, None)
            removed += 1
            st.session = None
    if len(_WINDOW_LOCKS) > 64:
        for key, lock in list(_WINDOW_LOCKS.items()):
            if not lock.locked():
                _WINDOW_LOCKS.pop(key, None)
    return removed


async def bring_to_front(page, timeout: float = 3.0) -> bool:
    """Chọn tab trong Edge. KHÔNG cướp focus hệ điều hành."""
    try:
        await asyncio.wait_for(page.bring_to_front(), timeout=timeout)
        return True
    except Exception as exc:
        logger.debug("⚠️ [TabAwake] bring_to_front lỗi: %s", exc)
        return False


# ---------------------------------------------------------------- Win32 multi-window raise
def _find_cdp_edge_pid_sync(cdp_port: int) -> int:
    """Tìm PID của tiến trình msedge.exe đang lắng nghe cổng CDP (cache 15s)."""
    global _CDP_PID_CACHE
    now = time.monotonic()
    cached_port, cached_pid, cached_at = _CDP_PID_CACHE
    if cached_port == cdp_port and cached_pid > 0 and (now - cached_at) < 15.0:
        return cached_pid

    pid = 0
    try:
        import psutil  # type: ignore

        for conn in psutil.net_connections(kind="tcp"):
            if conn.laddr and conn.laddr.port == cdp_port and conn.status == "LISTEN" and conn.pid:
                pid = int(conn.pid)
                break
    except Exception:
        pid = 0

    if pid <= 0:
        try:
            import psutil  # type: ignore

            flag = f"--remote-debugging-port={cdp_port}"
            for proc in psutil.process_iter(["pid", "name", "cmdline"]):
                name = str(proc.info.get("name") or "").lower()
                if "msedge" not in name:
                    continue
                cmd = " ".join(proc.info.get("cmdline") or [])
                if flag in cmd:
                    pid = int(proc.info["pid"])
                    break
        except Exception:
            pid = 0

    _CDP_PID_CACHE = (cdp_port, pid, now)
    return pid


def _rect_matches_any_bounds(rect: tuple[int, int, int, int], bounds_list: list[dict]) -> bool:
    if not bounds_list:
        return False
    rx, ry, rw, rh = rect
    for b in bounds_list:
        try:
            bx = float(b.get("left", 0))
            by = float(b.get("top", 0))
            bw = float(b.get("width", 0))
            bh = float(b.get("height", 0))
        except (TypeError, ValueError):
            continue
        if bw <= 0 or bh <= 0:
            continue
        for scale in (1.0, 1.25, 1.5, 1.75, 2.0):
            if (
                abs(rx - bx * scale) <= 28
                and abs(ry - by * scale) <= 28
                and abs(rw - bw * scale) <= 36
                and abs(rh - bh * scale) <= 36
            ):
                return True
    return False


def _find_edge_cdp_hwnds_sync(cdp_port: int, cdp_bounds: list[dict] | None = None) -> list[int]:
    """Tìm TẤT CẢ cửa sổ Windows (HWND) thuộc phiên Edge CDP (không lấy nhầm Chrome/YouTube)."""
    if os.name != "nt":
        return []
    try:
        user32 = ctypes.windll.user32
        target_pid = _find_cdp_edge_pid_sync(cdp_port)
        pid_matches: list[int] = []
        bounds_matches: list[int] = []
        title_matches: list[int] = []

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)

        def _cb(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            cls_buf = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, cls_buf, 64)
            if cls_buf.value != "Chrome_WidgetWin_1":
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            rect = ctypes.wintypes.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            w = rect.right - rect.left
            h = rect.bottom - rect.top
            if w < 120 or h < 80:
                return True

            win_pid = ctypes.wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
            if target_pid > 0 and int(win_pid.value) == target_pid:
                pid_matches.append(int(hwnd))
                return True

            title_buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, title_buf, length + 1)
            title = title_buf.value.replace("\u200b", "").lower()
            is_edge_title = ("microsoft edge" in title) or title.endswith("- edge") or (" edge" in title)

            if cdp_bounds and _rect_matches_any_bounds((rect.left, rect.top, w, h), cdp_bounds):
                if is_edge_title or "chrome" not in title:
                    bounds_matches.append(int(hwnd))
            elif is_edge_title:
                title_matches.append(int(hwnd))
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        if pid_matches:
            return pid_matches
        if bounds_matches:
            return bounds_matches
        return title_matches
    except Exception as exc:
        logger.debug("⚠️ [TabAwake] EnumWindows lỗi: %s", exc)
        return []


def _raise_hwnds_no_activate_sync(hwnds: list[int]) -> int:
    """Đưa toàn bộ danh sách cửa sổ lên trên cùng Z-order mà KHÔNG cướp bàn phím/IME."""
    if os.name != "nt" or not hwnds:
        return 0
    user32 = ctypes.windll.user32
    HWND_TOPMOST = ctypes.wintypes.HWND(-1)
    HWND_NOTOPMOST = ctypes.wintypes.HWND(-2)
    # SWP_NOSIZE (0x0001) | SWP_NOMOVE (0x0002) | SWP_NOACTIVATE (0x0010) | SWP_SHOWWINDOW (0x0040)
    FLAGS = 0x0001 | 0x0002 | 0x0010 | 0x0040
    raised = 0
    for hwnd in hwnds:
        try:
            if not user32.IsWindow(hwnd):
                continue
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, FLAGS)
            user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, FLAGS)
            raised += 1
        except Exception:
            continue
    return raised


def _find_console_hwnd_sync() -> int:
    """Cửa sổ CMD của bot (conhost cổ điển; Windows Terminal thì tìm theo tiêu đề)."""
    if os.name != "nt":
        return 0
    try:
        user32 = ctypes.windll.user32
        hwnd = int(ctypes.windll.kernel32.GetConsoleWindow() or 0)
        if hwnd and user32.IsWindow(hwnd) and user32.IsWindowVisible(hwnd):
            return hwnd
        found = []
        EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)

        def _cb(h, _lp):
            try:
                if user32.IsWindowVisible(h):
                    buf = ctypes.create_unicode_buffer(256)
                    user32.GetWindowTextW(h, buf, 256)
                    if "Browser Bot - Edge CDP" in buf.value:
                        found.append(int(h))
            except Exception:
                pass
            return True

        user32.EnumWindows(EnumProc(_cb), 0)
        return found[0] if found else 0
    except Exception:
        return 0


def _raise_edge_cdp_windows_sync(cdp_port: int, cdp_bounds: list[dict] | None = None) -> int:
    hwnds = _find_edge_cdp_hwnds_sync(cdp_port, cdp_bounds)
    count = _raise_hwnds_no_activate_sync(hwnds)
    # Nâng Edge lên sẽ đè mất cửa sổ CMD của bot; nâng CMD lên lại (không cướp phím)
    # để luôn thấy log. Bật bằng KEEP_CONSOLE_VISIBLE=true trong .env.
    if count and os.getenv("KEEP_CONSOLE_VISIBLE", "false").strip().lower() in ("1", "true", "yes", "on"):
        con = _find_console_hwnd_sync()
        if con:
            _raise_hwnds_no_activate_sync([con])
    return count


async def show_page_window(page) -> bool:
    """Khôi phục cửa sổ chứa tab này, đẩy lên trên các app khác và chọn tab trong Edge."""
    if page is None or _is_closed(page):
        return False
    bounds_list: list[dict] = []
    try:
        async with asyncio.timeout(0.5):
            window = await _send(page, "Browser.getWindowForTarget")
            bounds = (window or {}).get("bounds") or {}
            if isinstance(bounds, dict) and bounds:
                bounds_list.append(bounds)
            if bounds.get("windowState") == "minimized":
                await _send(page, "Browser.setWindowBounds", {
                    "windowId": window["windowId"],
                    "bounds": {"windowState": "normal"},
                })
    except Exception as exc:
        logger.debug("[TabAwake] Không khôi phục được cửa sổ của tab: %s", exc)

    if os.name == "nt":
        try:
            cdp_port = int(getattr(Config, "EDGE_CDP_PORT", 9224) or 9224)
            await asyncio.to_thread(_raise_edge_cdp_windows_sync, cdp_port, bounds_list)
        except Exception:
            pass
    return await bring_to_front(page, timeout=0.5)


async def raise_all_browser_windows(
    domain_pages: list | None = None,
    active_page=None,
    *,
    all_context_pages: list | None = None,
    cdp_port: int | None = None,
    cooldown_s: float = 0.4,
) -> int:
    """Đưa TẤT CẢ cửa sổ Edge CDP lên trên cùng và chọn đúng tab của site trên mỗi cửa sổ.

    - Khôi phục mọi cửa sổ Edge đang thu nhỏ (minimized).
    - Nâng cả 2 cửa sổ Edge (2 màn hình) lên trên YouTube/Telegram/CMD bằng
      Win32 SetWindowPos (TOPMOST -> NOTOPMOST, SWP_NOACTIVATE) để không cướp phím.
    - Chuyển đúng tab đang dùng của site trên từng cửa sổ Edge.
    """
    global _LAST_RAISE_ALL_AT
    port = int(cdp_port or getattr(Config, "EDGE_CDP_PORT", 9224) or 9224)

    pages_to_activate: list = []
    seen_ids: set[int] = set()
    for pg in [*(domain_pages or []), active_page]:
        if pg is not None and not _is_closed(pg) and id(pg) not in seen_ids:
            seen_ids.add(id(pg))
            pages_to_activate.append(pg)

    probe_pages: list = list(pages_to_activate)
    for pg in (all_context_pages or []):
        if pg is not None and not _is_closed(pg) and id(pg) not in seen_ids:
            seen_ids.add(id(pg))
            probe_pages.append(pg)

    unique_windows: dict[int, dict] = {}
    page_win_map: dict[int, int | None] = {}

    async def _inspect_win(pg) -> None:
        try:
            res = await _send(pg, "Browser.getWindowForTarget", timeout=0.6)
            wid = res.get("windowId") if isinstance(res, dict) else None
            bounds = (res.get("bounds") or {}) if isinstance(res, dict) else {}
            if wid is not None:
                wid_int = int(wid)
                page_win_map[id(pg)] = wid_int
                if wid_int not in unique_windows:
                    unique_windows[wid_int] = dict(bounds)
                    if bounds.get("windowState") == "minimized":
                        await _send(
                            pg,
                            "Browser.setWindowBounds",
                            {"windowId": wid_int, "bounds": {"windowState": "normal"}},
                            timeout=0.6,
                        )
        except Exception:
            page_win_map[id(pg)] = None

    if probe_pages:
        await asyncio.gather(*(_inspect_win(pg) for pg in probe_pages[:12]), return_exceptions=True)

    activated_windows: set[int] = set()
    front_tasks = []
    ordered_activate = []
    if active_page is not None and not _is_closed(active_page):
        ordered_activate.append(active_page)
    for pg in pages_to_activate:
        if pg is not active_page:
            ordered_activate.append(pg)
    for pg in ordered_activate:
        wid = page_win_map.get(id(pg))
        if wid is not None and wid in activated_windows:
            continue
        if wid is not None:
            activated_windows.add(wid)
        front_tasks.append(bring_to_front(pg, timeout=0.6))
    if front_tasks:
        await asyncio.gather(*front_tasks, return_exceptions=True)

    now = time.monotonic()
    if os.name == "nt" and (now - _LAST_RAISE_ALL_AT) >= max(0.0, float(cooldown_s)):
        _LAST_RAISE_ALL_AT = now
        bounds_list = list(unique_windows.values())
        try:
            count = await asyncio.to_thread(_raise_edge_cdp_windows_sync, port, bounds_list)
            _STATS["windows_raised"] += int(count or 0)
            return int(count or 0)
        except Exception as exc:
            logger.debug("⚠️ [TabAwake] raise_all_browser_windows lỗi: %s", exc)
    return len(unique_windows)


# ---------------------------------------------------------------- 1) keep-awake
async def awake_page(page, *, timeout: float = 2.0) -> str:
    """Giữ một tab thức. Trả về: ok | revived | dead | closed."""
    if page is None or _is_closed(page):
        return "closed"
    st = _state(page)

    if _cfg_bool("TAB_KEEPALIVE_LIFECYCLE_ACTIVE", True):
        try:
            await _send(page, "Page.setWebLifecycleState", {"state": "active"}, timeout=timeout)
        except Exception as exc:
            logger.debug("[TabAwake] setWebLifecycleState bỏ qua: %s", exc)
    if _cfg_bool("TAB_KEEPALIVE_FOCUS_EMULATION", True) and not st.focus_set:
        try:
            await _send(page, "Emulation.setFocusEmulationEnabled", {"enabled": True}, timeout=timeout)
            st.focus_set = True
        except Exception as exc:
            logger.debug("[TabAwake] setFocusEmulationEnabled bỏ qua: %s", exc)

    script = _KEEPALIVE_JS if _cfg_bool("TAB_KEEPALIVE_WEB_LOCK", True) else _PING_JS
    try:
        await asyncio.wait_for(page.evaluate(script), timeout=timeout)
        _STATS["awake_ok"] += 1
        return "ok"
    except Exception as exc:
        if _is_closed(page):
            return "closed"
        logger.debug("[TabAwake] ping thất bại (%s) - thử kích hoạt lại tab", exc)

    if not _cfg_bool("TAB_KEEPALIVE_REVIVE", True):
        _STATS["dead"] += 1
        return "dead"
    lock = _lease_lock(await window_id_of(page), page)
    try:
        await asyncio.wait_for(lock.acquire(), timeout=timeout)
    except asyncio.TimeoutError:
        _STATS["dead"] += 1
        return "dead"
    try:
        if _is_closed(page):
            return "closed"
        await bring_to_front(page, timeout=max(timeout, 2.0))
        await asyncio.wait_for(page.evaluate(script), timeout=max(timeout, 4.0))
        _STATS["revived"] += 1
        return "revived"
    except Exception:
        _STATS["dead"] += 1
        return "dead"
    finally:
        lock.release()


# ---------------------------------------------------------------- 2) tab hopping
async def _safe_check(check: Callable[[], Awaitable[bool]]) -> bool:
    try:
        return bool(await check())
    except Exception:
        return True


async def hop_until(
    page,
    domain: str,
    check: Callable[[], Awaitable[bool]],
    *,
    budget_s: float,
    dwell_s: float | None = None,
    poll_s: float | None = None,
    abort_if: Callable[[], bool] | None = None,
    tag: str = "",
) -> bool:
    """Đưa tab lên trước và chờ ``check()`` đúng trong tối đa ``budget_s`` giây."""
    dwell = max(0.2, float(dwell_s if dwell_s is not None else _cfg_float("TAB_HOP_DWELL_SECONDS", 2.5)))
    poll = max(0.03, float(poll_s if poll_s is not None else _cfg_float("TAB_HOP_POLL_SECONDS", 0.10)))
    deadline = time.monotonic() + max(0.0, float(budget_s))

    if await _safe_check(check):
        return True
    if page is None or _is_closed(page):
        return False

    lock = _lease_lock(await window_id_of(page), page)
    hopped = False
    t0 = time.monotonic()
    while True:
        if abort_if is not None and abort_if():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            await asyncio.wait_for(lock.acquire(), timeout=remaining)
        except asyncio.TimeoutError:
            break
        try:
            if _is_closed(page):
                return False
            turn_end = min(deadline, time.monotonic() + dwell)
            await bring_to_front(page)
            if not hopped:
                hopped = True
                _STATS["hops"] += 1
            while True:
                if await _safe_check(check):
                    _STATS["hop_solved"] += 1
                    logger.debug(
                        "🦘 [TabAwake|%s]%s xác minh xong sau %.0f ms",
                        domain, f" {tag}" if tag else "", (time.monotonic() - t0) * 1000.0,
                    )
                    return True
                if abort_if is not None and abort_if():
                    return False
                if time.monotonic() >= turn_end:
                    break
                await asyncio.sleep(poll)
        finally:
            lock.release()
        await asyncio.sleep(0)
    _STATS["hop_timeout"] += 1
    logger.debug(
        "⏱️ [TabAwake|%s]%s hết %.1fs mà widget chưa xong", domain, f" {tag}" if tag else "", float(budget_s),
    )
    return False


# ---------------------------------------------------------------- 4) dual-window startup split & tab placement
def parse_window_size(spec: str) -> tuple[int, int] | None:
    """Parse shorthand window size like '792x689', '792 x 689', or '792,689' into (width, height)."""
    raw = str(spec or "").strip().lower()
    if not raw or raw == "auto" or "|" in raw:
        return None
    for sep in ("x", "×", "*", ","):
        if sep in raw:
            parts = [p.strip() for p in raw.split(sep)]
            if len(parts) == 2:
                try:
                    w, h = int(parts[0]), int(parts[1])
                except ValueError:
                    return None
                if w >= 200 and h >= 200:
                    return (w, h)
            return None
    return None


def parse_dual_window_geometry(spec: str) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None:
    """Parse 'x1,y1,w1,h1|x2,y2,w2,h2' into ((x1,y1,w1,h1), (x2,y2,w2,h2)). Returns None for 'auto' or 'WxH'."""
    raw = str(spec or "").strip()
    if not raw or raw.lower() == "auto" or "|" not in raw:
        return None
    parts = [p.strip() for p in raw.split("|", 1)]
    rects = []
    for part in parts:
        nums = [n.strip() for n in part.split(",")]
        if len(nums) != 4:
            return None
        try:
            x, y, w, h = (int(nums[0]), int(nums[1]), int(nums[2]), int(nums[3]))
        except ValueError:
            return None
        if w < 200 or h < 200:
            return None
        rects.append((x, y, w, h))
    return (rects[0], rects[1]) if len(rects) == 2 else None


def _find_edge_executable_sync() -> str:
    """Find msedge.exe on Windows for fallback --new-window creation."""
    candidates = [
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
        / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
        / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("LOCALAPPDATA", ""))
        / "Microsoft" / "Edge" / "Application" / "msedge.exe",
    ]
    for path in candidates:
        if path.is_file():
            return str(path)
    return ""


async def discover_windows(pages: list) -> dict[int, dict]:
    """Nhóm toàn bộ tab đang mở theo Chrome/Edge windowId (bỏ qua cache cũ)."""
    windows: dict[int, dict] = {}
    live_pages = [pg for pg in (pages or []) if pg is not None and not _is_closed(pg)]

    async def _probe(pg):
        try:
            res = await _send(pg, "Browser.getWindowForTarget", timeout=1.5)
            wid = res.get("windowId") if isinstance(res, dict) else None
            bounds = (res.get("bounds") or {}) if isinstance(res, dict) else {}
            if wid is not None:
                wid_int = int(wid)
                st = _state(pg)
                st.window_id = wid_int
                st.window_at = time.monotonic()
                return pg, wid_int, dict(bounds)
        except Exception:
            pass
        return pg, None, {}

    if live_pages:
        results = await asyncio.gather(*(_probe(pg) for pg in live_pages), return_exceptions=True)
        for item in results:
            if not isinstance(item, tuple) or len(item) != 3:
                continue
            pg, wid, bounds = item
            if wid is None:
                continue
            bucket = windows.setdefault(wid, {"windowId": wid, "bounds": bounds, "pages": []})
            if bounds and not bucket["bounds"]:
                bucket["bounds"] = bounds
            bucket["pages"].append(pg)
    return windows


async def ensure_second_window(
    browser,
    context,
    *,
    url: str = "about:blank",
    profile_dir: str = "",
    cdp_port: int = 9224,
    geometry: str = "792x689",
) -> tuple[int | None, int | None, object | None]:
    """Đảm bảo phiên Edge CDP có đúng ít nhất 2 cửa sổ độc lập (Trái & Phải).

    Trả về ``(left_wid, right_wid, newly_created_right_page)``.
    Nếu đã có sẵn >= 2 cửa sổ thì tái sử dụng 2 cửa sổ đó (trái -> phải), không mở cửa sổ thứ 3.
    """
    windows = await discover_windows(list(context.pages))
    if not windows:
        return None, None, None

    ordered_wids = sorted(
        windows.keys(),
        key=lambda wid: (int((windows[wid].get("bounds") or {}).get("left", 0) or 0), wid),
    )
    if len(ordered_wids) >= 2:
        return ordered_wids[0], ordered_wids[1], None

    left_wid = ordered_wids[0]
    existing_ids = {id(pg) for pg in context.pages}
    created_via_cdp = False

    # Cách 1: Tạo cửa sổ mới trực tiếp trong cùng phiên CDP qua Browser Target.createTarget(newWindow=True)
    if browser is not None and hasattr(browser, "new_browser_cdp_session"):
        browser_cdp = None
        try:
            browser_cdp = await asyncio.wait_for(browser.new_browser_cdp_session(), timeout=2.0)
            _create_params: dict = {"url": url, "newWindow": True}
            _sz = parse_window_size(geometry)
            _dual = parse_dual_window_geometry(geometry)
            if _dual is not None:
                _create_params["width"] = int(_dual[1][2])
                _create_params["height"] = int(_dual[1][3])
            elif _sz is not None:
                _create_params["width"] = int(_sz[0])
                _create_params["height"] = int(_sz[1])
            await asyncio.wait_for(
                browser_cdp.send("Target.createTarget", _create_params),
                timeout=3.0,
            )
            created_via_cdp = True
        except Exception as exc:
            logger.debug("⚠️ [DualWindow] Target.createTarget(newWindow=True) lỗi: %s", exc)
        finally:
            if browser_cdp is not None:
                try:
                    await browser_cdp.detach()
                except Exception:
                    pass

    async def _wait_for_second_window(timeout_s: float):
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            cur = await discover_windows(list(context.pages))
            other_wids = [w for w in cur if w != left_wid]
            if other_wids:
                r_wid = other_wids[0]
                r_pages = cur[r_wid]["pages"]
                new_pg = next((p for p in r_pages if id(p) not in existing_ids), r_pages[0] if r_pages else None)
                return r_wid, new_pg
            await asyncio.sleep(0.15)
        return None, None

    if created_via_cdp:
        right_wid, right_page = await _wait_for_second_window(3.0)
        if right_wid is not None:
            logger.info("🪟 [DualWindow] Đã tự động tách cửa sổ Edge thứ 2 qua CDP (win=%s | win=%s)", left_wid, right_wid)
            return left_wid, right_wid, right_page

    # Cách 2 (dự phòng Windows): Gọi msedge.exe --new-window cùng --user-data-dir để mở thêm cửa sổ vào cùng tiến trình CDP
    if os.name == "nt":
        edge_exe = await asyncio.to_thread(_find_edge_executable_sync)
        if edge_exe:
            cmd = [edge_exe]
            prof = str(profile_dir or "").strip()
            if not prof:
                default_prof = Path(__file__).resolve().parent / "edge_bot_profile"
                if default_prof.exists():
                    prof = str(default_prof)
            if prof:
                cmd.append(f"--user-data-dir={prof}")
            _sz2 = parse_window_size(geometry)
            _dual2 = parse_dual_window_geometry(geometry)
            if _dual2 is not None:
                cmd.append(f"--window-size={_dual2[1][2]},{_dual2[1][3]}")
            elif _sz2 is not None:
                cmd.append(f"--window-size={_sz2[0]},{_sz2[1]}")
            cmd.extend(["--new-window", url])
            try:
                subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                right_wid, right_page = await _wait_for_second_window(4.5)
                if right_wid is not None:
                    logger.info("🪟 [DualWindow] Đã mở cửa sổ Edge thứ 2 bằng --new-window (win=%s | win=%s)", left_wid, right_wid)
                    return left_wid, right_wid, right_page
            except Exception as exc:
                logger.warning("⚠️ [DualWindow] Không mở được cửa sổ thứ 2 bằng msedge.exe: %s", exc)

    logger.warning("⚠️ [DualWindow] Chưa tách được cửa sổ thứ 2 — tạm dùng 1 cửa sổ hiện có (win=%s)", left_wid)
    return left_wid, None, None


async def _read_screen_avail_rect(pages: tuple) -> tuple[int, int, int, int]:
    """Đọc vùng làm việc khả dụng (trừ Taskbar) theo đơn vị DIP của màn hình Edge đang mở."""
    screen_info = None
    for probe in pages:
        if probe is None or _is_closed(probe):
            continue
        try:
            screen_info = await asyncio.wait_for(
                probe.evaluate(
                    "() => ({x: Math.round(window.screen.availLeft || 0), "
                    "y: Math.round(window.screen.availTop || 0), "
                    "w: Math.round(window.screen.availWidth || 1920), "
                    "h: Math.round(window.screen.availHeight || 1040)})"
                ),
                timeout=1.5,
            )
            if isinstance(screen_info, dict) and int(screen_info.get("w") or 0) >= 640:
                break
        except Exception:
            continue
    sx = int((screen_info or {}).get("x") or 0)
    sy = int((screen_info or {}).get("y") or 0)
    sw = max(800, int((screen_info or {}).get("w") or 1920))
    sh = max(500, int((screen_info or {}).get("h") or 1040))
    return sx, sy, sw, sh


async def _apply_window_bounds(pg, wid: int, rect: tuple[int, int, int, int]) -> bool:
    x, y, w, h = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
    try:
        # Nếu cửa sổ đã đúng kích thước & vị trí (không thu nhỏ/phóng to) thì bỏ qua ngay
        cur_res = await _send(pg, "Browser.getWindowForTarget", timeout=1.0)
        cur = (cur_res or {}).get("bounds") or {}
        if (
            cur.get("windowState", "normal") == "normal"
            and abs(int(cur.get("left") or 0) - x) <= 12
            and abs(int(cur.get("top") or 0) - y) <= 12
            and abs(int(cur.get("width") or 0) - w) <= 24
            and abs(int(cur.get("height") or 0) - h) <= 24
        ):
            return True
        for attempt in range(2):
            if cur.get("windowState", "normal") != "normal" or attempt > 0:
                await _send(
                    pg,
                    "Browser.setWindowBounds",
                    {"windowId": wid, "bounds": {"windowState": "normal"}},
                    timeout=1.5,
                )
                await asyncio.sleep(0.04 if attempt == 0 else 0.10)
            await _send(
                pg,
                "Browser.setWindowBounds",
                {"windowId": wid, "bounds": {"left": x, "top": y, "width": w, "height": h}},
                timeout=1.5,
            )
            await asyncio.sleep(0.04)
            res = await _send(pg, "Browser.getWindowForTarget", timeout=1.2)
            got = (res or {}).get("bounds") or {}
            gw = int(got.get("width") or 0)
            gh = int(got.get("height") or 0)
            if abs(gw - w) <= 24 and abs(gh - h) <= 24:
                return True
            cur = got
        return True
    except Exception as exc:
        logger.debug("⚠️ [DualWindow] setWindowBounds win=%s lỗi: %s", wid, exc)
        return False


async def resize_browser_window(page, *, geometry: str = "792x689") -> bool:
    """Đặt kích thước cố định (vd '792x689') cho 1 cửa sổ Edge khi không tách 2 cửa sổ."""
    if page is None or _is_closed(page):
        return False
    wid = await window_id_of(page)
    if wid is None:
        return False
    dual = parse_dual_window_geometry(geometry)
    if dual is not None:
        rect = dual[0]
    else:
        size = parse_window_size(geometry)
        if size is None:
            return False
        w, h = size
        sx, sy, sw, sh = await _read_screen_avail_rect((page,))
        x = sx + max(0, (sw - w) // 2)
        y = sy + max(0, sh - h)
        rect = (x, y, w, h)
    ok = await _apply_window_bounds(page, wid, rect)
    if ok:
        logger.info("📐 [WindowSize] Đã đặt kích thước cửa sổ Edge=%s", rect)
    return ok


async def arrange_dual_windows(
    left_page,
    right_page,
    *,
    geometry: str = "792x689",
) -> bool:
    """Sắp xếp 2 cửa sổ Edge kề nhau Trái – Phải theo kích thước 'WxH' (vd '792x689'), tọa độ cố định, hoặc 'auto'."""
    if left_page is None or _is_closed(left_page):
        return False
    if right_page is None or _is_closed(right_page):
        return await resize_browser_window(left_page, geometry=geometry)
    left_wid = await window_id_of(left_page)
    right_wid = await window_id_of(right_page)
    if left_wid is None:
        return False
    if right_wid is None or left_wid == right_wid:
        return await resize_browser_window(left_page, geometry=geometry)

    parsed = parse_dual_window_geometry(geometry)
    if parsed is not None:
        left_rect, right_rect = parsed
    else:
        sx, sy, sw, sh = await _read_screen_avail_rect((left_page, right_page))
        size = parse_window_size(geometry)
        if size is not None:
            w, h = size
            gap = 4
            total_w = (w * 2) + gap
            x1 = sx + max(0, (sw - total_w) // 2)
            x2 = x1 + w + gap
            y = sy + max(0, sh - h)
            left_rect = (x1, y, w, h)
            right_rect = (x2, y, w, h)
        else:
            half_w = sw // 2
            left_rect = (sx, sy, half_w, sh)
            right_rect = (sx + half_w, sy, sw - half_w, sh)

    ok_l, ok_r = await asyncio.gather(
        _apply_window_bounds(left_page, left_wid, left_rect),
        _apply_window_bounds(right_page, right_wid, right_rect),
    )
    if ok_l and ok_r:
        logger.info(
            "📐 [DualWindow] geometry=%r → Trái=%s | Phải=%s",
            geometry,
            left_rect,
            right_rect,
        )
        return True
    return False


async def open_tab_in_window(context, target_wid: int | None, anchor_page, *, url: str = "about:blank"):
    """Mở tab mới ĐÚNG trong cửa sổ ``target_wid`` (không bị nhảy nhầm sang cửa sổ còn lại)."""
    if target_wid is None or anchor_page is None or _is_closed(anchor_page):
        return await context.new_page()

    anchor_url = ""
    try:
        anchor_url = str(anchor_page.url or "")
    except Exception:
        anchor_url = ""

    # Cách 1 (chính xác 100% theo cửa sổ gốc): click link <a target="_blank" rel="noopener"> trên anchor_page.
    # Chromium luôn gắn tab mới vào đúng cửa sổ chứa anchor_page dù OS focus đang ở cửa sổ nào.
    can_link_spawn = not anchor_url.lower().startswith(("edge://", "chrome://", "chrome-extension://", "devtools://"))
    if can_link_spawn:
        try:
            await asyncio.wait_for(
                anchor_page.evaluate(
                    """(href) => {
                        let a = document.getElementById('__autobot_spawn_tab');
                        if (!a) {
                            a = document.createElement('a');
                            a.id = '__autobot_spawn_tab';
                            a.target = '_blank';
                            a.rel = 'noopener';
                            a.style.cssText = 'position:fixed;left:2px;top:2px;width:8px;height:8px;opacity:0.01;z-index:2147483647;pointer-events:auto;';
                            (document.body || document.documentElement).appendChild(a);
                        }
                        a.href = href || 'about:blank';
                    }""",
                    url or "about:blank",
                ),
                timeout=1.5,
            )
            async with context.expect_page(timeout=3000) as pinfo:
                await anchor_page.locator("#__autobot_spawn_tab").click(force=True, timeout=2000)
            new_page = await pinfo.value
            try:
                await anchor_page.evaluate("() => { const a = document.getElementById('__autobot_spawn_tab'); if (a) a.remove(); }")
            except Exception:
                pass
            _state(new_page).window_at = 0.0
            got_wid = await window_id_of(new_page)
            if got_wid == target_wid:
                return new_page
            # Nếu vì lý do nào đó rơi khác cửa sổ, vẫn dùng được thay vì đóng mất
            return new_page
        except Exception as exc:
            logger.debug("⚠️ [DualWindow] link-spawn trên win=%s fallback sang new_page: %s", target_wid, exc)
            try:
                await anchor_page.evaluate("() => { const a = document.getElementById('__autobot_spawn_tab'); if (a) a.remove(); }")
            except Exception:
                pass

    # Cách 2 (dự phòng): kích hoạt cửa sổ đích rồi gọi context.new_page()
    try:
        await bring_to_front(anchor_page, timeout=1.5)
        await asyncio.sleep(0.08)
    except Exception:
        pass
    new_page = await context.new_page()
    _state(new_page).window_at = 0.0
    await window_id_of(new_page)
    return new_page