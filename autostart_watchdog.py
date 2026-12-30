r"""
Windowless Reboot Auto-Start Watchdog (`autostart_watchdog.py`)
---------------------------------------------------------------
Launched invisibly via `.venv\Scripts\pythonw.exe` on Windows boot / sign-in.

Safeguards:
  1. Single-Instance Kernel Mutex (`Local\LeapFarWatchdogSingleton`) — duplicate triggers exit in 1ms.
  2. Single Minimized Chrome Window (`127.0.0.1:9222`) — launches with `SW_SHOWMINNOACTIVE` + `--start-minimized`
     and anti-throttling flags so Chrome never steals OS focus or spawns a second window.
  3. Silent Daemon Routing — runs `superleap_daemon.py` via `pythonw.exe` (`CREATE_NO_WINDOW`) and routes
     all stdout/stderr to `logs/daemon_runtime.log`.
"""

import ctypes
import logging
from logging.handlers import RotatingFileHandler
import os
import socket
import subprocess
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(BASE_DIR)

LOGS_DIR = os.path.join(BASE_DIR, "logs")
os.makedirs(LOGS_DIR, exist_ok=True)

log_handler = RotatingFileHandler(
    os.path.join(LOGS_DIR, "autostart_watchdog.log"),
    maxBytes=1_500_000,
    backupCount=2,
    encoding="utf-8",
)
logging.basicConfig(
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    level=logging.INFO,
    handlers=[log_handler],
)
logger = logging.getLogger("LeapFar.Watchdog")

_WATCHDOG_MUTEX = None
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_AWAYMODE_REQUIRED = 0x00000040


def acquire_watchdog_mutex() -> bool:
    global _WATCHDOG_MUTEX
    if sys.platform != "win32":
        return True
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    h = kernel32.CreateMutexW(None, False, "Local\\LeapFarWatchdogSingleton")
    err = ctypes.get_last_error()
    if not h:
        return True
    if err == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(h)
        return False
    _WATCHDOG_MUTEX = h
    return True


def keep_pc_awake() -> None:
    if sys.platform != "win32":
        return
    try:
        res = ctypes.windll.kernel32.SetThreadExecutionState(
            ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_AWAYMODE_REQUIRED
        )
        if res == 0:
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    except Exception:
        pass


def wait_for_wifi_ready(timeout_sec: int = 120) -> bool:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        try:
            with socket.create_connection(("api.telegram.org", 443), timeout=4.0):
                return True
        except OSError:
            time.sleep(3.0)
    return False


def ensure_minimized_single_chrome() -> None:
    try:
        import lead_sniper

        lead_sniper.ensure_chrome_cdp_running()
    except Exception as exc:
        logger.warning(f"Minimized Chrome check note: {exc}")


def main() -> None:
    if not acquire_watchdog_mutex():
        return

    keep_pc_awake()
    logger.info("LeapFar Silent Watchdog started — waiting for network connectivity...")
    net_ok = wait_for_wifi_ready(120)
    ensure_minimized_single_chrome()
    logger.info(f"Network ready (ok={net_ok}). Supervising superleap_daemon.py -> logs/daemon_runtime.log")

    pythonw_exe = os.path.join(BASE_DIR, ".venv", "Scripts", "pythonw.exe")
    if not os.path.exists(pythonw_exe):
        pythonw_exe = os.path.join(BASE_DIR, ".venv", "Scripts", "python.exe")

    daemon_script = os.path.join(BASE_DIR, "superleap_daemon.py")
    runtime_log_path = os.path.join(LOGS_DIR, "daemon_runtime.log")
    no_window_flag = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    while True:
        keep_pc_awake()
        ensure_minimized_single_chrome()
        with open(runtime_log_path, "a", encoding="utf-8") as log_fp:
            proc = subprocess.Popen(
                [pythonw_exe, daemon_script],
                cwd=BASE_DIR,
                stdout=log_fp,
                stderr=subprocess.STDOUT,
                creationflags=no_window_flag,
                close_fds=True,
            )
            logger.info(f"Spawned silent superleap_daemon.py (PID={proc.pid})")
            rc = proc.wait()
        if rc == 0:
            logger.info("superleap_daemon.py exited cleanly (code 0). Re-checking in 15s...")
            time.sleep(15.0)
        else:
            logger.warning(f"superleap_daemon.py exited with code {rc} — restarting in 8s...")
            time.sleep(8.0)


if __name__ == "__main__":
    main()
