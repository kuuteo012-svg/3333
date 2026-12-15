"""Mandatory machine-wide singleton; no Telegram/browser dependencies."""
from __future__ import annotations

import os
import socket
import sys
import threading

DEFAULT_PORT = 19741
MUTEX_NAME = r"Global\AutoBot.Singleton.v1"
EXIT_ALREADY_RUNNING = 23


class InstanceGuard:
    def __init__(self, port: int = DEFAULT_PORT, host: str = "127.0.0.1", *, mutex_name: str | None = None) -> None:
        self.port = int(port)
        self.host = host
        # Production uses a fixed global name. Test ports are isolated.
        self.mutex_name = mutex_name or (MUTEX_NAME if self.port == DEFAULT_PORT else f"{MUTEX_NAME}.test.{self.port}")
        self._sock: socket.socket | None = None
        self._mutex = None
        self._kernel32 = None
        self.error = ""

    def _acquire_windows_mutex(self) -> bool:
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel.CreateMutexW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        ctypes.set_last_error(0)
        # The existence of the named kernel object is the lock, not thread ownership.
        handle = kernel.CreateMutexW(None, False, self.mutex_name)
        error = ctypes.get_last_error()
        if not handle:
            self.error = f"CreateMutexW error={error}"
            return False
        if error == 183:  # ERROR_ALREADY_EXISTS
            kernel.CloseHandle(handle)
            self.error = "Windows global mutex already exists"
            return False
        self._kernel32, self._mutex = kernel, handle
        return True

    def acquire(self) -> bool:
        if self._sock is not None:
            return True
        self.error = ""
        sock = None
        try:
            if os.name == "nt" and not self._acquire_windows_mutex():
                return False
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.set_inheritable(False)
            # Windows: prevent other processes from forcibly reusing the address.
            if os.name == "nt":
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            sock.bind((self.host, self.port))
            sock.listen(1)
            self._sock = sock
            return True
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            if sock is not None:
                sock.close()
            self.release()
            return False

    def release(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            sock.close()
        handle, self._mutex = self._mutex, None
        if handle is not None:
            self._kernel32.CloseHandle(handle)
        self._kernel32 = None


_process_guard: InstanceGuard | None = None
_guard_lock = threading.Lock()


def process_guard_held() -> bool:
    return _process_guard is not None


def acquire_process_guard() -> InstanceGuard:
    """Hold the fixed lock until process exit; fail before runtime imports."""
    global _process_guard
    with _guard_lock:
        if _process_guard is not None:
            return _process_guard
        guard = InstanceGuard()
        if not guard.acquire():
            print(f"[Instance] BLOCKED pid={os.getpid()} port={DEFAULT_PORT}: "
                  f"{guard.error}. Bot is already running or lock unavailable. "
                  "Keep the existing bot; do not start another.", file=sys.stderr, flush=True)
            raise SystemExit(EXIT_ALREADY_RUNNING)
        _process_guard = guard
        print(f"[Instance] LOCKED pid={os.getpid()} port={DEFAULT_PORT}", flush=True)
        return guard
