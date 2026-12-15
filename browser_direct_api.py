"""Luồng bắn API trực tiếp ngay trong tab Edge + tự học API + giữ Turnstile tươi.

Hỗ trợ bắn song song nhiều mã cùng lúc cho CÙNG 1 tài khoản trên nhiều tab
(chỉ khóa theo từng tab `tab_lock`, không khóa tuần tự theo `domain|user`).
Tự đọc tên tài khoản đang điền trực tiếp trên ô nhập của trình duyệt trước khi bắn API.
"""
from __future__ import annotations
import url_fallback as _url_fb  # PATCH_MARKER_2026-12-09-mm88-fallback

import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import tab_awake
from browser_site_profiles import get_site_profile
from config import Config
from dashboard import update_latency
from logger_setup import logger
from submission_outcomes import ResultStatus, classify_result, record_outcome


_LEARNED_FILE = Path("data/learned_api_templates.json")
_LEARNED_TEMPLATES: dict[str, dict[str, Any]] = {}
_LEARNED_MTIME: float = -1.0
_INVALIDATED_STATIC: set[str] = set()
_KEEPALIVE_TASK: asyncio.Task | None = None

_SNIFF_SKIP_URL_PARTS = (
    "challenges.cloudflare.com",
    "turnstile",
    "cdn-cgi",
    "google-analytics",
    "googletagmanager",
    "doubleclick",
    "facebook",
    "tiktok",
    "sentry",
    "clarity.ms",
    "cloudflareinsights",
)

_SKIP_HEADER_NAMES = frozenset({
    "accept",
    "accept-encoding",
    "accept-language",
    "cache-control",
    "connection",
    "content-length",
    "content-type",
    "cookie",
    "dnt",
    "host",
    "origin",
    "pragma",
    "priority",
    "referer",
    "user-agent",
})

_SCHEMA_ERROR_RE = re.compile(
    r"(should not be empty|must be a string|is required|missing field|"
    r"cannot post|not found route|validation failed|unexpected field|"
    r"unprocessable entity|method not allowed)",
    re.IGNORECASE,
)

_GIFTCODE_BUSINESS_HINT_RE = re.compile(
    r"(hết hạn|het han|đã sử dụng|da su dung|đã dùng|da dung|"
    r"không tồn tại|khong ton tai|không đúng|khong dung|không hợp lệ|khong hop le|"
    r"giới hạn|gioi han|điều kiện|dieu kien|captcha|turnstile|"
    r"used up|expired|not found|not exist|already used|invalid code)",
    re.IGNORECASE,
)

_READ_TOKEN_STATE_JS = r"""
() => {
    const readFromNodes = () => {
        const nodes = document.querySelectorAll(
            'input[name="cf-turnstile-response"], textarea[name="cf-turnstile-response"], ' +
            'textarea[name="g-recaptcha-response"], [data-cf-turnstile-response]'
        );
        for (const el of nodes) {
            const val = String(
                el.value || el.textContent || el.getAttribute('data-cf-turnstile-response') || ''
            ).trim();
            if (val.length > 20) return val;
        }
        return '';
    };
    let token = readFromNodes();
    if (!token && window.turnstile && typeof window.turnstile.getResponse === 'function') {
        try {
            const r = String(window.turnstile.getResponse() || '').trim();
            if (r.length > 20) token = r;
        } catch (_) {}
    }
    const bodyLow = ((document.body && document.body.innerText) || '').toLowerCase();
    const expired =
        bodyLow.includes('captcha đã hết hạn') ||
        bodyLow.includes('captcha da het han') ||
        bodyLow.includes('token expired') ||
        bodyLow.includes('challenge expired');
    const hasWidget = !!document.querySelector(
        "iframe[src*='turnstile'], iframe[src*='challenges.cloudflare.com'], " +
        ".cf-turnstile, [data-sitekey], input[name='cf-turnstile-response'], " +
        "textarea[name='cf-turnstile-response']"
    );
    return { token, expired, hasWidget };
}
"""

_RESET_TURNSTILE_JS = r"""
() => {
    let acted = false;
    try {
        if (window.turnstile && typeof window.turnstile.reset === 'function') {
            window.turnstile.reset();
            acted = true;
        }
    } catch (_) {}

    try {
        const nodes = [...document.querySelectorAll('button, a, span, div')];
        for (const el of nodes) {
            const txt = (el.innerText || el.textContent || '').trim().toLowerCase();
            if (txt !== 'thử lại' && txt !== 'thu lai' && txt !== 'retry') continue;
            const r = el.getBoundingClientRect();
            if (r.width <= 0 || r.height <= 0) continue;
            const parentTxt = ((el.parentElement && el.parentElement.innerText) || '').toLowerCase();
            if (parentTxt.includes('captcha') || parentTxt.includes('hết hạn') || parentTxt.includes('het han')) {
                el.click();
                acted = true;
                break;
            }
        }
    } catch (_) {}
    return acted;
}
"""

_INPAGE_FETCH_JS = r"""
async ([endpoint, payload, contentType, extraHeaders, timeoutMs, credMode]) => {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), Math.max(1000, timeoutMs || 5000));
    const started = performance.now();
    const headers = Object.assign({ 'Accept': 'application/json' }, extraHeaders || {});
    let body = '';
    if (contentType === 'form') {
        headers['Content-Type'] = 'application/x-www-form-urlencoded; charset=UTF-8';
        const params = new URLSearchParams();
        for (const [k, v] of Object.entries(payload || {})) {
            if (v !== undefined && v !== null) params.append(k, String(v));
        }
        body = params.toString();
    } else {
        headers['Content-Type'] = 'application/json';
        body = JSON.stringify(payload || {});
    }
    const doFetch = async (mode) => {
        const resp = await fetch(endpoint, {
            method: 'POST',
            headers,
            credentials: mode,
            body,
            signal: controller.signal,
        });
        const elapsedMs = performance.now() - started;
        const retryAfter = resp.headers.get('retry-after') || '';
        const rateLimitReset = resp.headers.get('x-ratelimit-reset') || '';
        const rawText = await resp.text();
        let jsonData = null;
        try {
            jsonData = rawText ? JSON.parse(rawText) : null;
        } catch (_) {}
        return {
            ok: resp.ok,
            status: resp.status,
            retryAfter,
            rateLimitReset,
            json: jsonData,
            text: rawText,
            elapsedMs,
            error: '',
        };
    };
    const firstMode = credMode === 'omit' ? 'omit' : 'include';
    try {
        return await doFetch(firstMode);
    } catch (err) {
        const msg = String((err && err.message) || err || 'fetch error');
        if (firstMode === 'include' && !controller.signal.aborted && /failed to fetch|cors|network/i.test(msg)) {
            try {
                return await doFetch('omit');
            } catch (err2) {
                return {
                    ok: false, status: 0, retryAfter: '', rateLimitReset: '',
                    json: null, text: '', elapsedMs: performance.now() - started,
                    error: String((err2 && err2.message) || err2 || msg),
                };
            }
        }
        return {
            ok: false, status: 0, retryAfter: '', rateLimitReset: '',
            json: null, text: '', elapsedMs: performance.now() - started, error: msg,
        };
    } finally {
        clearTimeout(timer);
        try {
            if (window.turnstile && typeof window.turnstile.reset === 'function') {
                window.turnstile.reset();
            }
        } catch (_) {}
    }
}
"""

_READ_USERNAME_JS = r"""
(selectors) => {
    for (const sel of selectors || []) {
        try {
            const el = document.querySelector(sel);
            if (!el) continue;
            const val = String(el.value || '').trim();
            if (val) return val;
        } catch (_) {}
    }
    return '';
}
"""

_RESTORE_USERNAME_JS = r"""
([selectors, username]) => {
    if (!username) return false;
    for (const sel of selectors || []) {
        try {
            const el = document.querySelector(sel);
            if (!el) continue;
            const proto = window.HTMLInputElement.prototype;
            const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
            el.focus();
            setter.call(el, username);
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
            return true;
        } catch (_) {}
    }
    return false;
}
"""




def direct_api_globally_enabled() -> bool:
    return str(os.getenv("DIRECT_INPAGE_API_ENABLED", "true")).strip().lower() not in {
        "0", "false", "no", "off",
    }


def _disabled_direct_domains() -> set[str]:
    raw = str(os.getenv("DIRECT_INPAGE_API_DISABLED_DOMAINS", "") or "")
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def is_direct_api_enabled_for_domain(domain: str) -> bool:
    if not direct_api_globally_enabled():
        return False
    norm = str(domain or "").strip().lower()
    if not norm or norm in _disabled_direct_domains():
        return False
    if norm == "getcodexx8bonus.pages.dev":
        return True
    profile = get_site_profile(norm)
    return bool(profile and getattr(profile, "direct_api_enabled", False))


def _load_learned_templates() -> dict[str, dict[str, Any]]:
    global _LEARNED_MTIME
    try:
        if not _LEARNED_FILE.exists():
            return _LEARNED_TEMPLATES
        mtime = _LEARNED_FILE.stat().st_mtime
        if mtime != _LEARNED_MTIME:
            data = json.loads(_LEARNED_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _LEARNED_TEMPLATES.clear()
                for dom, tpl in data.items():
                    if isinstance(tpl, dict) and tpl.get("endpoint") and tpl.get("code_field"):
                        _LEARNED_TEMPLATES[str(dom).lower()] = tpl
            _LEARNED_MTIME = mtime
    except Exception as exc:
        logger.debug("⚠️ [DirectAPI] Không đọc được %s: %s", _LEARNED_FILE, exc)
    return _LEARNED_TEMPLATES


def _save_learned_templates() -> None:
    global _LEARNED_MTIME
    try:
        _LEARNED_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _LEARNED_FILE.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(_LEARNED_TEMPLATES, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, _LEARNED_FILE)
        _LEARNED_MTIME = _LEARNED_FILE.stat().st_mtime
    except Exception as exc:
        logger.debug("⚠️ [DirectAPI] Không lưu được %s: %s", _LEARNED_FILE, exc)


def _get_api_template(domain: str) -> tuple[dict[str, Any] | None, str]:
    """Trả về (template, source='learned'|'static'|'none')."""
    norm = str(domain or "").strip().lower()
    learned = _load_learned_templates().get(norm)
    if learned:
        return learned, "learned"

    if norm in _INVALIDATED_STATIC:
        return None, "none"

    if norm == "getcodexx8bonus.pages.dev":
        return {
            "endpoint": "https://api.xx8web.vip/Promotion/GetCODEXX8Bonus",
            "content_type": "json",
            "user_field": "Account",
            "code_field": "Code",
            "token_field": "",
            "extra_fields": {},
            "extra_headers": {"Accept": "application/json, text/javascript, */*; q=0.01"},
            "requires_token": False,
            "credentials": "omit",
        }, "static"

    profile = get_site_profile(norm)
    if profile is None or not getattr(profile, "direct_api_enabled", False):
        return None, "none"

    style = str(getattr(profile, "direct_api_payload_style", "") or "").strip().lower()
    endpoint = getattr(profile, "public_api_endpoint", None)
    if style == "xx88_public" and endpoint:
        return {
            "endpoint": endpoint,
            "content_type": "json",
            "user_field": "username",
            "code_field": "code",
            "token_field": "captchaToken",
            "extra_fields": {},
            "extra_headers": {},
            "requires_token": True,
        }, "static"

    return None, "none"


def needs_api_learning(domain: str) -> bool:
    if not is_direct_api_enabled_for_domain(domain):
        return False
    tpl, _ = _get_api_template(domain)
    return tpl is None


def _invalidate_template(domain: str, source: str, reason: str) -> None:
    norm = str(domain or "").strip().lower()
    if source == "learned":
        if norm in _LEARNED_TEMPLATES:
            _LEARNED_TEMPLATES.pop(norm, None)
            _save_learned_templates()
    elif source == "static":
        _INVALIDATED_STATIC.add(norm)
    logger.warning(
        "🔄 [DirectAPI|%s] Vô hiệu mẫu %s (%s) — sẽ tự học lại qua form ở lượt kế",
        norm, source, reason,
    )


def _extract_template_from_request(
    domain: str, request, user: str, code: str
) -> dict[str, Any] | None:
    try:
        if str(request.method or "").upper() != "POST":
            return None
        url = str(request.url or "")
        low_url = url.lower()
        if not low_url.startswith("http"):
            return None
        if any(part in low_url for part in _SNIFF_SKIP_URL_PARTS):
            return None
        raw_body = request.post_data
        if not raw_body:
            return None

        headers = dict(request.headers or {})
        ct_header = str(headers.get("content-type") or "").lower()
        content_type = "json"
        body_dict: dict[str, Any] | None = None

        try:
            parsed = json.loads(raw_body)
            if isinstance(parsed, dict):
                body_dict = parsed
                content_type = "json"
        except Exception:
            if "x-www-form-urlencoded" in ct_header or ("=" in raw_body and "&" in raw_body):
                pairs = parse_qsl(raw_body, keep_blank_values=True)
                if pairs:
                    body_dict = {k: v for k, v in pairs}
                    content_type = "form"

        if not body_dict:
            return None

        user_norm = str(user or "").strip().lower()
        code_norm = str(code or "").strip().upper()
        user_field = ""
        code_field = ""
        token_field = ""
        extra_fields: dict[str, Any] = {}

        for k, v in body_dict.items():
            key_str = str(k)
            key_low = key_str.lower()
            val_str = str(v).strip() if isinstance(v, (str, int, float)) else ""
            if not code_field and val_str and val_str.upper() == code_norm:
                code_field = key_str
                continue
            if not user_field and user_norm and val_str and val_str.lower() == user_norm:
                user_field = key_str
                continue
            if (
                not token_field
                and isinstance(v, str)
                and len(val_str) > 35
                and any(
                    hint in key_low
                    for hint in ("captcha", "turnstile", "cf", "token", "recaptcha")
                )
            ):
                token_field = key_str
                continue
            if isinstance(v, (str, int, float, bool)) or v is None:
                extra_fields[key_str] = v

        if not code_field:
            return None

        extra_headers: dict[str, str] = {}
        for hk, hv in headers.items():
            hk_low = str(hk).lower()
            if hk_low.startswith("sec-") or hk_low.startswith(":") or hk_low in _SKIP_HEADER_NAMES:
                continue
            if isinstance(hv, str) and hv:
                extra_headers[str(hk)] = hv

        return {
            "endpoint": url.partition("?")[0],
            "content_type": content_type,
            "user_field": user_field,
            "code_field": code_field,
            "token_field": token_field,
            "extra_fields": extra_fields,
            "extra_headers": extra_headers,
            "requires_token": bool(token_field),
            "learned_at": int(time.time()),
        }
    except Exception:
        return None


class ApiLearningSniffer:
    """Gắn tạm vào các tab của domain trong 1 lượt điền form để tự học API."""

    def __init__(self, engine: Any, domain: str, user: str, code: str):
        self.engine = engine
        self.domain = str(domain or "").strip().lower()
        self.user = user
        self.code = code
        self.learned: dict[str, Any] | None = None
        self._attached: list[tuple[Any, Any]] = []

    def _on_request(self, request) -> None:
        if self.learned is not None:
            return
        tpl = _extract_template_from_request(self.domain, request, self.user, self.code)
        if tpl is not None:
            self.learned = tpl
            _LEARNED_TEMPLATES[self.domain] = tpl
            _INVALIDATED_STATIC.discard(self.domain)
            _save_learned_templates()
            logger.info(
                "🧠 [DirectAPI|%s] Đã tự học API thành công: POST %s "
                "(user=%s, code=%s, token=%s) — từ lượt sau bắn thẳng API!",
                self.domain,
                tpl["endpoint"],
                tpl.get("user_field") or "-",
                tpl.get("code_field") or "-",
                tpl.get("token_field") or "none",
            )

    def __enter__(self) -> "ApiLearningSniffer":
        pages: list[Any] = []
        try:
            pool = getattr(self.engine, "_tab_pool", None)
            if pool is not None:
                for entry in list(pool._domains.get(self.domain, [])):
                    pg = entry.get("page")
                    if pg is not None and not pg.is_closed():
                        pages.append(pg)
            ctx = getattr(self.engine, "_shared_context", None)
            if ctx is not None:
                for pg in list(ctx.pages):
                    if pg not in pages and not pg.is_closed():
                        try:
                            if self.engine._normalize_domain(pg.url or "") == self.domain:
                                pages.append(pg)
                        except Exception:
                            pass
        except Exception:
            pass

        for pg in pages:
            try:
                pg.on("request", self._on_request)
                self._attached.append((pg, self._on_request))
            except Exception:
                pass
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        for pg, fn in self._attached:
            try:
                pg.remove_listener("request", fn)
            except Exception:
                pass
        self._attached.clear()


def _build_payload_from_template(
    tpl: dict[str, Any], user: str, code: str, token: str
) -> dict[str, Any]:
    payload: dict[str, Any] = dict(tpl.get("extra_fields") or {})
    user_field = str(tpl.get("user_field") or "").strip()
    code_field = str(tpl.get("code_field") or "").strip()
    token_field = str(tpl.get("token_field") or "").strip()
    if user_field:
        payload[user_field] = str(user).strip()
    if code_field:
        payload[code_field] = str(code).strip()
    if token_field and token:
        payload[token_field] = str(token).strip()
    return payload


def _parse_api_response_text(endpoint: str, status: int, payload: Any, raw_text: str) -> str:
    is_public_code_api = endpoint.partition("?")[0].endswith("/codes/use-code-public")
    if status == 429:
        return "HTTP 429"
    if not isinstance(payload, dict):
        return str(raw_text or "").strip()[:4000]

    data_obj = payload.get("data") if is_public_code_api else None
    points_val = data_obj.get("pointsAdded") if isinstance(data_obj, dict) else None

    preferred_keys = (
        "message", "msg", "error", "detail", "result", "status", "content", "description",
    )
    parts: list[str] = []

    def collect(value: Any, depth: int = 0) -> None:
        if value is None or depth > 3:
            return
        if isinstance(value, dict):
            for k in preferred_keys:
                if k in value:
                    collect(value[k], depth + 1)
            for k, item in value.items():
                if value is data_obj and k == "pointsAdded":
                    continue
                if k not in preferred_keys:
                    collect(item, depth + 1)
        elif isinstance(value, (list, tuple)):
            for item in value[:20]:
                collect(item, depth + 1)
        elif isinstance(value, (str, int, float, bool)):
            txt = str(value).strip()
            if txt and txt not in parts:
                parts.append(txt)

    collect(payload)
    text = " ".join(parts)[:4000]
    if is_public_code_api and classify_result(text) in (
        ResultStatus.SUCCESS_POINTS, ResultStatus.SUCCESS_NO_POINTS
    ):
        if not (200 <= status < 300):
            return ""
        if type(points_val) is int and points_val >= 0:
            if points_val > 0:
                return f"Sử dụng code thành công! Đã cộng {points_val} điểm"
            return "Sử dụng code thành công!"
    return text


def _looks_like_schema_mismatch(status_code: int, raw_text: str, result_text: str) -> bool:
    if status_code in (0, 404, 405, 502, 503):
        return True
    if status_code in (400, 422):
        combined = f"{raw_text} {result_text}"
        if _GIFTCODE_BUSINESS_HINT_RE.search(combined):
            return False
        if not result_text or _SCHEMA_ERROR_RE.search(combined):
            return True
    return False


async def _read_live_username(page, profile: Any) -> str:
    if page is None or page.is_closed() or not profile or not getattr(profile, "username_selectors", None):
        return ""
    try:
        val = await asyncio.wait_for(
            page.evaluate(_READ_USERNAME_JS, list(profile.username_selectors)),
            timeout=0.5,
        )
        return str(val or "").strip()
    except Exception:
        return ""


async def _read_token_state(page) -> dict[str, Any]:
    try:
        state = await asyncio.wait_for(page.evaluate(_READ_TOKEN_STATE_JS), timeout=1.0)
        if isinstance(state, dict):
            return state
    except Exception:
        pass
    return {"token": "", "expired": False, "hasWidget": True}


async def _wait_for_fresh_token(
    page, tab_entry: dict, domain: str, timeout_s: float, *, requires_token: bool
) -> tuple[str, bool]:
    """Trả về (token, ok). Nếu site không có widget và không bắt buộc token -> ('', True)."""
    last_consumed = str(tab_entry.get("last_consumed_token") or "")
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    reset_triggered = False

    while True:
        state = await _read_token_state(page)
        token = str(state.get("token") or "")
        expired = bool(state.get("expired"))
        has_widget = bool(state.get("hasWidget"))

        if not has_widget and not requires_token:
            return "", True

        if token and len(token) > 20 and not expired and token != last_consumed:
            if token != tab_entry.get("token_value"):
                tab_entry["token_value"] = token
                tab_entry["token_seen_at"] = time.monotonic()
            return token, True

        if not reset_triggered and (expired or (token and token == last_consumed)):
            reset_triggered = True
            try:
                await page.evaluate(_RESET_TURNSTILE_JS)
            except Exception:
                pass

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "", False

        if tab_awake.hop_enabled():
            async def _fresh_ready() -> bool:
                st = await _read_token_state(page)
                if not st.get("hasWidget") and not requires_token:
                    return True
                tk = str(st.get("token") or "")
                return bool(tk and len(tk) > 20 and not st.get("expired") and tk != last_consumed)

            ok = await tab_awake.hop_until(
                page, domain, _fresh_ready, budget_s=remaining, tag="direct-api",
            )
            if ok:
                continue
            return "", False

        await asyncio.sleep(max(0.05, float(getattr(Config, "CF_POLL_INTERVAL", 0.08))))


async def _post_submit_refresh_token(
    page,
    tab_entry: dict,
    domain: str,
    target_url: str,
    consumed_token: str,
    *,
    force_reload: bool = False,
) -> None:
    """Nạp lại Turnstile ở nền sau khi bắn API xong; chỉ reload trang nếu reset mềm không ra token."""
    if page is None or page.is_closed():
        return
    try:
        if not force_reload and consumed_token:
            deadline = time.monotonic() + 2.8
            while time.monotonic() < deadline:
                if page.is_closed():
                    return
                st = await _read_token_state(page)
                tk = str(st.get("token") or "")
                if tk and len(tk) > 20 and not st.get("expired") and tk != consumed_token:
                    tab_entry["token_value"] = tk
                    tab_entry["token_seen_at"] = time.monotonic()
                    return
                await asyncio.sleep(0.20)

        if not force_reload and not consumed_token:
            return

        profile = get_site_profile(domain)
        live_user = await _read_live_username(page, profile)
        prefilled = live_user or str(tab_entry.get("prefilled") or "").strip()
        if prefilled:
            tab_entry["prefilled"] = prefilled
        nav_ms = int(float(getattr(profile, "navigation_timeout_seconds", 12.0)) * 1000) if profile else 12000
        # PATCH_MARKER_2026-12-15-url-auto-learn: reload cũng đi qua candidate
        # order + fingerprint, không kẹt ở active URL đã chết.
        await _url_fb.goto_candidate_urls(
            page,
            domain,
            target_url or (profile.origin if profile else ""),
            timeout_ms=nav_ms,
            log=logger,
        )
        if prefilled and profile and profile.username_selectors:
            try:
                await page.evaluate(
                    _RESTORE_USERNAME_JS,
                    [list(profile.username_selectors), prefilled],
                )
            except Exception:
                pass
        tab_entry["token_value"] = ""
        tab_entry["token_seen_at"] = 0.0
        logger.debug("♻️ [DirectAPI|%s] Fallback reload xong sau khi reset Turnstile", domain)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug("⚠️ [DirectAPI|%s] post-submit refresh lỗi: %s", domain, exc)


async def keepalive_refresh_turnstile(page, tab_entry: dict, domain: str, target_url: str = "") -> bool:
    """Giữ tab rảnh của các site Direct API luôn có tick xanh tươi."""
    if not is_direct_api_enabled_for_domain(domain):
        return False
    profile = get_site_profile(domain)
    if profile is None or page is None or page.is_closed():
        return False

    max_age_s = max(60.0, float(os.getenv("TURNSTILE_PROACTIVE_REFRESH_SECONDS", "210")))
    now = time.monotonic()
    state = await _read_token_state(page)
    if not state.get("hasWidget"):
        return False

    token = str(state.get("token") or "")
    expired = bool(state.get("expired"))
    last_consumed = str(tab_entry.get("last_consumed_token") or "")

    if token and len(token) > 20 and not expired and token != last_consumed:
        if token != tab_entry.get("token_value"):
            tab_entry["token_value"] = token
            tab_entry["token_seen_at"] = now
            tab_entry["reset_attempts"] = 0
            return False
        token_age = now - float(tab_entry.get("token_seen_at") or now)
        if token_age < max_age_s:
            return False
        reason = f"sắp hết hạn ({token_age:.0f}s)"
    else:
        reason = "đã hết hạn" if expired else ("token cũ chưa đổi" if token else "chưa có token")

    if now - float(tab_entry.get("last_turnstile_reset_at") or 0.0) < 12.0:
        return False
    tab_entry["last_turnstile_reset_at"] = now
    attempts = int(tab_entry.get("reset_attempts") or 0) + 1
    tab_entry["reset_attempts"] = attempts

    if attempts <= 2:
        acted = False
        try:
            acted = bool(await page.evaluate(_RESET_TURNSTILE_JS))
        except Exception:
            acted = False
        logger.info("🔄 [Turnstile-Fresh|%s] Reset mềm (%s, acted=%s)", domain, reason, acted)
        return True

    base_url = target_url or profile.origin
    tab_entry["reset_attempts"] = 0
    live_user = await _read_live_username(page, profile)
    prefilled = live_user or str(tab_entry.get("prefilled") or "").strip()
    if prefilled:
        tab_entry["prefilled"] = prefilled
    try:
        await _url_fb.goto_candidate_urls(
            page,
            domain,
            base_url,
            timeout_ms=12000,
            log=logger,
        )
        if prefilled and profile.username_selectors:
            await page.evaluate(_RESTORE_USERNAME_JS, [list(profile.username_selectors), prefilled])
        tab_entry["token_value"] = ""
        tab_entry["token_seen_at"] = 0.0
        logger.info("♻️ [Turnstile-Fresh|%s] Đã reload tab rảnh để lấy lại tick xanh (%s)", domain, reason)
        return True
    except Exception as exc:
        logger.debug("⚠️ [Turnstile-Fresh|%s] Reload lỗi: %s", domain, exc)
        return False


async def _turnstile_keepalive_worker(engine: Any) -> None:
    interval = max(5.0, float(getattr(Config, "TAB_KEEPALIVE_INTERVAL_SECONDS", 15.0)))
    logger.info("☀️ [DirectAPI-Keepalive] Bật giữ tick xanh tự động mỗi %.0fs", interval)
    while getattr(getattr(engine, "bot_state", None), "is_running", True):
        try:
            await asyncio.sleep(interval)
            if not direct_api_globally_enabled():
                continue
            pool = getattr(engine, "_tab_pool", None)
            if pool is None:
                continue
            for domain, entries in list(pool._domains.items()):
                if not is_direct_api_enabled_for_domain(domain):
                    continue
                for entry in list(entries):
                    if not pool._entry_idle(entry):
                        continue
                    entry["reserved"] = True
                    try:
                        await keepalive_refresh_turnstile(entry["page"], entry, domain)
                    except Exception as exc:
                        logger.debug("⚠️ [DirectAPI-Keepalive|%s] %s", domain, exc)
                    finally:
                        entry["reserved"] = False
                        pool._notify_available(domain)
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.debug("⚠️ [DirectAPI-Keepalive] lỗi vòng lặp: %s", exc)


def ensure_turnstile_keepalive_started(engine: Any) -> None:
    global _KEEPALIVE_TASK
    if not direct_api_globally_enabled() or tab_awake.keepalive_enabled():
        return
    if _KEEPALIVE_TASK is not None and not _KEEPALIVE_TASK.done():
        return
    try:
        loop = asyncio.get_running_loop()
        _KEEPALIVE_TASK = loop.create_task(
            _turnstile_keepalive_worker(engine),
            name="direct-api-turnstile-keepalive",
        )
    except RuntimeError:
        pass


async def stop_turnstile_keepalive() -> None:
    global _KEEPALIVE_TASK
    task = _KEEPALIVE_TASK
    _KEEPALIVE_TASK = None
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def try_direct_inpage_api_for_target(
    *,
    engine: Any,
    user: str,
    code: str,
    target_url: str,
    systems: dict,
) -> dict | None:
    """Thử bắn API trực tiếp ngay trong một tab rảnh của domain.

    Ưu tiên đọc tên tài khoản đang điền trực tiếp trên ô nhập của trình duyệt Edge
    (nếu có) để người dùng có thể tự đổi account bất kỳ lúc nào mà không cần restart bot.
    """
    domain = engine._normalize_domain(target_url)
    if not is_direct_api_enabled_for_domain(domain):
        return None

    tpl, tpl_source = _get_api_template(domain)
    if tpl is None:
        return None

    pool = getattr(engine, "_tab_pool", None)
    if pool is None:
        return None

    start_time = time.time()
    submit_perf_start = time.perf_counter()
    timings: dict[str, float] = {}

    t_acq = time.perf_counter()
    try:
        tab_entry, page, tab_lock = await pool.acquire(domain=domain, account=user)
    except Exception:
        return None
    timings["tab_wait_ms"] = round((time.perf_counter() - t_acq) * 1000.0, 2)

    try:
        async with tab_lock:
            tab_entry["reserved"] = False
            pending_clean = tab_entry.pop("clean_task", None)
            if pending_clean is not None and not pending_clean.done():
                clean_wait = max(0.2, float(getattr(Config, "DEFERRED_CLEAN_WAIT_SECONDS", 1.5)))
                try:
                    await asyncio.wait_for(asyncio.shield(pending_clean), timeout=clean_wait)
                except asyncio.TimeoutError:
                    pending_clean.cancel()
                    await asyncio.gather(pending_clean, return_exceptions=True)
                except Exception:
                    pass

            if page is None or page.is_closed():
                return None

            try:
                page_url = page.url or ""
            except Exception:
                page_url = ""
            if not engine._page_matches_target(page_url, target_url, domain):
                return None

            profile = get_site_profile(domain)
            live_user = await _read_live_username(page, profile)
            effective_user = live_user or user
            if live_user:
                tab_entry["prefilled"] = live_user
            key = f"{domain}|{effective_user}"
            engine.bot_state.account_pages[key] = page

            requires_token = bool(tpl.get("requires_token", True))
            wait_s = float(getattr(Config, "XX88_TURNSTILE_READY_TIMEOUT_SECONDS", 4.0))
            t_cf = time.perf_counter()
            token, token_ok = await _wait_for_fresh_token(
                page, tab_entry, domain, wait_s, requires_token=requires_token
            )
            timings["cf_wait_ms"] = round((time.perf_counter() - t_cf) * 1000.0, 2)

            if not token_ok:
                # PATCH 2026-12-06: ghi trạng thái widget để biết token thiếu vì lý do gì
                # (không có widget / token rỗng / đã hết hạn / trùng token vừa dùng).
                try:
                    _st = await _read_token_state(page)
                    _tk = str(_st.get("token") or "")
                    _diag = (
                        f"widget={bool(_st.get('hasWidget'))} token_len={len(_tk)} "
                        f"expired={bool(_st.get('expired'))} "
                        f"trùng_token_vừa_dùng={bool(_tk) and _tk == str(tab_entry.get('last_consumed_token') or '')} "
                        f"cf_wait_ms={timings.get('cf_wait_ms')}"
                    )
                except Exception as _exc:
                    _diag = f"không đọc được trạng thái: {type(_exc).__name__}"
                logger.warning(
                    "⏸️ [DirectAPI|%s|%s] Chưa có token Turnstile tươi sau %.1fs — defer %s | %s",
                    domain, effective_user, wait_s, code, _diag,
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

            payload = _build_payload_from_template(tpl, effective_user, code, token)
            endpoint = str(tpl["endpoint"])
            content_type = str(tpl.get("content_type") or "json")
            extra_headers = dict(tpl.get("extra_headers") or {})

            if token:
                tab_entry["last_consumed_token"] = token
                tab_entry["token_consumed_at"] = time.monotonic()
                tab_entry["token_value"] = ""
                tab_entry["token_seen_at"] = 0.0

            api_timeout_ms = int(getattr(profile, "api_response_timeout_ms", 5000) or 5000)
            t_fetch = time.perf_counter()
            cred_mode = str(tpl.get("credentials") or ("omit" if domain == "getcodexx8bonus.pages.dev" else "include"))
            try:
                res = await asyncio.wait_for(
                    page.evaluate(
                        _INPAGE_FETCH_JS,
                        [endpoint, payload, content_type, extra_headers, api_timeout_ms, cred_mode],
                    ),
                    timeout=(api_timeout_ms / 1000.0) + 2.0,
                )
            except Exception as exc:
                logger.warning(
                    "⚠️ [DirectAPI|%s|%s] evaluate fetch lỗi (%s) — rơi về luồng form",
                    domain, effective_user, exc,
                )
                return None

            if not isinstance(res, dict) or res.get("error"):
                err = (res or {}).get("error", "invalid response")
                logger.warning(
                    "⚠️ [DirectAPI|%s|%s] fetch lỗi (%s) — rơi về luồng form",
                    domain, effective_user, err,
                )
                if tpl_source == "static":
                    _invalidate_template(domain, tpl_source, str(err))
                return None

            status_code = int(res.get("status") or 0)
            raw_text = str(res.get("text") or "")
            api_ms = float(res.get("elapsedMs") or ((time.perf_counter() - t_fetch) * 1000.0))
            timings["api_ms"] = round(api_ms, 1)
            timings["api_status"] = status_code

            result_text = _parse_api_response_text(
                endpoint, status_code, res.get("json"), raw_text
            )
            if _looks_like_schema_mismatch(status_code, raw_text, result_text):
                _invalidate_template(domain, tpl_source, f"HTTP {status_code}: {raw_text[:80]}")
                return None

            status = classify_result(result_text)
            elapsed = time.time() - start_time
            logger.info(
                "⚡ [DirectAPI|%s|%s] %s → HTTP %s (%.0fms) | %s",
                domain, effective_user, code, status_code, api_ms, result_text[:80],
            )

            callbacks = {
                "take_screenshot": engine.take_result_screenshot,
                "append_history": engine._append_code_history_safe,
            }
            outcome = await record_outcome(
                status=status,
                page=page,
                user=effective_user,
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

            if status == ResultStatus.RATE_LIMITED:
                raw_reset = str(res.get("retryAfter") or res.get("rateLimitReset") or "").strip()
                try:
                    reset_sec = float(raw_reset)
                    if 0.2 <= reset_sec <= 60.0:
                        result["retry_after_seconds"] = reset_sec
                except ValueError:
                    pass

            force_reload = status == ResultStatus.CAPTCHA_EXPIRED
            tab_entry["clean_task"] = asyncio.ensure_future(
                _post_submit_refresh_token(
                    page, tab_entry, domain, target_url, token, force_reload=force_reload
                )
            )

            timings["total_submit_ms"] = round((time.perf_counter() - submit_perf_start) * 1000.0, 2)
            result["latency_ms"] = dict(timings)
            result["route"] = "direct_inpage_api"
            update_latency(domain, effective_user, code, timings)
            return result
    finally:
        try:
            tab_entry["reserved"] = False
            pool._notify_available(domain)
        except Exception:
            pass


__all__ = [
    "ApiLearningSniffer",
    "direct_api_globally_enabled",
    "ensure_turnstile_keepalive_started",
    "is_direct_api_enabled_for_domain",
    "keepalive_refresh_turnstile",
    "needs_api_learning",
    "try_direct_inpage_api_for_target",
]