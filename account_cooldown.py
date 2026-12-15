"""Khoảng nghỉ tối thiểu giữa hai lượt gửi của CÙNG một tài khoản trên cùng một domain.

PATCH_MARKER_2026-12-15-xx8-account-cooldown

Lý do: server getcodexx8bonus.pages.dev chặn theo từng tài khoản. Trong log 13-15/12/2026,
67/67 lần bị chặn ("Vui lòng không thao tác liên tục trong thời gian ngắn") đều xảy ra trong
vòng 12 giây sau lượt trước của chính tài khoản đó; các lượt cách từ 12 giây trở lên là 0/53.
Bộ giới hạn theo domain (token bucket) không bảo đảm hai lượt liền nhau thuộc hai tài khoản
khác nhau, vì tài khoản được chọn trước khi chờ cổng.

Module không phụ thuộc thư viện nào của bot để test offline được.
"""
from __future__ import annotations

import asyncio
import time
from typing import Callable


class AccountCooldown:
    """Đặt chỗ thời điểm gửi sớm nhất cho từng cặp (domain, tài khoản)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._next_allowed: dict[tuple[str, str], float] = {}

    @staticmethod
    def _key(domain: str, account: str) -> tuple[str, str]:
        return (str(domain or "").casefold(), str(account or "").casefold())

    def reserve(self, domain: str, account: str, interval: float) -> float:
        """Đặt chỗ lượt gửi kế tiếp, trả về số giây phải chờ (>= 0).

        Không có `await` giữa lúc đọc và ghi nên an toàn giữa các task asyncio. Mốc ghi
        nhớ là thời điểm dự kiến gửi; nếu sau đó còn phải chờ token thì khoảng cách thật
        chỉ lớn hơn, không bao giờ nhỏ hơn `interval`.
        """
        try:
            interval = float(interval)
        except (TypeError, ValueError):
            return 0.0
        if interval <= 0 or not account:
            return 0.0
        key = self._key(domain, account)
        now = self._clock()
        start = max(now, self._next_allowed.get(key, 0.0))
        self._next_allowed[key] = start + interval
        return max(0.0, start - now)

    def penalize(self, domain: str, account: str, interval: float) -> None:
        """Sau khi bị chặn: coi như cửa sổ của server bắt đầu lại từ lượt bị chặn."""
        try:
            interval = float(interval)
        except (TypeError, ValueError):
            return
        if interval <= 0 or not account:
            return
        key = self._key(domain, account)
        until = self._clock() + interval
        if until > self._next_allowed.get(key, 0.0):
            self._next_allowed[key] = until

    async def wait(self, domain: str, account: str, interval: float) -> float:
        """Đặt chỗ rồi ngủ cho tới lượt của tài khoản; trả về số giây đã chờ."""
        wait = self.reserve(domain, account, interval)
        if wait > 0:
            await asyncio.sleep(wait)
        return wait
