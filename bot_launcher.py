"""Acquire the bot lock BEFORE Edge preflight, then run the bot in this process."""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import runpy
import socket
import struct
import subprocess
import sys
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from instance_guard import acquire_process_guard


def _user_requested_stop() -> bool:
    """True if the user asked to stop the bot (Ctrl+C / closing the CMD window / logoff)."""
    try:
        from features import get_shutdown_handler

        return bool(get_shutdown_handler().shutdown_initiated)
    except Exception:
        return False


def _probe_edge_cdp_fast(port: int, timeout_s: float = 2.0) -> bool:
    """Kiểm tra nhanh Edge CDP (HTTP /json/version + WebSocket Target.getTargets) bằng thư viện chuẩn (~10ms).

    Tránh gọi PowerShell (~2s) và cdp_preflight.py (~3s) mỗi lần khởi động khi Edge đã chạy sẵn.
    """
    try:
        req = Request(f"http://127.0.0.1:{port}/json/version", headers={"User-Agent": "AutoBot-Probe/1.0"})
        with urlopen(req, timeout=timeout_s) as resp:
            info = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
    except Exception:
        return False

    browser_str = str(info.get("Browser") or "")
    ua_str = str(info.get("User-Agent") or "")
    ws_url = str(info.get("webSocketDebuggerUrl") or "")
    if not (browser_str.startswith(("Edg/", "Edge/")) or "Edg/" in ua_str):
        return False
    parsed = urlsplit(ws_url)
    if (
        parsed.scheme != "ws"
        or parsed.hostname not in ("127.0.0.1", "localhost")
        or (parsed.port or 80) != port
        or not parsed.path.startswith("/devtools/browser/")
    ):
        return False

    sock = None
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=timeout_s)
        sock.settimeout(timeout_s)
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        handshake = (
            f"GET {target} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        sock.sendall(handshake)

        hdr = b""
        while b"\r\n\r\n" not in hdr and len(hdr) < 8192:
            chunk = sock.recv(1024)
            if not chunk:
                return False
            hdr += chunk
        if b"101 " not in hdr.split(b"\r\n", 1)[0]:
            return False

        payload = b'{"id":1,"method":"Target.getTargets"}'
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        header = struct.pack("!BB", 0x81, 0x80 | len(payload)) + mask
        sock.sendall(header + masked)

        leftover = hdr.split(b"\r\n\r\n", 1)[1]
        if len(leftover) < 2:
            leftover += sock.recv(4096)
        return len(leftover) >= 2
    except Exception:
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


def _probe_edge_exit_code(port: int, wait_s: float = 0.0) -> int:
    """Trả mã chuẩn cho run_edge_preflight.bat: 0=OK, 1=trống, 2=cổng bị chiếm, 4=Edge CDP treo."""
    deadline = time.monotonic() + max(0.0, float(wait_s))
    while True:
        if _probe_edge_cdp_fast(port, timeout_s=2.0):
            return 0
        if time.monotonic() >= deadline:
            break
        time.sleep(0.25)

    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.0):
            pass
    except OSError:
        return 1

    try:
        req = Request(f"http://127.0.0.1:{port}/json/version", headers={"User-Agent": "AutoBot-Probe/1.0"})
        with urlopen(req, timeout=1.5) as resp:
            info = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
        browser_str = str(info.get("Browser") or "")
        ua_str = str(info.get("User-Agent") or "")
        if browser_str.startswith(("Edg/", "Edge/")) or "Edg/" in ua_str:
            return 4
    except Exception:
        pass
    return 2


def _read_cdp_config(root: Path) -> tuple[int, str, str]:
    """Đọc cấu hình CDP 1 lần duy nhất trong chính tiến trình bot_launcher."""
    try:
        from config import Config

        host = str(getattr(Config, "EDGE_CDP_HOST", "127.0.0.1") or "127.0.0.1").strip()
        port = int(getattr(Config, "EDGE_CDP_PORT", 9224) or 9224)
        prof = str(getattr(Config, "EDGE_PROFILE_DIR", "") or "").strip()
        if not prof:
            prof = str(root / "edge_bot_profile")
        return port, host, prof
    except Exception:
        return 9224, "127.0.0.1", str(root / "edge_bot_profile")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--edge-only", action="store_true")
    parser.add_argument("--restart-edge", action="store_true")
    parser.add_argument("--probe-cdp", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--probe-wait", type=float, default=0.0, help=argparse.SUPPRESS)
    args = parser.parse_args()

    # Chế độ probe nội bộ cho run_edge_preflight.bat: chạy nhanh không chiếm khóa instance
    if args.probe_cdp > 0:
        return _probe_edge_exit_code(args.probe_cdp, wait_s=args.probe_wait)

    acquire_process_guard()
    root = Path(__file__).resolve().parent
    os.chdir(root)
    if os.name != "nt":
        print("run.bat requires Windows.", file=sys.stderr)
        return 1

    cdp_port, cdp_host, edge_profile_dir = _read_cdp_config(root)

    # Fast-path: khi Edge CDP đã sẵn sàng và không yêu cầu --edge-only / --restart-edge,
    # bỏ qua hoàn toàn cmd.exe + PowerShell + cdp_preflight.py (~7 giây tiết kiệm mỗi lần mở bot).
    fast_ready = (
        not args.edge_only
        and not args.restart_edge
        and cdp_host in ("127.0.0.1", "localhost")
        and 1 <= cdp_port <= 65535
        and _probe_edge_cdp_fast(cdp_port, timeout_s=1.8)
    )
    if fast_ready:
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleTitleW(f"Browser Bot - Edge CDP {cdp_port}")
        except Exception:
            pass
        print(f"[OK] Edge CDP san sang (fast-probe) tai 127.0.0.1:{cdp_port}.", flush=True)
    else:
        env = os.environ.copy()
        env["BOT_DIR"] = str(root)
        env["AUTOBOT_INTERNAL_PREFLIGHT"] = "1"
        env["AUTOBOT_CDP_PORT"] = str(cdp_port)
        env["AUTOBOT_EDGE_PROFILE_DIR"] = edge_profile_dir
        if not args.edge_only:
            env["AUTOBOT_FAST_PREFLIGHT"] = "1"
        command = [env.get("COMSPEC", "cmd.exe"), "/d", "/c", "run_edge_preflight.bat"]
        if args.restart_edge:
            command.append("--restart-edge")
        command.append("--edge-only")
        result = subprocess.run(command, cwd=root, env=env, check=False)
        if result.returncode != 0 or args.edge_only:
            return result.returncode

    # Set the BLAS worker budget before the bot imports NumPy or OpenCV.
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    print("[*] Khoi dong bot...", flush=True)
    # No second Python bot process: same PID and same held lock.
    sys.argv = [str(root / "main_script.py")]
    try:
        runpy.run_path(sys.argv[0], run_name="__main__")
    except SystemExit as exc:
        # User-requested stop -> always exit 0 so run.bat does not auto-restart.
        if _user_requested_stop():
            return 0
        code = exc.code
        return code if isinstance(code, int) else (0 if code is None else 1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
