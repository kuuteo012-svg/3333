"""Offline test: khoảng nghỉ theo tài khoản cho XX8 (PATCH_MARKER_2026-12-15-xx8-account-cooldown)."""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("TELEGRAM_API_ID", "1")
os.environ.setdefault("TELEGRAM_API_HASH", "test")

from account_cooldown import AccountCooldown
from config import Config

XX8 = "getcodexx8bonus.pages.dev"


class FakeClock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def test_reserve_logic():
    clk = FakeClock()
    cd = AccountCooldown(clock=clk)
    assert cd.reserve(XX8, "conve99sau", 13.0) == 0.0          # lượt đầu: không chờ
    clk.t += 7.5
    assert abs(cd.reserve(XX8, "conve99sau", 13.0) - 5.5) < 1e-9  # cùng tài khoản sau 7,5s: chờ thêm 5,5s
    assert cd.reserve(XX8, "minichan011", 13.0) == 0.0          # tài khoản khác: không bị ảnh hưởng
    assert cd.reserve("other.com", "conve99sau", 13.0) == 0.0   # domain khác: không bị ảnh hưởng
    assert cd.reserve(XX8, "CONVE99SAU", 13.0) > 0.0            # không phân biệt hoa thường
    assert cd.reserve(XX8, "conve99sau", 0.0) == 0.0            # interval 0 = tắt
    assert cd.reserve(XX8, "", 13.0) == 0.0                     # thiếu tài khoản = bỏ qua
    assert cd.reserve(XX8, "x", "abc") == 0.0                   # cấu hình hỏng không làm sập


def test_never_below_interval():
    clk = FakeClock()
    cd = AccountCooldown(clock=clk)
    sends = []
    for step in (0.0, 1.0, 0.0, 3.0, 8.0, 0.5, 30.0):
        clk.t += step
        w = cd.reserve(XX8, "a", 13.0)
        sends.append(clk.t + w)
    gaps = [b - a for a, b in zip(sends, sends[1:])]
    assert all(g >= 13.0 - 1e-9 for g in gaps), gaps


def test_penalize():
    clk = FakeClock()
    cd = AccountCooldown(clock=clk)
    cd.penalize(XX8, "a", 13.0)
    assert abs(cd.reserve(XX8, "a", 13.0) - 13.0) < 1e-9
    clk.t += 20.0
    cd.penalize(XX8, "a", 13.0)  # không rút ngắn mốc đã đặt chỗ
    assert cd.reserve(XX8, "b", 13.0) == 0.0


async def _async_wait():
    cd = AccountCooldown()
    t0 = time.monotonic()
    await asyncio.gather(
        cd.wait(XX8, "a", 0.2), cd.wait(XX8, "a", 0.2), cd.wait(XX8, "b", 0.2)
    )
    return time.monotonic() - t0


def test_async_wait_serializes_same_account_only():
    elapsed = asyncio.run(_async_wait())
    assert 0.17 <= elapsed < 0.45, elapsed  # 2 lượt cùng tài khoản cách ~0,2s; tài khoản b chạy song song


def test_config_and_markers():
    assert Config.DOMAIN_ACCOUNT_MIN_INTERVAL_SECONDS[XX8] >= 12.0
    marker = "PATCH_MARKER_2026-12-15-xx8-account-cooldown"
    for name in ("config.py", "main_script.py", "account_cooldown.py"):
        assert marker in (ROOT / name).read_text(encoding="utf-8"), name


def main():
    for fn in (
        test_reserve_logic, test_never_below_interval, test_penalize,
        test_async_wait_serializes_same_account_only, test_config_and_markers,
    ):
        fn()
    print("XX8_ACCOUNT_COOLDOWN_TEST_PASS 5/5")


if __name__ == "__main__":
    main()
