"""Tự khởi động lại Edge CDP của bot khi tiến trình Edge đã chết.

Vấn đề (log 13/12): cổng CDP 9224 đóng (ECONNREFUSED) lúc 09:04 và 14:48. Watchdog chỉ
thử attach lại mỗi ~17 giây nên Edge không bao giờ quay lại cho tới khi người dùng mở tay
(mất 49 phút lần thứ hai). Sau khi Edge được mở lại thì các tab đã đăng nhập / tab harvester
Turnstile cũng mất, kho token XX88 cần ~40 phút mới đầy lại.

Module này dùng lại đúng đường khởi động của run.bat (run_edge_preflight.bat) nên cờ Edge,
profile, cổng CDP và việc dọn tiến trình Edge treo giống hệt lúc bật bot. Điểm khác duy nhất:
đặt AUTOBOT_RESTORE_SESSION=1 để Edge mở lại các tab của phiên trước.

Cấu hình (.env, đều có mặc định an toàn):
    EDGE_AUTO_RELAUNCH=true                 bật/tắt
    EDGE_AUTO_RELAUNCH_AFTER_FAILS=3        số lần reconnect thất bại liên tiếp trước khi mở lại Edge
    EDGE_AUTO_RELAUNCH_COOLDOWN_SECONDS=120 khoảng cách tối thiểu giữa 2 lần mở lại
    EDGE_AUTO_RELAUNCH_MAX_PER_HOUR=3       tối đa số lần mở lại trong 1 giờ (chống vòng lặp crash)
"""
from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import time
from collections import deque
from pathlib import Path

from config import Config
from logger_setup import logger

_ROOT = Path(__file__).resolve().parent
_CREATE_NO_WINDOW = 0x08000000


def _cfg_bool(name: str, default: bool) -> bool:
    value = getattr(Config, name, default)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _cfg_num(name: str, default: float) -> float:
    try:
        return float(getattr(Config, name, default))
    except (TypeError, ValueError):
        return float(default)


def _port_accepts_connections(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class EdgeSupervisor:
    def __init__(self) -> None:
        self._fail_streak = 0
        self._last_attempt = 0.0
        self._attempts: deque[float] = deque()
        self._lock = asyncio.Lock()

    def on_reconnected(self) -> None:
        self._fail_streak = 0

    async def on_reconnect_failed(self, port: int) -> bool:
        """Gọi sau mỗi lần watchdog reconnect thất bại. True nếu vừa mở lại Edge thành công."""
        if not _cfg_bool("EDGE_AUTO_RELAUNCH", True) or os.name != "nt":
            return False
        host = str(getattr(Config, "EDGE_CDP_HOST", "127.0.0.1") or "127.0.0.1")
        if host not in ("127.0.0.1", "localhost"):
            return False

        loop = asyncio.get_running_loop()
        listening = await loop.run_in_executor(None, _port_accepts_connections, host, int(port), 1.0)
        if listening:
            # Cổng còn mở (Edge treo / đang khởi động): để preflight .bat tự xử lý khi cần,
            # không ép mở lại ở đây để khỏi đóng nhầm Edge đang đăng nhập.
            self._fail_streak = 0
            return False

        self._fail_streak += 1
        need = max(1, int(_cfg_num("EDGE_AUTO_RELAUNCH_AFTER_FAILS", 3)))
        if self._fail_streak < need:
            return False

        async with self._lock:
            now = time.monotonic()
            cooldown = max(30.0, _cfg_num("EDGE_AUTO_RELAUNCH_COOLDOWN_SECONDS", 120.0))
            if now - self._last_attempt < cooldown:
                return False
            max_per_hour = max(1, int(_cfg_num("EDGE_AUTO_RELAUNCH_MAX_PER_HOUR", 3)))
            while self._attempts and now - self._attempts[0] > 3600.0:
                self._attempts.popleft()
            if len(self._attempts) >= max_per_hour:
                logger.error(
                    "🛑 [Edge-Supervisor] Đã mở lại Edge %s lần trong 1 giờ — dừng tự mở để tránh vòng lặp crash. "
                    "Hãy kiểm tra Edge/RAM rồi chạy lại run.bat.",
                    len(self._attempts),
                )
                return False
            self._last_attempt = now
            self._attempts.append(now)
            return await self._relaunch(int(port))

    async def _relaunch(self, port: int) -> bool:
        preflight = _ROOT / "run_edge_preflight.bat"
        if not preflight.exists():
            logger.error("❌ [Edge-Supervisor] Không thấy run_edge_preflight.bat — không thể tự mở lại Edge")
            return False

        profile = str(getattr(Config, "EDGE_PROFILE_DIR", "") or "").strip() or str(_ROOT / "edge_bot_profile")
        env = os.environ.copy()
        env["BOT_DIR"] = str(_ROOT)
        env["AUTOBOT_INTERNAL_PREFLIGHT"] = "1"
        env["AUTOBOT_CDP_PORT"] = str(port)
        env["AUTOBOT_EDGE_PROFILE_DIR"] = profile
        env["AUTOBOT_FAST_PREFLIGHT"] = "1"
        env["AUTOBOT_RESTORE_SESSION"] = "1"  # mở lại các tab đã đăng nhập của phiên trước
        command = [env.get("COMSPEC", "cmd.exe"), "/d", "/c", str(preflight), "--edge-only"]

        logger.warning(
            "♻️ [Edge-Supervisor] Edge CDP %s đã chết — tự mở lại Edge (profile=%s, khôi phục tab phiên trước)",
            port, profile,
        )

        def _run() -> int:
            # DEVNULL (không dùng pipe) để msedge.exe do `start` sinh ra không giữ pipe của bot.
            return subprocess.run(
                command,
                cwd=str(_ROOT),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_CREATE_NO_WINDOW,
                timeout=150,
                check=False,
            ).returncode

        started = time.monotonic()
        try:
            rc = await asyncio.get_running_loop().run_in_executor(None, _run)
        except subprocess.TimeoutExpired:
            logger.error("❌ [Edge-Supervisor] Mở lại Edge quá 150s — bỏ qua lượt này")
            return False
        except Exception as exc:  # noqa: BLE001 - supervisor không được làm sập watchdog
            logger.error("❌ [Edge-Supervisor] Lỗi khi mở lại Edge: %s: %s", type(exc).__name__, exc)
            return False

        if rc == 0:
            self._fail_streak = 0
            logger.info("✅ [Edge-Supervisor] Edge CDP %s đã mở lại sau %.1fs — watchdog sẽ attach và khôi phục TabPool", port, time.monotonic() - started)
            return True
        logger.error("❌ [Edge-Supervisor] run_edge_preflight.bat trả mã %s — Edge chưa mở được", rc)
        return False


_supervisor: EdgeSupervisor | None = None


def get_edge_supervisor() -> EdgeSupervisor:
    global _supervisor
    if _supervisor is None:
        _supervisor = EdgeSupervisor()
    return _supervisor
