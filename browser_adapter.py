"""Browser submission adapter.

This module owns the Playwright implementation boundary and routes eligible
browser tabs through the in-page direct API fast path (using the page's own
Turnstile token) with automatic fallback to standard form submission.
"""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from browser_direct_api import (
    ApiLearningSniffer,
    ensure_turnstile_keepalive_started,
    needs_api_learning,
    try_direct_inpage_api_for_target,
)
from browser_site_profiles import get_site_profile
from config import is_domain_enabled
from logger_setup import logger
from hybrid_token_harvester import (
    canonical_hybrid_domain,
    is_hybrid_harvester_domain,
    pop_ambiguous_direct,
    submit_via_hybrid_harvester,
)
from tampermonkey_bridge import (
    is_tampermonkey_bridge_domain,
    submit_via_tampermonkey_bridge,
)


_RATE_LIMIT_RE = re.compile(
    r"(rate[\s_-]?limit|too\s+many\s+requests|quota\s+exceeded|"
    r"(?<![\d.,])\b429\b(?!\s*(?:ĐIỂM|DIEM|XU|COIN|POINT)))",
    re.IGNORECASE,
)


# PATCH_MARKER_2026-12-15-ambiguous-direct
_ALREADY_USED_RE = re.compile(
    r"(đã được sử dụng|đã sử dụng|da duoc su dung|hết hạn|het han|CODE_NOT_ACTIVE|already\s+used|not\s+active)",
    re.IGNORECASE,
)


class BrowserResultKind(str, Enum):
    SUCCESS = "SUCCESS"                      # Submit thành công.
    BUSINESS_FAILURE = "BUSINESS_FAILURE"    # Site từ chối code; terminal.
    RATE_LIMITED = "RATE_LIMITED"            # Bị giới hạn; terminal/chờ lâu.
    TECHNICAL_FAILURE = "TECHNICAL_FAILURE"  # CDP/timeout; có thể retry.
    UNKNOWN = "UNKNOWN"                      # Không rõ kết quả; retry backoff.


@dataclass(frozen=True)
class BrowserResult:
    kind: BrowserResultKind
    success: bool
    message: str = ""
    elapsed_seconds: float = 0.0
    evidence: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)


class BrowserEngineAdapter:
    """Adapter over the existing Edge/CDP engine."""

    def __init__(self, engine: Any):
        self.engine = engine

    async def submit_for_target(
        self,
        user: str,
        code: str,
        target_url: str,
        systems: dict,
        *,
        sync_expected: int = 1,
        batch_id: str = "",
    ) -> BrowserResult:
        if not is_domain_enabled(target_url):
            return BrowserResult(
                BrowserResultKind.BUSINESS_FAILURE,
                False,
                "Site disabled",
                raw={"success": False, "status": "SITE_DISABLED"},
            )
        started = time.monotonic()
        try:
            if is_tampermonkey_bridge_domain(target_url):
                raw = await submit_via_tampermonkey_bridge(
                    user=user,
                    code=code,
                    target_url=target_url,
                    systems=systems,
                )
            else:
                profile = get_site_profile(target_url)
                if profile is None:
                    return BrowserResult(BrowserResultKind.TECHNICAL_FAILURE, False, "No browser profile")
                raw = None
                if is_hybrid_harvester_domain(profile.domain):
                    raw = await submit_via_hybrid_harvester(
                        user=user,
                        code=code,
                        target_url=target_url,
                        systems=systems,
                        sync_expected=sync_expected,
                        batch_id=batch_id,
                    )
                direct_attempted = False
                if raw is None and profile.domain not in {"llwincode.com", "tangquaqq88.com", "hi88-freecode.pages.dev"}:
                    ensure_turnstile_keepalive_started(self.engine)
                    direct_attempted = True
                    raw = await try_direct_inpage_api_for_target(
                        engine=self.engine,
                        user=user,
                        code=code,
                        target_url=target_url,
                        systems=systems,
                    )
                elif raw is None:
                    direct_attempted = True
                if raw is None:
                    if needs_api_learning(profile.domain):
                        with ApiLearningSniffer(self.engine, profile.domain, user, code):
                            raw = await self.engine.submit_code_browser(
                                user, code, target_url, systems,
                                sync_expected=sync_expected, skip_direct_api=direct_attempted,
                            )
                    else:
                        raw = await self.engine.submit_code_browser(
                            user, code, target_url, systems,
                            sync_expected=sync_expected, skip_direct_api=direct_attempted,
                        )
        except asyncio.TimeoutError as exc:
            elapsed = time.monotonic() - started
            return BrowserResult(
                BrowserResultKind.TECHNICAL_FAILURE,
                False,
                f"timeout: {exc}",
                elapsed,
            )
        except ValueError as exc:
            elapsed = time.monotonic() - started
            return BrowserResult(
                BrowserResultKind.BUSINESS_FAILURE,
                False,
                f"invalid input: {exc}",
                elapsed,
            )
        except (KeyError, AttributeError, TypeError) as exc:
            logger.exception("Browser adapter internal error")
            elapsed = time.monotonic() - started
            return BrowserResult(
                BrowserResultKind.TECHNICAL_FAILURE,
                False,
                f"internal: {exc}",
                elapsed,
            )
        except Exception as exc:
            elapsed = time.monotonic() - started
            return BrowserResult(
                BrowserResultKind.TECHNICAL_FAILURE,
                False,
                str(exc),
                elapsed,
            )

        elapsed = time.monotonic() - started
        raw = dict(raw or {})
        try:
            # Lần direct trước bị timeout SAU khi đã gửi request: nếu Edge báo "đã dùng/hết hạn"
            # thì có thể code đã được nhận ở lần direct. Chỉ gắn cờ + log, không đổi trạng thái.
            if pop_ambiguous_direct(canonical_hybrid_domain(target_url), user, code) and not raw.get("success"):
                probe = f"{raw.get('message', '')} {raw.get('status', '')} {raw.get('code', '')}"
                if _ALREADY_USED_RE.search(probe):
                    raw["ambiguous_after_direct_timeout"] = True
                    logger.warning(
                        "❓ [AmbiguousSubmit|%s|%s] %s báo 'đã dùng/hết hạn' sau khi lần direct bị timeout "
                        "(request đã gửi) — CÓ THỂ ĐÃ NHẬN ở lần direct, kiểm tra tay trên tài khoản",
                        canonical_hybrid_domain(target_url), user, code,
                    )
        except Exception:  # noqa: BLE001 - không được làm hỏng luồng submit
            logger.debug("ambiguous-direct check lỗi", exc_info=True)
        if raw.get("status") == "SITE_DISABLED":
            return BrowserResult(
                BrowserResultKind.BUSINESS_FAILURE,
                False,
                str(raw.get("message", "Site disabled")),
                elapsed,
                raw=raw,
            )
        if raw.get("_infra_failure"):
            return BrowserResult(
                BrowserResultKind.TECHNICAL_FAILURE,
                False,
                str(raw.get("message", "browser transport failure")),
                elapsed,
                raw=raw,
            )
        message = str(raw.get("message", ""))
        if raw.get("rate_limited") or _RATE_LIMIT_RE.search(message):
            return BrowserResult(
                BrowserResultKind.RATE_LIMITED,
                False,
                message or "rate limited",
                elapsed,
                raw=raw,
            )
        if raw.get("success"):
            return BrowserResult(
                BrowserResultKind.SUCCESS,
                True,
                str(raw.get("message", "")),
                elapsed,
                raw=raw,
            )
        if raw.get("is_wrong_code"):
            return BrowserResult(
                BrowserResultKind.BUSINESS_FAILURE,
                False,
                str(raw.get("message", "business failure")),
                elapsed,
                raw=raw,
            )
        return BrowserResult(
            BrowserResultKind.UNKNOWN,
            False,
            str(raw.get("message", "unknown browser result")),
            elapsed,
            raw=raw,
        )


__all__ = ["BrowserEngineAdapter", "BrowserResult", "BrowserResultKind"]