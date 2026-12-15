"""Multi-Site Turnstile Harvester & Cookie Sync Server — HYBRID v5.2.

Chạy máy chủ HTTP cục bộ (mặc định http://127.0.0.1:5000) ngay trên asyncio
event loop của bot bằng thư viện chuẩn (không cần cài thêm aiohttp/flask):

  - GET  /api/pool-status?domain=<domain>  : kiểm tra kho token của site (mục tiêu 8 token)
  - POST /api/harvest                      : nhận Turnstile token + cookie + UA từ Tampermonkey
  - POST /api/api-config                   : tự học endpoint & schema POST bắn giftcode của site
  - GET  /api/status                       : tổng hợp trạng thái kho token của cả 7 site

Cơ chế bắn SONG SONG ĐỒNG BỘ THEO TỪNG TIN NHẮN:
  - Mỗi site trong 7 site (RR88, XX88, GG88, MM88, B33, E39, V79) tích sẵn 8 token
    độc lập trong kho cục bộ.
  - Khi MỘT TIN NHẮN về có N mã (ví dụ 2, 4, 6 hoặc 8 mã), các worker nhận các mã
    của ĐÚNG TIN NHẮN ĐÓ (cùng khóa `(domain, batch_id)`) sẽ lấy token, lắp sẵn
    payload/header rồi đồng bộ tại barrier riêng của tin đó để bắn đồng loạt cùng
    lúc (song song đồng bộ các mã của tin đó).
  - Các tin nhắn khác hoặc kênh khác có `(domain, batch_id)` khác nhau nên KHÔNG
    chờ nhau và KHÔNG đồng bộ chéo toàn bộ kênh.
  - Tin chỉ có 1 mã (`sync_expected <= 1`) bỏ qua barrier (0ms) và bắn ngay lập tức.
  - Nếu kho token đang rỗng hoặc site chưa học được API endpoint -> trả về None để
    browser_adapter tự động fallback sang Edge CDP.
"""
from __future__ import annotations

import asyncio
import base64
import http.client
import json
import os
import ssl
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener, urlopen

from config import Config, _normalize_config_domain, get_effective_domain_accounts
import url_fallback as _url_fb  # PATCH_MARKER_2026-12-15-url-auto-learn
from dashboard import update_latency
from logger_setup import logger
from submission_outcomes import ResultStatus, classify_result, record_outcome

_CONFIG_FILE = Path("data/hybrid_api_configs.json")
_FALLBACK_SPEC_FILES = (
    Path("data/direct_api_specs.json"),
    Path("data/learned_api_templates.json"),
)
_MAX_BODY_BYTES = 1 * 1024 * 1024  # 1MB

# Ánh xạ mọi domain/mirror/tên ngắn về đúng canonical domain của bot.
_DOMAIN_ALIASES: dict[str, str] = {
    "rr88": "rr88live02.com",
    "rr88live01.com": "rr88live02.com",
    "rr88live02.com": "rr88live02.com",
    "liverr88.net": "rr88live02.com",
    "rr88live.live": "rr88live02.com",
    "xx88": "xx88code.com",
    "xx88code.com": "xx88code.com",
    "xx8": "getcodexx8bonus.pages.dev",
    "getcodexx8bonus.pages.dev": "getcodexx8bonus.pages.dev",
    "gg88": "gg88live.tv",
    "gg88live.tv": "gg88live.tv",
    "mm88": "livemm88.net",
    "livemm88.net": "livemm88.net",
    "mm88live.live": "livemm88.net",
    "b33": "b33code.net",
    "b33code.net": "b33code.net",
    "e39": "e39code.com",
    "e39code.com": "e39code.com",
    "v79": "v79code.com",
    "v79code.com": "v79code.com",
}

_DEFAULT_HYBRID_DOMAINS: tuple[str, ...] = (
    "rr88live02.com",
    "xx88code.com",
    "getcodexx8bonus.pages.dev",
    "gg88live.tv",
    "livemm88.net",
    "b33code.net",
    "e39code.com",
    "v79code.com",
)

# Các site bắn API trực tiếp từ Python không cần Turnstile token và không cần mở tab Edge.
_TOKENLESS_DIRECT_API_DOMAINS: frozenset[str] = frozenset({
    "getcodexx8bonus.pages.dev",
})

# Endpoint đã xác nhận sẵn; các site còn lại tự học qua Tampermonkey sniffer
# (POST /api/api-config) hoặc lượt fallback đầu tiên của browser_engine.py.
_DEFAULT_API_CONFIGS: dict[str, dict[str, Any]] = {
    "xx88code.com": {
        "url": "https://api.xx88code.com/codes/use-code-public",
        "content_type": "json",
        "field_user": "username",
        "field_code": "code",
        "field_token": "captchaToken",
        "requires_token": True,
        "headers": {},
        "extra_body": {},
    },
    "rr88live02.com": {
        "url": "https://api.rr88code.com/codes/use-code-public",
        "content_type": "json",
        "field_user": "username",
        "field_code": "code",
        "field_token": "captchaToken",
        "requires_token": True,
        "headers": {},
        "extra_body": {},
    },
    "getcodexx8bonus.pages.dev": {
        "url": "https://api.xx8web.vip/Promotion/GetCODEXX8Bonus",
        "content_type": "json",
        "field_user": "Account",
        "field_code": "Code",
        "field_token": "",
        "requires_token": False,
        "headers": {
            "Accept": "application/json, text/javascript, */*; q=0.01",
        },
        "extra_body": {},
    },
}

_SKIP_FORWARD_HEADERS = frozenset({
    "host",
    "content-length",
    "connection",
    "accept-encoding",
    "cookie",
    "user-agent",
    "origin",
    "referer",
})


def canonical_hybrid_domain(domain_or_url: str) -> str:
    raw = _normalize_config_domain(domain_or_url)
    if not raw:
        return ""
    if raw in _DOMAIN_ALIASES:
        return _DOMAIN_ALIASES[raw]
    for alias, canon in _DOMAIN_ALIASES.items():
        if "." in alias and raw.endswith("." + alias):
            return canon
    return raw


def is_hybrid_harvester_enabled() -> bool:
    return bool(getattr(Config, "HYBRID_HARVESTER_ENABLED", True))


def hybrid_harvester_domains() -> frozenset[str]:
    raw = getattr(Config, "HYBRID_HARVESTER_DOMAINS", _DEFAULT_HYBRID_DOMAINS)
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
    else:
        items = [str(part).strip() for part in (raw or ()) if str(part).strip()]
    if not items:
        items = list(_DEFAULT_HYBRID_DOMAINS)
    domains = {canonical_hybrid_domain(item) for item in items if canonical_hybrid_domain(item)}
    disabled_raw = str(getattr(Config, "DIRECT_INPAGE_API_DISABLED_DOMAINS", "") or "")
    disabled = {canonical_hybrid_domain(d) for d in disabled_raw.split(",") if d.strip()}
    for dom in _TOKENLESS_DIRECT_API_DOMAINS:
        if dom not in disabled:
            domains.add(dom)
    return frozenset(domains)


def is_hybrid_harvester_domain(domain_or_url: str) -> bool:
    if not is_hybrid_harvester_enabled():
        return False
    canon = canonical_hybrid_domain(domain_or_url)
    return bool(canon and canon in hybrid_harvester_domains())


def _append_code_history_safe(**kwargs) -> None:
    try:
        import sys
        ms = sys.modules.get("__main__")
        if ms is None or not hasattr(ms, "append_code_history"):
            import main_script as ms
        ms.append_code_history(**kwargs)
    except Exception as exc:
        logger.debug("⚠️ [HybridV5] append_code_history lỗi: %s", exc)


def _domain_has_unused_accounts_safe(domain: str) -> bool:
    try:
        import sys
        ms = sys.modules.get("__main__")
        if ms is None or not hasattr(ms, "has_unused_account_for_domain"):
            import main_script as ms
        fn = getattr(ms, "has_unused_account_for_domain", None)
        if callable(fn):
            return bool(fn(domain))
    except Exception:
        pass
    return True


class _KeepAliveHttpPool:
    """Shared HTTP/1.1 Keep-Alive connection pool dùng chung giữa mọi worker thread.

    - Dùng hàng đợi chia sẻ theo `(scheme, host, port, proxy_url)` thay cho `threading.local()`
      để cả 32 luồng đều tái sử dụng chung các socket TCP + TLS đã mở sẵn (loại bỏ miss khi đổi thread).
    - Hỗ trợ `warm_endpoint()` gửi `HEAD /` nhẹ định kỳ mỗi ~35s giữ nóng kết nối qua Cloudflare,
      cắt bỏ ~150-350ms bắt tay TCP+TLS ở phát bắn đầu tiên.
    - Tự động mở lại 1 lần nếu socket tái sử dụng bị máy chủ đóng ngầm do idle timeout.
    """

    def __init__(self, max_per_key: int = 8, max_idle_seconds: float = 40.0):
        self._max_per_key = max(2, int(max_per_key))
        self._max_idle_seconds = max(15.0, float(max_idle_seconds))
        self._ssl_ctx = ssl.create_default_context()
        self._pool_lock = threading.Lock()
        self._pools: dict[tuple[str, str, int, str], deque[tuple[http.client.HTTPConnection, float]]] = {}
        self._all_conns: set[http.client.HTTPConnection] = set()

    def _register_conn(self, conn: http.client.HTTPConnection) -> None:
        with self._pool_lock:
            self._all_conns.add(conn)

    def _close_conn(self, conn: http.client.HTTPConnection | None) -> None:
        if conn is None:
            return
        try:
            conn.close()
        except Exception:
            pass
        with self._pool_lock:
            self._all_conns.discard(conn)

    def _checkout(self, key: tuple[str, str, int, str]) -> http.client.HTTPConnection | None:
        now = time.monotonic()
        stale: list[http.client.HTTPConnection] = []
        picked: http.client.HTTPConnection | None = None
        with self._pool_lock:
            dq = self._pools.get(key)
            while dq:
                conn, last_used = dq.pop()  # LIFO: ưu tiên socket mới hoạt động gần nhất
                if (now - last_used) <= self._max_idle_seconds:
                    picked = conn
                    break
                stale.append(conn)
                self._all_conns.discard(conn)
        for old_c in stale:
            try:
                old_c.close()
            except Exception:
                pass
        return picked

    def _checkin(self, key: tuple[str, str, int, str], conn: http.client.HTTPConnection) -> None:
        now = time.monotonic()
        evicted: http.client.HTTPConnection | None = None
        with self._pool_lock:
            dq = self._pools.setdefault(key, deque())
            dq.append((conn, now))
            if len(dq) > self._max_per_key:
                evicted, _ = dq.popleft()
                self._all_conns.discard(evicted)
        if evicted is not None:
            try:
                evicted.close()
            except Exception:
                pass

    def warm_endpoint(self, url: str, timeout_s: float = 4.0, proxy_url: str = "") -> str:
        """Gửi 1 gói HEAD cực nhẹ giữ ấm socket TCP+TLS. Trả 'ok' | 'proxy_407' | 'err'."""
        parsed = urlsplit(url)
        scheme = (parsed.scheme or "https").lower()
        host = parsed.hostname or ""
        if not host:
            return "err"
        port = parsed.port or (443 if scheme == "https" else 80)
        key = (scheme, host, port, proxy_url or "")
        conn = self._checkout(key)
        reused = conn is not None
        if conn is None:
            try:
                conn = self._create_connection(scheme, host, port, proxy_url, timeout_s)
            except Exception as exc:
                low = str(exc).lower()
                if proxy_url and ("407" in low or "proxy authentication" in low or "tunnel connection failed" in low):
                    return "proxy_407"
                return "err"
        else:
            conn.timeout = timeout_s
            if conn.sock is not None:
                try:
                    conn.sock.settimeout(timeout_s)
                except Exception:
                    pass
        try:
            conn.request(
                "HEAD",
                "/",
                headers={
                    "Host": host,
                    "Connection": "keep-alive",
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
                },
            )
            resp = conn.getresponse()
            resp.read()
            conn_hdr = str(resp.getheader("Connection") or "").lower()
            if resp.will_close or "close" in conn_hdr:
                self._close_conn(conn)
                return "err"
            self._checkin(key, conn)
            return "ok"
        except Exception as exc:
            self._close_conn(conn)
            low = str(exc).lower()
            if proxy_url and ("407" in low or "proxy authentication" in low or "tunnel connection failed" in low):
                return "proxy_407"
            if reused:
                # Socket cũ hết hạn idle -> mở mới 1 socket nóng ngay
                return self.warm_endpoint(url, timeout_s=timeout_s, proxy_url=proxy_url)
            return "err" 

    def _create_connection(
        self,
        scheme: str,
        host: str,
        port: int,
        proxy_url: str,
        timeout_s: float,
    ) -> http.client.HTTPConnection:
        if proxy_url:
            px = urlsplit(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
            px_host = px.hostname or ""
            px_port = px.port or (443 if px.scheme == "https" else 80)
            px_headers: dict[str, str] = {}
            if px.username is not None:
                u = unquote(px.username)
                p = unquote(px.password or "")
                b64 = base64.b64encode(f"{u}:{p}".encode("utf-8")).decode("ascii")
                px_headers["Proxy-Authorization"] = f"Basic {b64}"
            if scheme == "https":
                conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                    px_host, px_port, timeout=timeout_s, context=self._ssl_ctx
                )
                conn.set_tunnel(host, port, headers=px_headers or None)
            else:
                conn = http.client.HTTPConnection(px_host, px_port, timeout=timeout_s)
                if px_headers:
                    conn._bot_proxy_auth = px_headers["Proxy-Authorization"]  # type: ignore[attr-defined]
        else:
            if scheme == "https":
                conn = http.client.HTTPSConnection(
                    host, port, timeout=timeout_s, context=self._ssl_ctx
                )
            else:
                conn = http.client.HTTPConnection(host, port, timeout=timeout_s)
        self._register_conn(conn)
        return conn

    def post(
        self,
        url: str,
        body_bytes: bytes,
        headers: dict[str, str],
        timeout_s: float,
        proxy_url: str = "",
    ) -> dict[str, Any]:
        started = time.perf_counter()
        parsed = urlsplit(url)
        scheme = (parsed.scheme or "https").lower()
        host = parsed.hostname or ""
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        req_headers = {k: v for k, v in headers.items() if str(k).lower() != "connection"}
        req_headers["Connection"] = "keep-alive"
        req_headers["Content-Length"] = str(len(body_bytes))
        req_headers.setdefault("Accept-Encoding", "identity")
        if scheme == "http" and proxy_url:
            request_target = url
        else:
            request_target = path

        key = (scheme, host, port, proxy_url or "")

        for attempt in range(2):
            request_sent = False  # PATCH_MARKER_2026-12-15-ambiguous-direct
            conn = self._checkout(key)
            reused = conn is not None
            if conn is None:
                try:
                    conn = self._create_connection(scheme, host, port, proxy_url, timeout_s)
                except Exception as exc:
                    return {
                        "ok": False,
                        "status": 0,
                        "text": "",
                        "retry_after": "",
                        "ms": (time.perf_counter() - started) * 1000.0,
                        "error": f"{type(exc).__name__}: {exc}",
                        "request_sent": False,
                    }
            else:
                conn.timeout = timeout_s
                if conn.sock is not None:
                    try:
                        conn.sock.settimeout(timeout_s)
                    except Exception:
                        pass

            send_headers = dict(req_headers)
            if scheme == "http" and proxy_url:
                px_auth = getattr(conn, "_bot_proxy_auth", "")
                if px_auth:
                    send_headers["Proxy-Authorization"] = px_auth

            try:
                conn.request("POST", request_target, body=body_bytes, headers=send_headers)
                request_sent = True
                resp = conn.getresponse()
                status = int(resp.status)
                raw_bytes = resp.read()
                raw_text = raw_bytes.decode("utf-8", errors="replace")
                retry_after = resp.getheader("Retry-After") or resp.getheader("X-RateLimit-Reset") or ""
                conn_hdr = str(resp.getheader("Connection") or "").lower()
                if resp.will_close or "close" in conn_hdr:
                    self._close_conn(conn)
                else:
                    self._checkin(key, conn)
                return {
                    "ok": True,
                    "status": status,
                    "text": raw_text,
                    "retry_after": retry_after,
                    "ms": (time.perf_counter() - started) * 1000.0,
                    "error": "",
                }
            except (
                http.client.RemoteDisconnected,
                http.client.BadStatusLine,
                http.client.CannotSendRequest,
                http.client.ResponseNotReady,
                BrokenPipeError,
                ConnectionResetError,
                ssl.SSLError,
            ) as exc:
                self._close_conn(conn)
                if reused and attempt == 0:
                    # Socket Keep-Alive cũ đã bị server đóng do idle -> mở socket mới gửi lại 1 lần
                    continue
                return {
                    "ok": False,
                    "status": 0,
                    "text": "",
                    "retry_after": "",
                    "ms": (time.perf_counter() - started) * 1000.0,
                    "error": f"{type(exc).__name__}: {exc}",
                    "request_sent": request_sent,
                }
            except (http.client.HTTPException, OSError, TimeoutError) as exc:
                self._close_conn(conn)
                return {
                    "ok": False,
                    "status": 0,
                    "text": "",
                    "retry_after": "",
                    "ms": (time.perf_counter() - started) * 1000.0,
                    "error": f"{type(exc).__name__}: {exc}",
                    "request_sent": request_sent,
                }

        return {
            "ok": False,
            "status": 0,
            "text": "",
            "retry_after": "",
            "ms": (time.perf_counter() - started) * 1000.0,
            "error": "ConnectionError: keepalive retry exhausted",
        }

    def close_all(self) -> None:
        with self._pool_lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
            self._pools.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass



# PATCH_MARKER_2026-12-15-ambiguous-direct
# Request direct đã gửi đi nhưng không có phản hồi (read timeout/reset): server CÓ THỂ đã xử lý.
# Lần gửi lại qua Edge sau đó nếu báo "đã dùng/hết hạn" thì chưa chắc là thất bại thật.
_AMBIGUOUS_DIRECT: dict[tuple[str, str, str], float] = {}
_AMBIGUOUS_DIRECT_TTL_S = 120.0
_AMBIGUOUS_DIRECT_MAX = 512
_AMBIGUOUS_LOCK = threading.Lock()


def _ambiguous_key(domain: str, user: str, code: str) -> tuple[str, str, str]:
    return (str(domain or "").strip().lower(), str(user or "").strip(), str(code or "").strip().upper())


def mark_ambiguous_direct(domain: str, user: str, code: str) -> None:
    now = time.monotonic()
    with _AMBIGUOUS_LOCK:
        if len(_AMBIGUOUS_DIRECT) >= _AMBIGUOUS_DIRECT_MAX:
            for k in [k for k, t in _AMBIGUOUS_DIRECT.items() if now - t > _AMBIGUOUS_DIRECT_TTL_S]:
                _AMBIGUOUS_DIRECT.pop(k, None)
            while len(_AMBIGUOUS_DIRECT) >= _AMBIGUOUS_DIRECT_MAX:
                _AMBIGUOUS_DIRECT.pop(next(iter(_AMBIGUOUS_DIRECT)), None)
        _AMBIGUOUS_DIRECT[_ambiguous_key(domain, user, code)] = now


def pop_ambiguous_direct(domain: str, user: str, code: str) -> bool:
    """True nếu (domain,user,code) vừa có lần direct 'chưa rõ kết quả' trong TTL; luôn xóa dấu."""
    now = time.monotonic()
    with _AMBIGUOUS_LOCK:
        marked_at = _AMBIGUOUS_DIRECT.pop(_ambiguous_key(domain, user, code), None)
    return marked_at is not None and (now - marked_at) <= _AMBIGUOUS_DIRECT_TTL_S


def _format_api_response_text(domain: str, endpoint: str, status_code: int, raw_text: str) -> str:
    if status_code == 429:
        return "HTTP 429"
    stripped = str(raw_text or "").strip()
    if not stripped:
        return ""
    try:
        payload = json.loads(stripped)
    except Exception:
        return stripped[:4000]
    if not isinstance(payload, dict):
        return stripped[:4000]

    if domain == "getcodexx8bonus.pages.dev":
        msg_str = str(payload.get("message") or payload.get("msg") or "").strip()
        code_val = payload.get("code")
        if str(code_val) == "429":
            return f"HTTP 429 {msg_str}".strip()
        if msg_str:
            return msg_str[:4000]

    is_public_code_api = endpoint.partition("?")[0].endswith("/codes/use-code-public")
    data_obj = payload.get("data") if is_public_code_api else None
    points_val = data_obj.get("pointsAdded") if isinstance(data_obj, dict) else None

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
                if value is data_obj and k == "pointsAdded":
                    continue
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
    text = " ".join(parts)[:4000]
    if is_public_code_api and classify_result(text) in (
        ResultStatus.SUCCESS_POINTS,
        ResultStatus.SUCCESS_NO_POINTS,
    ):
        if not (200 <= status_code < 300):
            return ""
        if type(points_val) is int and points_val >= 0:
            if points_val > 0:
                return f"Sử dụng code thành công! Đã cộng {points_val} điểm"
            return "Sử dụng code thành công!"
    return text


@dataclass
class _HarvestedToken:
    token: str
    harvested_at: float
    cookie: str = ""
    ua: str = ""
    origin: str = ""
    referer: str = ""
    user: str = ""
    tab_id: str = ""


@dataclass
class _SiteSessionContext:
    cookie: str = ""
    ua: str = ""
    origin: str = ""
    referer: str = ""
    users: dict[str, float] = field(default_factory=dict)
    updated_at: float = 0.0


@dataclass
class _MessageSyncGroup:
    """Barrier đồng bộ RIÊNG cho các mã của cùng 1 tin nhắn trên 1 domain."""
    expected: int
    event: asyncio.Event
    created_at: float
    arrived: int = 0
    released: bool = False


def parse_domain_stagger_ms(raw: str | dict[str, float] | None) -> dict[str, float]:
    """Parse 'e39code.com:1500,v79code.com:1200' -> {'e39code.com': 1.5, 'v79code.com': 1.2} (seconds)."""
    out: dict[str, float] = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            dom = canonical_hybrid_domain(str(k))
            try:
                ms = float(v)
            except (TypeError, ValueError):
                continue
            if dom and ms > 0:
                out[dom] = ms / 1000.0
        return out
    for part in str(raw or "").split(","):
        item = part.strip()
        if not item or ":" not in item:
            continue
        dom_raw, ms_raw = item.split(":", 1)
        dom = canonical_hybrid_domain(dom_raw)
        try:
            ms = float(ms_raw.strip())
        except ValueError:
            continue
        if dom and ms > 0:
            out[dom] = ms / 1000.0
    return out



@dataclass
class _ProxyEndpoint:
    host_port: str
    proxy_url: str
    fetched_at: float
    expires_at: float
    next_rotate_at: float
    location: str = ""
    isp: str = ""


class _TMProxyManager:
    """Quản lý 1 TMProxy xoay (Rotating IPv4) kết hợp mạng nhà an toàn cho HybridV5.

    - Khởi động gọi `get-current-proxy` lấy IP đang sống (không phí lượt xoay).
    - Chế độ `smart` (mặc định): giữ nguyên IP trong suốt vòng đời (~50-60 phút), chỉ gọi
      `get-new-proxy` khi IP sắp hết hạn (<90s) hoặc khi gặp 429/lỗi mạng liên tiếp và đã
      hết thời gian chờ xoay (mặc định 310s ~ 5 phút 10 giây).
    - Chế độ `interval`: tự gọi `get-new-proxy` mỗi `rotate_interval_seconds` (mặc định 310s).
    - Nếu 1 domain trả `CAPTCHA_INVALID` 2 lần liên tiếp qua proxy (dấu hiệu site kiểm tra
      `remoteip` của Turnstile), tự tạm chuyển riêng domain đó về mạng nhà để không cháy mã.
    """

    def __init__(
        self,
        *,
        enabled: bool = False,
        mode: str = "second_account",
        domains: frozenset[str] | tuple[str, ...] = (),
        static_proxy: str = "",
        api_key: str = "",
        api_base: str = "https://tmproxy.com/api/proxy",
        username: str = "",
        password: str = "",
        use_auth: bool = True,
        rotate_mode: str = "smart",
        min_rotate_seconds: float = 310.0,
        rotate_interval_seconds: float = 310.0,
        refresh_before_expire_seconds: float = 90.0,
        rotate_on_429_streak: int = 2,
        captcha_bypass_seconds: float = 600.0,
        id_location: int = 0,
        direct_accounts: str = "",
        proxy_accounts: str = "",
    ):
        self.enabled = bool(enabled) and (bool(api_key.strip()) or bool(static_proxy.strip()))
        self.mode = str(mode or "second_account").strip().lower()
        if self.mode not in {"second_account", "round_robin", "all", "off"}:
            self.mode = "second_account"
        if self.mode == "off":
            self.enabled = False
        self.domains: frozenset[str] = frozenset(
            canonical_hybrid_domain(d) for d in (domains or ()) if canonical_hybrid_domain(d)
        )
        self.static_proxy = str(static_proxy or "").strip()
        self.api_key = str(api_key or "").strip()
        self.api_base = str(api_base or "https://tmproxy.com/api/proxy").strip().rstrip("/")
        self.username = str(username or "").strip()
        self.password = str(password or "").strip()
        self.use_auth = bool(use_auth)
        self.rotate_mode = str(rotate_mode or "smart").strip().lower()
        if self.rotate_mode not in {"smart", "interval"}:
            self.rotate_mode = "smart"
        self.min_rotate_seconds = max(60.0, float(min_rotate_seconds or 310.0))
        self.rotate_interval_seconds = max(60.0, float(rotate_interval_seconds or 310.0))
        self.refresh_before_expire_seconds = max(30.0, float(refresh_before_expire_seconds or 90.0))
        self.rotate_on_429_streak = max(1, int(rotate_on_429_streak or 2))
        self.captcha_bypass_seconds = max(60.0, float(captcha_bypass_seconds or 600.0))
        self.id_location = int(id_location or 0)
        self._explicit_direct = self._parse_account_pins(direct_accounts)
        self._explicit_proxy = self._parse_account_pins(proxy_accounts)

        self._endpoint: _ProxyEndpoint | None = None
        self._refresh_lock = asyncio.Lock()
        self._bg_task: asyncio.Task | None = None
        self._running = False
        self._rr_counter: dict[str, int] = {}
        self._rate_limit_streak: int = 0
        self._network_error_streak: int = 0
        self._captcha_streak_by_domain: dict[str, int] = {}
        self._domain_bypass_until: dict[str, float] = {}
        self._last_error: str = ""
        self._rotations: int = 0

        if self.static_proxy and not self.api_key:
            url = self._normalize_proxy_url(self.static_proxy)
            now = time.monotonic()
            self._endpoint = _ProxyEndpoint(
                host_port=self._strip_creds(url),
                proxy_url=url,
                fetched_at=now,
                expires_at=now + 86400.0 * 365.0,
                next_rotate_at=now + 86400.0 * 365.0,
            )

    @staticmethod
    def _strip_creds(proxy_url: str) -> str:
        raw = str(proxy_url or "").strip()
        if "://" in raw:
            raw = raw.split("://", 1)[1]
        if "@" in raw:
            raw = raw.rsplit("@", 1)[1]
        return raw.rstrip("/")

    def _normalize_proxy_url(self, host_or_url: str, user: str = "", pw: str = "") -> str:
        raw = str(host_or_url or "").strip()
        if not raw:
            return ""
        if "://" in raw:
            return raw
        u = str(user or self.username or "").strip()
        p = str(pw or self.password or "").strip()
        if self.use_auth and u and p:
            return f"http://{quote(u, safe='')}:{quote(p, safe='')}@{raw}"
        return f"http://{raw}"

    def _tmproxy_api_call_sync(self, endpoint_name: str, extra_payload: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self.api_base}/{endpoint_name.lstrip('/')}"
        body_obj: dict[str, Any] = {"api_key": self.api_key}
        if extra_payload:
            body_obj.update(extra_payload)
        body = json.dumps(body_obj).encode("utf-8")
        req = Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "AutoBot-TMProxy/1.0",
            },
            method="POST",
        )
        # Luôn gọi API TMProxy trực tiếp bằng mạng nhà (không đi qua proxy cũ)
        opener = build_opener(ProxyHandler({}))
        try:
            with opener.open(req, timeout=10.0) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw else {}
        except HTTPError as exc:
            try:
                raw = exc.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw else {"code": int(exc.code or -1), "message": str(exc)}
            except Exception:
                return {"code": int(exc.code or -1), "message": str(exc)}
        except Exception as exc:
            return {"code": -1, "message": f"{type(exc).__name__}: {exc}"}

    def _apply_api_data(self, data: dict[str, Any], *, rotated: bool = False) -> _ProxyEndpoint | None:
        if not isinstance(data, dict):
            return None
        https_addr = str(data.get("https") or "").strip()
        if not https_addr or ":" not in https_addr:
            return None
        u = str(data.get("username") or self.username or "").strip()
        p = str(data.get("password") or self.password or "").strip()
        proxy_url = self._normalize_proxy_url(https_addr, user=u, pw=p)
        now = time.monotonic()
        try:
            timeout_s = float(data.get("timeout") or 0)
        except (TypeError, ValueError):
            timeout_s = 0.0
        if timeout_s <= 0:
            timeout_s = 1800.0
        try:
            next_req = float(data.get("next_request") or 0)
        except (TypeError, ValueError):
            next_req = 0.0
        if next_req <= 0:
            next_req = self.min_rotate_seconds if rotated else 10.0

        prev_hp = self._endpoint.host_port if self._endpoint else ""
        ep = _ProxyEndpoint(
            host_port=https_addr,
            proxy_url=proxy_url,
            fetched_at=now,
            expires_at=now + timeout_s,
            next_rotate_at=now + max(5.0, next_req),
            location=str(data.get("location_name") or "").strip(),
            isp=str(data.get("isp_name") or "").strip(),
        )
        self._endpoint = ep
        self._last_error = ""
        self._rate_limit_streak = 0
        self._network_error_streak = 0
        if rotated and https_addr != prev_hp:
            self._rotations += 1
        logger.info(
            "🌐 [TMProxy] %s IP=%s (%s%s) | còn sống %.0fs | đổi tiếp sau %.0fs",
            "Đã xoay sang" if (rotated and https_addr != prev_hp) else "Đang dùng",
            ep.host_port,
            ep.location or "VN",
            f"/{ep.isp}" if ep.isp else "",
            timeout_s,
            max(0.0, ep.next_rotate_at - now),
        )
        return ep

    async def refresh_proxy(
        self,
        executor: ThreadPoolExecutor,
        *,
        force_new: bool = False,
        reason: str = "",
        invalid_proxy_url: str = "",
    ) -> _ProxyEndpoint | None:
        if not self.enabled:
            return None
        if not self.api_key:
            return self._endpoint
        async with self._refresh_lock:
            now = time.monotonic()
            ep = self._endpoint
            if invalid_proxy_url:
                if ep is not None and ep.proxy_url and ep.proxy_url != invalid_proxy_url and ep.expires_at > now:
                    return ep
            elif (
                not force_new
                and ep is not None
                and (ep.expires_at - now) > self.refresh_before_expire_seconds
            ):
                return ep

            loop = asyncio.get_running_loop()
            if invalid_proxy_url:
                res_sync = await loop.run_in_executor(executor, self._tmproxy_api_call_sync, "get-current-proxy", None)
                if isinstance(res_sync, dict) and int(res_sync.get("code", -1)) == 0 and isinstance(res_sync.get("data"), dict):
                    applied_sync = self._apply_api_data(res_sync["data"], rotated=False)
                    if applied_sync is not None and applied_sync.proxy_url != invalid_proxy_url:
                        return applied_sync

            # Khởi động lần đầu (ep is None, force_new=False): ưu tiên get-current-proxy trước
            # để lấy ngay IP đang sống (~50 phút) mà không đốt lượt xoay.
            want_new = (
                force_new
                or bool(invalid_proxy_url)
                or (ep is not None and (ep.expires_at - now) <= self.refresh_before_expire_seconds)
            )
            can_new = ep is None or now >= ep.next_rotate_at

            if want_new and can_new:
                extra = {"id_location": self.id_location} if self.id_location > 0 else {}
                res = await loop.run_in_executor(executor, self._tmproxy_api_call_sync, "get-new-proxy", extra)
                if isinstance(res, dict) and int(res.get("code", -1)) == 0 and isinstance(res.get("data"), dict):
                    applied = self._apply_api_data(res["data"], rotated=True)
                    if applied is not None:
                        return applied
                if isinstance(res, dict):
                    data_err = res.get("data") if isinstance(res.get("data"), dict) else {}
                    try:
                        wait_more = float(data_err.get("next_request") or 0)
                    except (TypeError, ValueError):
                        wait_more = 0.0
                    if wait_more > 0 and self._endpoint is not None:
                        self._endpoint.next_rotate_at = time.monotonic() + wait_more
                    msg = str(res.get("message") or "").strip()
                    if msg:
                        logger.debug("ℹ️ [TMProxy] get-new-proxy (%s): %s", reason or "auto", msg)

            res_cur = await loop.run_in_executor(executor, self._tmproxy_api_call_sync, "get-current-proxy", None)
            if isinstance(res_cur, dict) and int(res_cur.get("code", -1)) == 0 and isinstance(res_cur.get("data"), dict):
                applied = self._apply_api_data(res_cur["data"], rotated=False)
                if applied is not None:
                    return applied
                # Nếu chưa có IP hiện tại (rỗng), thử gọi get-new-proxy một lần
                extra = {"id_location": self.id_location} if self.id_location > 0 else {}
                res_first = await loop.run_in_executor(executor, self._tmproxy_api_call_sync, "get-new-proxy", extra)
                if isinstance(res_first, dict) and int(res_first.get("code", -1)) == 0 and isinstance(res_first.get("data"), dict):
                    applied2 = self._apply_api_data(res_first["data"], rotated=True)
                    if applied2 is not None:
                        return applied2

            err_msg = str((res_cur or {}).get("message") or "unknown") if isinstance(res_cur, dict) else "no_response"
            self._last_error = err_msg
            logger.warning("⚠️ [TMProxy] Không lấy được IP proxy (%s) — tạm bắn thẳng mạng nhà", err_msg)
            return self._endpoint if (self._endpoint and self._endpoint.expires_at > time.monotonic()) else None

    async def start_background(self, executor: ThreadPoolExecutor) -> None:
        if not self.enabled:
            return
        self._running = True
        if self.api_key:
            # Lấy IP TMProxy ở nền để không chặn startup của cổng :5000 (tiết kiệm ~1-2s khi bật bot)
            if self._bg_task is None or self._bg_task.done():
                self._bg_task = asyncio.create_task(self._refresh_loop(executor), name="tmproxy-refresh-loop")

    async def stop_background(self) -> None:
        self._running = False
        task = self._bg_task
        self._bg_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

    async def _refresh_loop(self, executor: ThreadPoolExecutor) -> None:
        if self._running and self._endpoint is None:
            try:
                await self.refresh_proxy(executor, force_new=False, reason="startup")
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.warning("⚠️ [TMProxy] Khởi tạo proxy lỗi: %s", exc)
        last_sync_check = time.monotonic()
        while self._running:
            try:
                await asyncio.sleep(20.0)
                if not self._running:
                    break
                now = time.monotonic()
                ep = self._endpoint
                if ep is None:
                    await self.refresh_proxy(executor, force_new=False, reason="missing")
                    last_sync_check = time.monotonic()
                elif (ep.expires_at - now) <= self.refresh_before_expire_seconds:
                    await self.refresh_proxy(executor, force_new=True, reason="expiring")
                    last_sync_check = time.monotonic()
                elif (
                    self.rotate_mode == "interval"
                    and (now - ep.fetched_at) >= self.rotate_interval_seconds
                    and now >= ep.next_rotate_at
                ):
                    await self.refresh_proxy(executor, force_new=True, reason="interval")
                    last_sync_check = time.monotonic()
                elif (now - last_sync_check) >= 55.0:
                    # Đồng bộ nhẹ get-current-proxy mỗi ~60s (không tốn lượt xoay) để phát hiện trước khi IP/port TMProxy đổi gây 407!
                    last_sync_check = now
                    loop = asyncio.get_running_loop()
                    res_cur = await loop.run_in_executor(executor, self._tmproxy_api_call_sync, "get-current-proxy", None)
                    if isinstance(res_cur, dict) and int(res_cur.get("code", -1)) == 0 and isinstance(res_cur.get("data"), dict):
                        cur_hp = str(res_cur["data"].get("https") or "").strip()
                        if cur_hp and (self._endpoint is None or cur_hp != self._endpoint.host_port):
                            self._apply_api_data(res_cur["data"], rotated=False)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("⚠️ [TMProxy] refresh loop lỗi: %s", exc)

    @staticmethod
    def _parse_account_pins(raw: str) -> tuple[set[tuple[str, str]], set[str]]:
        """Parse 'domain:user,other_user' -> (scoped {(domain, user_cf)}, global {user_cf})."""
        scoped: set[tuple[str, str]] = set()
        global_users: set[str] = set()
        for part in str(raw or "").split(","):
            item = part.strip()
            if not item:
                continue
            if ":" in item:
                dom_raw, user_raw = item.split(":", 1)
                dom = canonical_hybrid_domain(dom_raw)
                usr = user_raw.strip().casefold()
                if dom and usr:
                    scoped.add((dom, usr))
            else:
                global_users.add(item.casefold())
        return scoped, global_users

    def _is_direct_account(self, domain: str, user: str) -> bool:
        """Quyết định tài khoản nào bắn Mạng nhà (`True`) hay TMProxy (`False`).

        1. Ưu tiên danh sách gán cứng `HYBRID_DIRECT_ACCOUNTS` / `HYBRID_PROXY_ACCOUNTS`.
        2. Mặc định chia chẵn/lẻ theo thứ tự `priority` trong danh sách tài khoản của site:
           - Priority 1, 3, 5... (index 0, 2, 4...) -> Mạng nhà (`direct`)
           - Priority 2, 4, 6... (index 1, 3, 5...) -> TMProxy (`proxy`)
           Nhờ đó khi nick 1 báo SUCCESS hôm nay và xoay sang nick 3, cặp hoạt động
           (nick 2 + nick 3) vẫn tự động giữ đúng 1 Mạng nhà + 1 TMProxy!
        """
        canon = canonical_hybrid_domain(domain)
        u_cf = str(user or "").strip().casefold()
        if not u_cf:
            return True

        dir_scoped, dir_global = self._explicit_direct
        prx_scoped, prx_global = self._explicit_proxy
        if (canon, u_cf) in dir_scoped:
            return True
        if (canon, u_cf) in prx_scoped:
            return False
        if u_cf in dir_global:
            return True
        if u_cf in prx_global:
            return False

        try:
            accounts = get_effective_domain_accounts(canon)
            for idx, acc in enumerate(accounts):
                name_cf = str(acc.get("username") or "").strip().casefold()
                if name_cf == u_cf:
                    return (idx % 2) == 0
        except Exception:
            pass
        return False

    def select_proxy_for_submit(self, domain: str, user: str) -> tuple[str, str]:
        """Trả về `(route_key, proxy_url)`. `route_key` là `'direct'` hoặc `'proxy'`."""
        if not self.enabled or self.mode == "off":
            return "direct", ""
        canon = canonical_hybrid_domain(domain)
        if self.domains and canon not in self.domains:
            return "direct", ""
        now = time.monotonic()
        bypass_until = float(self._domain_bypass_until.get(canon, 0.0) or 0.0)
        if now < bypass_until:
            return "direct", ""
        ep = self._endpoint
        if ep is None or not ep.proxy_url or ep.expires_at <= now:
            return "direct", ""

        if self.mode == "all":
            return "proxy", ep.proxy_url
        if self.mode == "round_robin":
            idx = self._rr_counter.get(canon, 0)
            self._rr_counter[canon] = idx + 1
            return ("proxy", ep.proxy_url) if (idx % 2 == 1) else ("direct", "")
        # Default: second_account -> Nick lẻ (1, 3...) bắn mạng nhà, Nick chẵn (2, 4...) bắn TMProxy
        if self._is_direct_account(canon, user):
            return "direct", ""
        return "proxy", ep.proxy_url

    def note_proxy_outcome(
        self,
        domain: str,
        *,
        status: ResultStatus | None = None,
        network_error: bool = False,
        executor: ThreadPoolExecutor | None = None,
    ) -> None:
        if not self.enabled:
            return
        canon = canonical_hybrid_domain(domain)
        if network_error:
            self._network_error_streak += 1
            if self._network_error_streak >= 2 and self.api_key and executor is not None:
                self._network_error_streak = 0
                self._schedule_rotate(executor, reason="network_error")
            return

        self._network_error_streak = 0
        if status == ResultStatus.RATE_LIMITED:
            self._rate_limit_streak += 1
            if self._rate_limit_streak >= self.rotate_on_429_streak and self.api_key and executor is not None:
                self._rate_limit_streak = 0
                self._schedule_rotate(executor, reason=f"429:{canon}")
            return

        self._rate_limit_streak = 0
        if status == ResultStatus.CAPTCHA_EXPIRED:
            streak = self._captcha_streak_by_domain.get(canon, 0) + 1
            self._captcha_streak_by_domain[canon] = streak
            if streak >= 2:
                self._captcha_streak_by_domain[canon] = 0
                self._domain_bypass_until[canon] = time.monotonic() + self.captcha_bypass_seconds
                logger.warning(
                    "🛡️ [TMProxy|%s] Dính CAPTCHA_INVALID %d lần liên tiếp qua proxy (site kiểm tra IP Turnstile) "
                    "— tạm chuyển %s về mạng nhà trong %.0fs để không cháy mã",
                    canon,
                    streak,
                    canon,
                    self.captcha_bypass_seconds,
                )
        elif status in (
            ResultStatus.SUCCESS_POINTS,
            ResultStatus.SUCCESS_NO_POINTS,
            ResultStatus.FAILED,
            ResultStatus.ACCOUNT_LIMIT,
        ):
            self._captcha_streak_by_domain[canon] = 0

    def _schedule_rotate(self, executor: ThreadPoolExecutor, *, reason: str) -> None:
        ep = self._endpoint
        now = time.monotonic()
        if ep is not None and now < ep.next_rotate_at:
            logger.debug(
                "⏳ [TMProxy] Chưa tới hạn đổi IP mới (còn %.0fs) sau sự kiện %s",
                ep.next_rotate_at - now,
                reason,
            )
            return
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.refresh_proxy(executor, force_new=True, reason=reason), name="tmproxy-rotate-now")
        except RuntimeError:
            pass

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        ep = self._endpoint
        return {
            "enabled": self.enabled,
            "mode": self.mode,
            "rotate_mode": self.rotate_mode,
            "current_proxy": ep.host_port if ep else "",
            "location": ep.location if ep else "",
            "isp": ep.isp if ep else "",
            "expires_in_s": round(max(0.0, ep.expires_at - now), 1) if ep else 0.0,
            "next_rotate_in_s": round(max(0.0, ep.next_rotate_at - now), 1) if ep else 0.0,
            "rotations": self._rotations,
            "bypassed_domains": sorted(
                dom for dom, until in self._domain_bypass_until.items() if until > now
            ),
            "last_error": self._last_error,
        }


class HybridTokenHarvester:
    """Kho 8 token/site + HTTP server :5000 + bắn gối đầu chống 429 & LIFO token tươi nhất."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 5000,
        target_size: int = 8,
        token_ttl: float = 150.0,
        http_timeout: float = 8.5,
        message_sync_timeout: float = 0.35,
        domain_stagger_seconds: dict[str, float] | None = None,
        account_min_gap_seconds: float = 1.2,
        proxy_manager: _TMProxyManager | None = None,
    ):
        self.host = host or "127.0.0.1"
        self.port = int(port or 5000)
        self.target_size = max(1, min(32, int(target_size or 8)))
        self.token_ttl = max(60.0, min(290.0, float(token_ttl or 150.0)))
        self.http_timeout = max(3.0, float(http_timeout or 8.5))
        self.message_sync_timeout = max(0.05, min(2.0, float(message_sync_timeout or 0.35)))
        self.domain_stagger_seconds: dict[str, float] = dict(domain_stagger_seconds or {})
        self.account_min_gap_seconds = max(0.0, float(account_min_gap_seconds or 0.0))

        self._server: asyncio.AbstractServer | None = None
        self._running = False
        self._active_writers: set[asyncio.StreamWriter] = set()
        self._pools: dict[str, deque[_HarvestedToken]] = {}
        self._consumed: dict[str, set[str]] = {}
        self._sessions: dict[str, _SiteSessionContext] = {}
        self._api_configs: dict[str, dict[str, Any]] = {}
        self._sync_groups: dict[tuple[str, str], _MessageSyncGroup] = {}
        self._proxy_manager: _TMProxyManager = proxy_manager or _TMProxyManager(enabled=False)
        self._fire_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._domain_next_fire_at: dict[tuple[str, str], float] = {}
        self._account_next_fire_at: dict[tuple[str, str], float] = {}
        self._executor = ThreadPoolExecutor(max_workers=16, thread_name_prefix="hybrid-api")
        self._http_pool = _KeepAliveHttpPool(max_per_key=8)
        self._tls_warmer_task: asyncio.Task | None = None
        self._load_api_configs()

    @property
    def is_running(self) -> bool:
        return self._running and self._server is not None

    def _load_api_configs(self) -> None:
        self._api_configs = {dom: dict(cfg) for dom, cfg in _DEFAULT_API_CONFIGS.items()}

        for path in _FALLBACK_SPEC_FILES:
            try:
                if not path.exists():
                    continue
                raw = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict):
                    continue
                for dom_key, item in raw.items():
                    if not isinstance(item, dict):
                        continue
                    canon = canonical_hybrid_domain(dom_key)
                    url = str(item.get("url") or item.get("endpoint") or "").strip()
                    code_field = str(item.get("field_code") or item.get("code_field") or "").strip()
                    if not canon or not url.startswith("http") or not code_field:
                        continue
                    self._api_configs[canon] = {
                        "url": url,
                        "content_type": str(item.get("content_type") or "json").lower(),
                        "field_user": str(item.get("field_user") or item.get("user_field") or "").strip(),
                        "field_code": code_field,
                        "field_token": str(item.get("field_token") or item.get("token_field") or "").strip(),
                        "headers": dict(item.get("headers") or item.get("extra_headers") or {}),
                        "extra_body": dict(item.get("extra_body") or item.get("extra") or item.get("extra_fields") or {}),
                    }
            except Exception as exc:
                logger.debug("⚠️ [HybridV5] Không đọc được fallback spec %s: %s", path, exc)

        try:
            if _CONFIG_FILE.exists():
                saved = json.loads(_CONFIG_FILE.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    for dom_key, item in saved.items():
                        if not isinstance(item, dict):
                            continue
                        canon = canonical_hybrid_domain(dom_key)
                        url = str(item.get("url") or "").strip()
                        if canon and url.startswith("http"):
                            self._api_configs[canon] = dict(item)
        except Exception as exc:
            logger.debug("⚠️ [HybridV5] Không đọc được %s: %s", _CONFIG_FILE, exc)

    def _save_api_configs(self) -> None:
        try:
            _CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = _CONFIG_FILE.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self._api_configs, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, _CONFIG_FILE)
        except Exception as exc:
            logger.debug("⚠️ [HybridV5] Không lưu được %s: %s", _CONFIG_FILE, exc)

    def register_api_config(self, domain: str, config: dict[str, Any]) -> bool:
        canon = canonical_hybrid_domain(domain)
        url = str(config.get("url") or "").strip()
        if not canon or not url.startswith("http"):
            return False
        prev = self._api_configs.get(canon, {})
        if "field_token" in config:
            ft_val = str(config.get("field_token") or "").strip()
        elif "field_token" in prev:
            ft_val = str(prev.get("field_token") or "").strip()
        else:
            ft_val = "" if canon in _TOKENLESS_DIRECT_API_DOMAINS else "captchaToken"
        req_tok = bool(config["requires_token"]) if "requires_token" in config else bool(ft_val)
        merged = {
            "url": url,
            "content_type": str(config.get("content_type") or prev.get("content_type") or "json").lower(),
            "field_user": str(config.get("field_user") or prev.get("field_user") or "username").strip(),
            "field_code": str(config.get("field_code") or prev.get("field_code") or "code").strip(),
            "field_token": ft_val,
            "requires_token": req_tok,
            "headers": dict(config.get("headers") or prev.get("headers") or {}),
            "extra_body": dict(config.get("extra_body") or prev.get("extra_body") or {}),
            "updated_at": int(time.time()),
        }
        changed = (
            prev.get("url") != merged["url"]
            or prev.get("field_user") != merged["field_user"]
            or prev.get("field_code") != merged["field_code"]
            or prev.get("field_token") != merged["field_token"]
        )
        self._api_configs[canon] = merged
        self._save_api_configs()
        if changed:
            logger.info(
                "🧠 [HybridV5|%s] Đã đồng bộ API config: POST %s (user=%s, code=%s, token=%s)",
                canon,
                merged["url"],
                merged["field_user"] or "-",
                merged["field_code"] or "-",
                merged["field_token"] or "-",
            )
        return True

    def _prune_domain_pool(self, domain: str) -> deque[_HarvestedToken]:
        canon = canonical_hybrid_domain(domain)
        pool = self._pools.setdefault(canon, deque())
        now = time.monotonic()
        while pool and (now - pool[0].harvested_at) >= self.token_ttl:
            pool.popleft()
        return pool

    def pool_size(self, domain: str) -> int:
        return len(self._prune_domain_pool(domain))

    @staticmethod
    def _requires_token(canon: str, api_cfg: dict[str, Any] | None) -> bool:
        if not api_cfg:
            return canon not in _TOKENLESS_DIRECT_API_DOMAINS
        if "requires_token" in api_cfg:
            return bool(api_cfg.get("requires_token"))
        if "field_token" in api_cfg:
            return bool(str(api_cfg.get("field_token") or "").strip())
        return canon not in _TOKENLESS_DIRECT_API_DOMAINS

    def has_ready_token(self, domain: str) -> bool:
        canon = canonical_hybrid_domain(domain)
        api_cfg = self._api_configs.get(canon)
        if not api_cfg or not api_cfg.get("url"):
            return False
        if not self._requires_token(canon, api_cfg):
            return True
        return self.pool_size(canon) > 0

    def connected_users(self, domain: str) -> list[str]:
        canon = canonical_hybrid_domain(domain)
        sess = self._sessions.get(canon)
        if not sess:
            return []
        now = time.monotonic()
        return [
            user for user, ts in sorted(sess.users.items(), key=lambda kv: kv[1], reverse=True)
            if (now - ts) < 600.0
        ]

    def _accounts_active_count(self, domain: str) -> int:
        canon = canonical_hybrid_domain(domain)
        users = self.connected_users(canon)
        if users:
            return min(2, len(users))
        try:
            configured = get_effective_domain_accounts(canon)
            return min(2, len(configured))
        except Exception:
            return 0

    def _push_token(
        self,
        domain: str,
        token: str,
        *,
        cookie: str = "",
        ua: str = "",
        origin: str = "",
        referer: str = "",
        user: str = "",
        tab_id: str = "",
    ) -> tuple[bool, int]:
        canon = canonical_hybrid_domain(domain)
        clean_tok = str(token or "").strip()
        if not canon or len(clean_tok) <= 20:
            return False, self.pool_size(canon)

        now = time.monotonic()
        sess = self._sessions.setdefault(canon, _SiteSessionContext())
        if cookie:
            sess.cookie = cookie
        if ua:
            sess.ua = ua
        if origin:
            sess.origin = origin
        if referer:
            sess.referer = referer
        if user:
            sess.users[user] = now
        sess.updated_at = now

        pool = self._prune_domain_pool(canon)
        consumed = self._consumed.setdefault(canon, set())
        if len(consumed) > 512:
            keep = set(list(consumed)[-256:])
            consumed.clear()
            consumed.update(keep)

        prefix = clean_tok[:48]
        if prefix in consumed or any(item.token[:48] == prefix for item in pool):
            return False, len(pool)

        pool.append(
            _HarvestedToken(
                token=clean_tok,
                harvested_at=now,
                cookie=cookie or sess.cookie,
                ua=ua or sess.ua,
                origin=origin or sess.origin,
                referer=referer or sess.referer,
                user=user,
                tab_id=tab_id,
            )
        )
        max_buffer = self.target_size + 2
        while len(pool) > max_buffer:
            pool.popleft()

        if len(pool) >= self.target_size:
            logger.info(
                "🔋 [HybridV5|%s] Kho token ĐẦY [%d/%d] | tab=%s | user=%s",
                canon,
                len(pool),
                self.target_size,
                tab_id or "-",
                user or "-",
            )
        else:
            logger.debug(
                "🔋 [HybridV5|%s] Nhận token tươi [%d/%d] | tab=%s | user=%s",
                canon,
                len(pool),
                self.target_size,
                tab_id or "-",
                user or "-",
            )
        return True, len(pool)

    def _pop_token(self, domain: str) -> _HarvestedToken | None:
        """Lấy token TƯƠI NHẤT trước (LIFO) để tránh lấy trúng token sắp hết hạn gây CAPTCHA_INVALID."""
        canon = canonical_hybrid_domain(domain)
        pool = self._prune_domain_pool(canon)
        consumed = self._consumed.setdefault(canon, set())
        while pool:
            item = pool.pop()
            prefix = item.token[:48]
            if prefix not in consumed:
                consumed.add(prefix)
                return item
        return None

    async def _wait_stagger_slot(self, domain: str, user: str, *, route_key: str = "direct") -> float:
        """Giãn nhịp bắn gối đầu độc lập theo từng đường IP `(domain, route_key)` và từng tài khoản.

        Nhờ tách khóa theo `route_key` ('direct' = mạng nhà, 'proxy' = TMProxy), Acc 1 và Acc 2
        đi trên 2 IP khác nhau có thể bắn song song cùng 0ms mà không chờ nhau, trong khi 2 lệnh
        liên tiếp trên cùng 1 IP hoặc cùng 1 nick vẫn được giãn nhịp chống 429.
        """
        canon = canonical_hybrid_domain(domain)
        dom_gap = float(self.domain_stagger_seconds.get(canon, 0.0) or 0.0)
        acc_gap = float(self.account_min_gap_seconds or 0.0)
        if dom_gap <= 0.0 and acc_gap <= 0.0:
            return 0.0

        rk = str(route_key or "direct")
        dom_route_key = (canon, rk)
        lock = self._fire_locks.setdefault(dom_route_key, asyncio.Lock())
        acc_key = (canon, str(user or "").strip().casefold())
        async with lock:
            now = time.monotonic()
            dom_ready = self._domain_next_fire_at.get(dom_route_key, now)
            acc_ready = self._account_next_fire_at.get(acc_key, now) if acc_gap > 0.0 else now
            scheduled = max(now, dom_ready, acc_ready)
            if dom_gap > 0.0:
                self._domain_next_fire_at[dom_route_key] = scheduled + dom_gap
            if acc_gap > 0.0:
                self._account_next_fire_at[acc_key] = scheduled + acc_gap
            wait_s = max(0.0, scheduled - now)

        if wait_s > 0.0:
            await asyncio.sleep(wait_s)
        return wait_s * 1000.0

    # ── Per-Message Sync Barrier (CHỈ đồng bộ các mã trong CÙNG 1 tin nhắn) ──
    def _prune_stale_sync_groups(self, now: float) -> None:
        stale = [
            key for key, grp in self._sync_groups.items()
            if grp.released or (now - grp.created_at) > 15.0
        ]
        for key in stale:
            self._sync_groups.pop(key, None)

    def notify_batch_participant_left(self, domain: str, batch_id: str) -> None:
        """Gọi khi 1 mã của tin nhắn rời sớm (trùng / hết token / không có nick).

        Giảm số lượng kỳ vọng của ĐÚNG tin nhắn đó để các mã còn lại bắn ngay,
        không phải chờ hết timeout barrier.
        """
        if not batch_id:
            return
        canon = canonical_hybrid_domain(domain)
        key = (canon, str(batch_id))
        group = self._sync_groups.get(key)
        if group is None or group.released:
            return
        group.expected = max(1, group.expected - 1)
        if group.arrived >= group.expected:
            group.released = True
            group.event.set()
            self._sync_groups.pop(key, None)

    async def _wait_message_sync_barrier(
        self, domain: str, batch_id: str, expected: int
    ) -> float:
        """Đồng bộ các mã thuộc CÙNG 1 tin nhắn trên 1 domain trước khi bắn HTTP POST.

        - Tin 1 mã (`expected <= 1`) hoặc không có `batch_id`: không chờ (0ms).
        - Tin có N mã (`expected = N > 1`): gom đủ N mã của tin đó (tối đa
          `message_sync_timeout` giây, mặc định 0.35s) rồi thả đồng loạt cùng 1 lúc.
        - Tin khác / kênh khác có `batch_id` khác -> hoàn toàn độc lập, không chờ nhau.
        """
        exp = max(1, int(expected or 1))
        if exp <= 1 or not batch_id:
            return 0.0

        canon = canonical_hybrid_domain(domain)
        key = (canon, str(batch_id))
        now = time.monotonic()
        self._prune_stale_sync_groups(now)

        group = self._sync_groups.get(key)
        if group is None or group.released:
            group = _MessageSyncGroup(expected=exp, event=asyncio.Event(), created_at=now)
            self._sync_groups[key] = group
        else:
            group.expected = max(group.expected, exp)

        group.arrived += 1
        if group.arrived >= group.expected:
            group.released = True
            group.event.set()
            self._sync_groups.pop(key, None)
            logger.info(
                "⚡ [HybridV5-SYNC|%s] Tin %s: đủ %d/%d mã sẵn sàng → bắn đồng loạt!",
                canon, batch_id, group.arrived, group.expected,
            )
            return 0.0

        started = time.perf_counter()
        try:
            await asyncio.wait_for(group.event.wait(), timeout=self.message_sync_timeout)
        except asyncio.TimeoutError:
            if not group.released:
                group.released = True
                group.event.set()
                if self._sync_groups.get(key) is group:
                    self._sync_groups.pop(key, None)
                logger.debug(
                    "⚡ [HybridV5-SYNC|%s] Tin %s: bắn ngay %d/%d mã sau %.0fms",
                    canon, batch_id, group.arrived, group.expected, self.message_sync_timeout * 1000.0,
                )
        return (time.perf_counter() - started) * 1000.0

    def snapshot(self) -> dict[str, Any]:
        sites = sorted(hybrid_harvester_domains())
        pools = {}
        for dom in sites:
            sz = self.pool_size(dom)
            pools[dom] = {
                "pool_size": sz,
                "target_size": self.target_size,
                "need_more": sz < self.target_size,
                "api_ready": dom in self._api_configs,
                "api_url": (self._api_configs.get(dom) or {}).get("url", ""),
                "accounts_active": self._accounts_active_count(dom),
            }
        return {
            "running": self.is_running,
            "host": self.host,
            "port": self.port,
            "target_size": self.target_size,
            "message_sync_timeout_s": self.message_sync_timeout,
            "proxy": self._proxy_manager.snapshot(),
            "sites": pools,
        }

    async def start(self) -> None:
        if self._server is not None:
            return
        self._server = await asyncio.start_server(
            self._handle_connection, self.host, self.port
        )
        self._running = True
        await self._proxy_manager.start_background(self._executor)
        if self._tls_warmer_task is None or self._tls_warmer_task.done():
            self._tls_warmer_task = asyncio.create_task(
                self._tls_keepalive_loop(), name="hybrid-tls-warmer"
            )
        px_snap = self._proxy_manager.snapshot()
        px_info = (
            f"proxy={px_snap['mode']}:{px_snap['current_proxy'] or 'pending'}({px_snap['rotate_mode']})"
            if px_snap["enabled"]
            else "proxy=off"
        )
        logger.info(
            "⚡ [HybridV5] Đang lắng nghe http://%s:%s | target=%d token/site | %s | sites=%s | patch=ambiguous-direct-2026-12-15",
            self.host,
            self.port,
            self.target_size,
            px_info,
            ",".join(sorted(hybrid_harvester_domains())),
        )

    async def _tls_keepalive_loop(self) -> None:
        """Giữ ấm socket TCP+TLS tới các API Hybrid đang hoạt động mỗi 35s (cắt 150-350ms phát bắn đầu)."""
        interval = max(15.0, float(os.getenv("HYBRID_TLS_WARM_INTERVAL_SECONDS", "35.0") or "35.0"))
        await asyncio.sleep(2.0)
        while self._running:
            try:
                loop = asyncio.get_running_loop()
                urls: list[str] = []
                seen_hosts: set[str] = set()
                for dom in sorted(hybrid_harvester_domains()):
                    cfg = self._api_configs.get(dom)
                    url = str((cfg or {}).get("url") or "").strip()
                    if not url.startswith("http"):
                        continue
                    host = (urlsplit(url).hostname or "").lower()
                    if host and host not in seen_hosts:
                        seen_hosts.add(host)
                        urls.append(url)
                if urls:
                    warm_calls = [
                        loop.run_in_executor(self._executor, self._http_pool.warm_endpoint, u, 4.0, "")
                        for u in urls
                    ]
                    # Giữ ấm luôn đường hầm CONNECT+TLS của TMProxy cho các site bật proxy (cắt 300-600ms nick 2!)
                    px_ep = getattr(self._proxy_manager, "_endpoint", None)
                    px_url = str(getattr(px_ep, "proxy_url", "") or "")
                    if self._proxy_manager.enabled and px_url and getattr(px_ep, "expires_at", 0.0) > time.monotonic():
                        px_hosts: set[str] = set()
                        for dom in sorted(hybrid_harvester_domains()):
                            if self._proxy_manager.domains and dom not in self._proxy_manager.domains:
                                continue
                            cfg = self._api_configs.get(dom)
                            u = str((cfg or {}).get("url") or "").strip()
                            h = (urlsplit(u).hostname or "").lower() if u.startswith("http") else ""
                            if h and h not in px_hosts:
                                px_hosts.add(h)
                                warm_calls.append(
                                    loop.run_in_executor(self._executor, self._http_pool.warm_endpoint, u, 5.0, px_url)
                                )
                    warm_results = await asyncio.gather(*warm_calls, return_exceptions=True)
                    if px_url and any(r == "proxy_407" for r in warm_results):
                        logger.info("🔄 [TMProxy] Warm-check gặp 407 — tự đồng bộ IP/port mới trước khi có mã về")
                        new_ep = await self._proxy_manager.refresh_proxy(
                            self._executor, force_new=False, reason="warm_407", invalid_proxy_url=px_url
                        )
                        if new_ep is not None and new_ep.proxy_url and urls:
                            await loop.run_in_executor(
                                self._executor, self._http_pool.warm_endpoint, urls[0], 5.0, new_ep.proxy_url
                            )
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("⚠️ [HybridV5] TLS warmer lỗi: %s", exc)
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                break

    async def stop(self) -> None:
        self._running = False
        wtask = self._tls_warmer_task
        self._tls_warmer_task = None
        if wtask is not None and not wtask.done():
            wtask.cancel()
            try:
                await asyncio.wait_for(wtask, timeout=1.0)
            except Exception:
                pass
        await self._proxy_manager.stop_background()
        for grp in list(self._sync_groups.values()):
            grp.released = True
            grp.event.set()
        self._sync_groups.clear()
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
        try:
            self._http_pool.close_all()
        except Exception:
            pass
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        logger.info("🛑 [HybridV5] Đã dừng máy chủ thu hoạch token")

    def _sync_http_post(
        self,
        url: str,
        payload: dict[str, Any],
        content_type: str,
        headers: dict[str, str],
        timeout_s: float,
        proxy_url: str = "",
    ) -> dict[str, Any]:
        req_headers = dict(headers)
        if content_type == "form":
            req_headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
            body_bytes = urlencode(
                {k: str(v) for k, v in payload.items() if v is not None}
            ).encode("utf-8")
        else:
            req_headers["Content-Type"] = "application/json"
            body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        return self._http_pool.post(url, body_bytes, req_headers, timeout_s, proxy_url=proxy_url)

    async def submit_code(
        self,
        *,
        user: str,
        code: str,
        target_url: str,
        systems: dict,
        sync_expected: int = 1,
        batch_id: str = "",
    ) -> dict[str, Any] | None:
        """Bắn trực tiếp HTTP POST bằng token từ kho 8 token, đồng bộ riêng theo từng tin nhắn.

        Trả về None nếu chưa có API config hoặc kho token đang rỗng để rơi về Edge CDP.
        """
        canon = canonical_hybrid_domain(target_url)
        if not is_hybrid_harvester_domain(canon):
            return None

        api_cfg = self._api_configs.get(canon)
        if not api_cfg or not api_cfg.get("url"):
            if batch_id and int(sync_expected or 1) > 1:
                self.notify_batch_participant_left(canon, batch_id)
            return None

        start_wall = time.time()
        start_perf = time.perf_counter()
        has_stagger = (
            float(self.domain_stagger_seconds.get(canon, 0.0) or 0.0) > 0.0
            or float(self.account_min_gap_seconds or 0.0) > 0.0
        )

        needs_token = self._requires_token(canon, api_cfg)

        # Nếu site cần Turnstile mà kho đang rỗng ngay từ đầu thì rơi về Edge ngay
        if needs_token and self.pool_size(canon) <= 0:
            if batch_id and int(sync_expected or 1) > 1:
                self.notify_batch_participant_left(canon, batch_id)
            return None

        route_key, proxy_url = self._proxy_manager.select_proxy_for_submit(canon, user)
        stagger_wait_ms = 0.0
        if has_stagger:
            stagger_wait_ms = await self._wait_stagger_slot(canon, user, route_key=route_key)

        token_item: _HarvestedToken | None = None
        if needs_token:
            token_item = self._pop_token(canon)
            if token_item is None:
                if batch_id and int(sync_expected or 1) > 1:
                    self.notify_batch_participant_left(canon, batch_id)
                return None

        sess = self._sessions.get(canon) or _SiteSessionContext()

        endpoint = str(api_cfg["url"])
        content_type = str(api_cfg.get("content_type") or "json").lower()
        payload: dict[str, Any] = dict(api_cfg.get("extra_body") or {})
        field_user = str(api_cfg.get("field_user") or "username").strip()
        field_code = str(api_cfg.get("field_code") or "code").strip()
        field_token = str(api_cfg.get("field_token") or "").strip() if needs_token else ""
        if needs_token and not field_token:
            field_token = "captchaToken"

        if field_user:
            payload[field_user] = str(user).strip()
        if field_code:
            payload[field_code] = str(code).strip()
        if needs_token and field_token and token_item is not None:
            payload[field_token] = token_item.token

        headers: dict[str, str] = {
            "Accept": "application/json, text/plain, */*",
            "User-Agent": (
                (token_item.ua if token_item is not None else "")
                or sess.ua
                or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
            ),
        }
        active_url = _url_fb.resolve_active_url(canon, target_url or f"https://{canon}/nhap-code")
        active_host = _url_fb.host_path(active_url)[0] or canon
        origin = (token_item.origin if token_item is not None else "") or sess.origin or f"https://{active_host}"
        referer = (token_item.referer if token_item is not None else "") or sess.referer or active_url
        if origin:
            headers["Origin"] = origin
        if referer:
            headers["Referer"] = referer
        cookie = (token_item.cookie if token_item is not None else "") or sess.cookie
        if cookie:
            headers["Cookie"] = cookie

        for hk, hv in (api_cfg.get("headers") or {}).items():
            hk_low = str(hk).lower()
            if hk_low in _SKIP_FORWARD_HEADERS or hk_low.startswith("sec-") or hk_low.startswith(":"):
                continue
            if isinstance(hv, str) and hv:
                headers[str(hk)] = hv

        # Chỉ gom bắn đồng loạt ở 0ms khi site KHÔNG bật nhịp giãn chống 429
        if has_stagger:
            sync_wait_ms = stagger_wait_ms
        else:
            sync_wait_ms = await self._wait_message_sync_barrier(
                canon, batch_id, int(sync_expected or 1)
            )

        loop = asyncio.get_running_loop()
        res = await loop.run_in_executor(
            self._executor,
            self._sync_http_post,
            endpoint,
            payload,
            content_type,
            headers,
            self.http_timeout,
            proxy_url,
        )

        if not res.get("ok") and route_key == "proxy":
            err_low = str(res.get("error") or "").lower()
            if "407" in err_low or "proxy authentication" in err_low or "tunnel connection failed" in err_low:
                logger.warning(
                    "🔄 [HybridV5|%s|%s|proxy] Gặp lỗi proxy (%s) cho %s — đồng bộ IP TMProxy và thử lại ngay bằng cùng token tươi",
                    canon, user, res.get("error"), code,
                )
                new_ep = await self._proxy_manager.refresh_proxy(
                    self._executor,
                    force_new=False,
                    reason=f"http_407:{canon}",
                    invalid_proxy_url=proxy_url,
                )
                if new_ep is not None and new_ep.proxy_url and new_ep.proxy_url != proxy_url:
                    proxy_url = new_ep.proxy_url
                    route_key = "proxy"
                else:
                    proxy_url = ""
                    route_key = "direct"
                    # Chống dội 429 khi nhiều luồng proxy cùng rơi về IP mạng nhà!
                    if has_stagger:
                        sync_wait_ms += await self._wait_stagger_slot(canon, user, route_key="direct")
                res = await loop.run_in_executor(
                    self._executor,
                    self._sync_http_post,
                    endpoint,
                    payload,
                    content_type,
                    headers,
                    self.http_timeout,
                    proxy_url,
                )

        if not res.get("ok"):
            if route_key == "proxy":
                self._proxy_manager.note_proxy_outcome(canon, network_error=True, executor=self._executor)
            request_sent = bool(res.get("request_sent"))
            if request_sent:
                mark_ambiguous_direct(canon, user, code)
            logger.warning(
                "⚠️ [HybridV5|%s|%s|%s] HTTP lỗi (%s) cho %s — fallback sang Edge | request_sent=%s",
                canon, user, route_key, res.get("error"), code,
                "có (kết quả lần direct chưa rõ)" if request_sent else "không",
            )
            return None

        status_code = int(res.get("status") or 0)
        raw_text = str(res.get("text") or "")
        api_ms = round(float(res.get("ms") or 0.0), 1)

        low_raw = raw_text[:600].lower()
        if status_code in (404, 405, 502, 503, 520, 521, 522, 524) or (
            status_code == 403 and ("just a moment" in low_raw or "<html" in low_raw or "cloudflare" in low_raw)
        ):
            logger.warning(
                "⚠️ [HybridV5|%s|%s] HTTP %s (WAF/endpoint) cho %s — fallback sang Edge",
                canon, user, status_code, code,
            )
            return None

        result_text = _format_api_response_text(canon, endpoint, status_code, raw_text)
        if not result_text and status_code >= 500:
            return None

        status = classify_result(result_text)
        if route_key == "proxy":
            self._proxy_manager.note_proxy_outcome(canon, status=status, executor=self._executor)
        elapsed = time.time() - start_wall
        rem_pool = self.pool_size(canon)
        route_tag = f"proxy:{self._proxy_manager._strip_creds(proxy_url)}" if route_key == "proxy" else "direct"
        pool_label = f"kho {rem_pool}/{self.target_size}" if needs_token else "no-captcha"
        logger.info(
            "🚀 [HybridV5|%s|%s|%s] %s → HTTP %s (%.0fms | wait=%.0fms | %s) | %s",
            canon, user, route_tag, code, status_code, api_ms, sync_wait_ms, pool_label, result_text[:100],
        )

        timings = {
            "tab_wait_ms": 0.0,
            "cf_wait_ms": 0.0,
            "msg_sync_wait_ms": round(sync_wait_ms, 2),
            "api_ms": api_ms,
            "api_status": status_code,
            "total_submit_ms": round((time.perf_counter() - start_perf) * 1000.0, 2),
        }
        # Dựng kết quả chuẩn hóa tức thì (0.05ms) và đẩy ghi SQLite/CSV/Dashboard chạy nền để nhả worker ngay!
        is_success = status in (ResultStatus.SUCCESS_POINTS, ResultStatus.SUCCESS_NO_POINTS)
        result: dict[str, Any] = {
            "success": is_success,
            "has_points": status == ResultStatus.SUCCESS_POINTS,
            "is_wrong_code": status == ResultStatus.FAILED,
            "rate_limited": status == ResultStatus.RATE_LIMITED,
            "account_limit": status == ResultStatus.ACCOUNT_LIMIT,
            "is_account_blocked": status == ResultStatus.ACCOUNT_LIMIT,
            "message": str(result_text or "")[:300],
            "status": status.value,
            "route": "hybrid_v5_api",
            "latency_ms": timings,
        }
        if status == ResultStatus.CAPTCHA_EXPIRED:
            result["failure_kind"] = "CAPTCHA_EXPIRED"
            result["code"] = "CAPTCHA_EXPIRED"
        elif status == ResultStatus.RATE_LIMITED:
            raw_ra = str(res.get("retry_after") or "").strip()
            try:
                ra_sec = float(raw_ra)
                if 0.2 <= ra_sec <= 60.0:
                    result["retry_after_seconds"] = ra_sec
            except ValueError:
                pass

        async def _bg_record_outcome() -> None:
            try:
                await record_outcome(
                    status=status,
                    page=None,
                    user=user,
                    code=code,
                    target_url=target_url,
                    domain=canon,
                    key=f"{canon}|{user}",
                    elapsed=elapsed,
                    result_text=result_text,
                    systems=systems,
                    callbacks={"append_history": _append_code_history_safe, "clean_page": None},
                    debug_info={
                        "route": "hybrid_v5_api",
                        "endpoint": endpoint,
                        "http_status": status_code,
                        "pool_remaining": rem_pool,
                        "batch_id": batch_id,
                        "sync_expected": int(sync_expected or 1),
                    },
                )
                update_latency(canon, user, code, timings)
            except Exception as exc:
                logger.debug("⚠️ [HybridV5] bg record_outcome lỗi: %s", exc)

        asyncio.create_task(_bg_record_outcome(), name=f"hyb-rec-{canon}-{code}")
        return result

    # ── HTTP/1.1 Server ────────────────────────────────────────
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
            "Access-Control-Allow-Headers: Content-Type, Cache-Control, X-Requested-With",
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
            line_raw = await asyncio.wait_for(reader.readline(), timeout=10.0)
            if not line_raw:
                return
            parts = line_raw.decode("iso-8859-1", errors="replace").strip().split(" ")
            if len(parts) < 2:
                await self._send_json(writer, 400, "Bad Request", {"error": "bad_request"})
                return
            method, target = parts[0].upper(), parts[1]

            headers: dict[str, str] = {}
            while True:
                hline = await asyncio.wait_for(reader.readline(), timeout=10.0)
                if not hline or hline in (b"\r\n", b"\n"):
                    break
                dec = hline.decode("iso-8859-1", errors="replace").strip()
                if ":" in dec:
                    k, v = dec.split(":", 1)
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

            parsed = urlsplit(target)
            path = parsed.path.rstrip("/") or "/"
            query = parse_qs(parsed.query)

            if method == "GET" and path == "/api/pool-status":
                await self._handle_pool_status(writer, query, headers)
            elif method == "POST" and path == "/api/harvest":
                await self._handle_harvest(writer, body_bytes, headers)
            elif method == "POST" and path == "/api/api-config":
                await self._handle_api_config(writer, body_bytes, headers)
            elif method == "GET" and path in ("/api/status", "/status", "/"):
                await self._send_json(writer, 200, "OK", self.snapshot())
            else:
                await self._send_json(writer, 404, "Not Found", {"error": "not_found"})
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError, asyncio.TimeoutError):
            pass
        except Exception as exc:
            logger.debug("⚠️ [HybridV5] HTTP lỗi: %s", exc)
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

    def _resolve_request_domain(
        self,
        explicit: str = "",
        origin: str = "",
        referer: str = "",
        headers: dict[str, str] | None = None,
    ) -> str:
        hdrs = headers or {}
        for cand in (explicit, origin, referer, hdrs.get("origin", ""), hdrs.get("referer", "")):
            canon = canonical_hybrid_domain(cand)
            if canon:
                return canon
        return "livemm88.net"

    def _should_harvest_domain(self, canon: str) -> tuple[bool, str]:
        if not is_hybrid_harvester_domain(canon):
            return False, "disabled"
        api_cfg = self._api_configs.get(canon)
        if api_cfg and not self._requires_token(canon, api_cfg):
            return False, "no_token_needed"
        if not _domain_has_unused_accounts_safe(canon):
            return False, "quota_exhausted"
        return True, "ok"

    async def _handle_pool_status(
        self,
        writer: asyncio.StreamWriter,
        query: dict[str, list[str]],
        headers: dict[str, str],
    ) -> None:
        raw_dom = (query.get("domain") or query.get("site") or [""])[0]
        canon = self._resolve_request_domain(explicit=raw_dom, headers=headers)
        sz = self.pool_size(canon)
        allowed, pause_reason = self._should_harvest_domain(canon)
        await self._send_json(
            writer,
            200,
            "OK",
            {
                "ok": True,
                "domain": canon,
                "pool_size": sz,
                "target_size": self.target_size,
                "need_more": bool(allowed and sz < self.target_size),
                "harvest_enabled": allowed,
                "pause_reason": "" if allowed else pause_reason,
                "accounts_active": self._accounts_active_count(canon),
                "api_ready": canon in self._api_configs,
            },
        )

    async def _handle_harvest(
        self,
        writer: asyncio.StreamWriter,
        body_bytes: bytes,
        headers: dict[str, str],
    ) -> None:
        try:
            data = json.loads(body_bytes.decode("utf-8", errors="replace") or "{}")
            if not isinstance(data, dict):
                data = {}
        except Exception:
            await self._send_json(writer, 400, "Bad Request", {"error": "bad_json"})
            return

        canon = self._resolve_request_domain(
            explicit=str(data.get("domain") or data.get("site") or ""),
            origin=str(data.get("origin") or ""),
            referer=str(data.get("referer") or ""),
            headers=headers,
        )
        allowed, pause_reason = self._should_harvest_domain(canon)
        if not allowed:
            sz = self.pool_size(canon)
            await self._send_json(
                writer,
                200,
                "OK",
                {
                    "ok": True,
                    "domain": canon,
                    "accepted": False,
                    "pool_size": sz,
                    "target_size": self.target_size,
                    "need_more": False,
                    "harvest_enabled": False,
                    "pause_reason": pause_reason,
                    "accounts_active": self._accounts_active_count(canon),
                    "api_ready": canon in self._api_configs,
                },
            )
            return
        accepted, sz = self._push_token(
            canon,
            str(data.get("token") or ""),
            cookie=str(data.get("cookie") or ""),
            ua=str(data.get("ua") or ""),
            origin=str(data.get("origin") or ""),
            referer=str(data.get("referer") or ""),
            user=str(data.get("user") or ""),
            tab_id=str(data.get("tab_id") or ""),
        )
        await self._send_json(
            writer,
            200,
            "OK",
            {
                "ok": True,
                "domain": canon,
                "accepted": accepted,
                "pool_size": sz,
                "target_size": self.target_size,
                "need_more": sz < self.target_size,
                "harvest_enabled": True,
                "pause_reason": "",
                "accounts_active": self._accounts_active_count(canon),
                "api_ready": canon in self._api_configs,
            },
        )

    async def _handle_api_config(
        self,
        writer: asyncio.StreamWriter,
        body_bytes: bytes,
        headers: dict[str, str],
    ) -> None:
        try:
            data = json.loads(body_bytes.decode("utf-8", errors="replace") or "{}")
            if not isinstance(data, dict):
                data = {}
        except Exception:
            await self._send_json(writer, 400, "Bad Request", {"error": "bad_json"})
            return

        canon = self._resolve_request_domain(
            explicit=str(data.get("domain") or data.get("site") or ""),
            origin=str(data.get("origin") or ""),
            referer=str(data.get("referer") or ""),
            headers=headers,
        )
        saved = self.register_api_config(canon, data)
        await self._send_json(
            writer,
            200,
            "OK",
            {
                "ok": saved,
                "domain": canon,
                "api_ready": canon in self._api_configs,
            },
        )


_harvester_instance: HybridTokenHarvester | None = None


def get_hybrid_harvester() -> HybridTokenHarvester | None:
    return _harvester_instance


async def start_hybrid_harvester() -> HybridTokenHarvester | None:
    global _harvester_instance
    if not is_hybrid_harvester_enabled():
        return None
    if _harvester_instance is not None and _harvester_instance.is_running:
        return _harvester_instance
    host = str(getattr(Config, "HYBRID_HARVESTER_HOST", "127.0.0.1") or "127.0.0.1").strip()
    port = int(getattr(Config, "HYBRID_HARVESTER_PORT", 5000) or 5000)
    target = int(getattr(Config, "HYBRID_HARVESTER_TARGET_TOKENS", 8) or 8)
    ttl = float(getattr(Config, "HYBRID_HARVESTER_TOKEN_TTL_SECONDS", 150.0) or 150.0)
    http_timeout = float(getattr(Config, "HYBRID_HARVESTER_HTTP_TIMEOUT_SECONDS", 8.5) or 8.5)
    msg_sync_timeout = float(getattr(Config, "HYBRID_MESSAGE_SYNC_TIMEOUT_SECONDS", 0.35) or 0.35)
    stagger_map = parse_domain_stagger_ms(getattr(Config, "HYBRID_DOMAIN_STAGGER_MS", ""))
    acc_gap_s = max(0.0, float(getattr(Config, "HYBRID_ACCOUNT_MIN_GAP_MS", 1200.0) or 0.0)) / 1000.0
    proxy_mgr = _TMProxyManager(
        enabled=bool(getattr(Config, "HYBRID_PROXY_ENABLED", False)),
        mode=str(getattr(Config, "HYBRID_PROXY_MODE", "second_account") or "second_account"),
        domains=getattr(Config, "HYBRID_PROXY_DOMAINS", ()) or (),
        static_proxy=str(getattr(Config, "HYBRID_STATIC_PROXY", "") or ""),
        api_key=str(getattr(Config, "TMPROXY_API_KEY", "") or ""),
        api_base=str(getattr(Config, "TMPROXY_API_BASE", "https://tmproxy.com/api/proxy") or "https://tmproxy.com/api/proxy"),
        username=str(getattr(Config, "TMPROXY_USERNAME", "") or ""),
        password=str(getattr(Config, "TMPROXY_PASSWORD", "") or ""),
        use_auth=bool(getattr(Config, "TMPROXY_USE_AUTH", True)),
        rotate_mode=str(getattr(Config, "TMPROXY_ROTATE_MODE", "smart") or "smart"),
        min_rotate_seconds=float(getattr(Config, "TMPROXY_MIN_ROTATE_SECONDS", 310.0) or 310.0),
        rotate_interval_seconds=float(getattr(Config, "TMPROXY_ROTATE_INTERVAL_SECONDS", 310.0) or 310.0),
        refresh_before_expire_seconds=float(getattr(Config, "TMPROXY_REFRESH_BEFORE_EXPIRE_SECONDS", 90.0) or 90.0),
        rotate_on_429_streak=int(getattr(Config, "TMPROXY_ROTATE_ON_429_STREAK", 2) or 2),
        captcha_bypass_seconds=float(getattr(Config, "TMPROXY_CAPTCHA_BYPASS_SECONDS", 600.0) or 600.0),
        id_location=int(getattr(Config, "TMPROXY_ID_LOCATION", 0) or 0),
        direct_accounts=str(getattr(Config, "HYBRID_DIRECT_ACCOUNTS", "") or ""),
        proxy_accounts=str(getattr(Config, "HYBRID_PROXY_ACCOUNTS", "") or ""),
    )
    instance = HybridTokenHarvester(
        host=host,
        port=port,
        target_size=target,
        token_ttl=ttl,
        http_timeout=http_timeout,
        message_sync_timeout=msg_sync_timeout,
        domain_stagger_seconds=stagger_map,
        account_min_gap_seconds=acc_gap_s,
        proxy_manager=proxy_mgr,
    )
    await instance.start()
    _harvester_instance = instance
    return instance


async def stop_hybrid_harvester() -> None:
    global _harvester_instance
    instance = _harvester_instance
    _harvester_instance = None
    if instance is not None:
        await instance.stop()


def notify_hybrid_batch_left(domain: str, batch_id: str) -> None:
    inst = _harvester_instance
    if inst is not None and batch_id:
        inst.notify_batch_participant_left(domain, batch_id)


def register_learned_api_config(
    domain: str,
    *,
    url: str,
    field_user: str = "",
    field_code: str = "code",
    field_token: str = "captchaToken",
    content_type: str = "json",
    headers: dict[str, str] | None = None,
    extra_body: dict[str, Any] | None = None,
) -> bool:
    """Cho phép browser_engine / browser_direct_api đồng bộ API vừa học sang HybridV5."""
    inst = _harvester_instance
    if inst is None:
        return False
    return inst.register_api_config(
        domain,
        {
            "url": url,
            "content_type": content_type,
            "field_user": field_user,
            "field_code": field_code,
            "field_token": field_token,
            "headers": dict(headers or {}),
            "extra_body": dict(extra_body or {}),
        },
    )


async def submit_via_hybrid_harvester(
    *,
    user: str,
    code: str,
    target_url: str,
    systems: dict,
    sync_expected: int = 1,
    batch_id: str = "",
) -> dict[str, Any] | None:
    inst = _harvester_instance
    if inst is None or not inst.is_running:
        return None
    return await inst.submit_code(
        user=user,
        code=code,
        target_url=target_url,
        systems=systems,
        sync_expected=sync_expected,
        batch_id=batch_id,
    )


__all__ = [
    "HybridTokenHarvester",
    "canonical_hybrid_domain",
    "get_hybrid_harvester",
    "hybrid_harvester_domains",
    "is_hybrid_harvester_domain",
    "is_hybrid_harvester_enabled",
    "mark_ambiguous_direct",
    "notify_hybrid_batch_left",
    "pop_ambiguous_direct",
    "register_learned_api_config",
    "start_hybrid_harvester",
    "stop_hybrid_harvester",
    "submit_via_hybrid_harvester",
]