r"""
Registers Windows Reboot Auto-Start & 5-Minute Self-Healing KeepAlive (`install_autostart.py`)
----------------------------------------------------------------------------------------------
Sets up:
  1. Windows Startup Folder Launcher (`%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\LeapFar_ReactiveSniper.cmd`)
  2. Windows Task Scheduler 5-Minute KeepAlive Task (`LeapFar_ReactiveSniper_KeepAlive`)
  3. Windows Task Scheduler Logon Task (`LeapFar_ReactiveSniper_AutoStart`, if permitted without elevation)
  4. Immediately triggers & verifies the windowless background daemon (`http://127.0.0.1:8787/api/overview`)
"""

import json
import os
import subprocess
import time
import urllib.request


def main() -> None:
    base = os.path.dirname(os.path.abspath(__file__))
    pyw = os.path.join(base, ".venv", "Scripts", "pythonw.exe")
    if not os.path.exists(pyw):
        pyw = os.path.join(base, ".venv", "Scripts", "python.exe")
    wd = os.path.join(base, "autostart_watchdog.py")

    # 1. Windows Startup Folder `.cmd` Launcher (fires automatically on Windows ARSO / logon)
    startup_dir = os.path.join(
        os.environ["APPDATA"], r"Microsoft\Windows\Start Menu\Programs\Startup"
    )
    os.makedirs(startup_dir, exist_ok=True)
    startup_cmd = os.path.join(startup_dir, "LeapFar_ReactiveSniper.cmd")
    with open(startup_cmd, "w", encoding="utf-8") as f:
        f.write(f'@echo off\r\ncd /d "{base}"\r\nstart "" "{pyw}" "{wd}"\r\n')
    print("1. Startup Folder Launcher:", startup_cmd, "-> OK:", os.path.exists(startup_cmd))

    # 2. Windows Task Scheduler Tasks
    tr_cmd = f'"{pyw}" "{wd}"'
    r_logon = subprocess.run(
        ["schtasks", "/create", "/tn", "LeapFar_ReactiveSniper_AutoStart", "/tr", tr_cmd, "/sc", "ONLOGON", "/f"],
        capture_output=True,
        text=True,
    )
    print("2. Task Scheduler ONLOGON :", r_logon.returncode, (r_logon.stdout or r_logon.stderr).strip())

    r_keep = subprocess.run(
        ["schtasks", "/create", "/tn", "LeapFar_ReactiveSniper_KeepAlive", "/tr", tr_cmd, "/sc", "MINUTE", "/mo", "5", "/f"],
        capture_output=True,
        text=True,
    )
    print("3. Task Scheduler 5m Heal :", r_keep.returncode, (r_keep.stdout or r_keep.stderr).strip())

    # 3. Trigger live test via Task Scheduler right now!
    r_run = subprocess.run(
        ["schtasks", "/run", "/tn", "LeapFar_ReactiveSniper_KeepAlive"],
        capture_output=True,
        text=True,
    )
    print("4. Live Task Trigger Run  :", r_run.returncode, (r_run.stdout or r_run.stderr).strip())

    # 4. Poll up to 12 seconds for windowless daemon + Dashboard API to come online
    for _ in range(12):
        time.sleep(1.0)
        try:
            raw = urllib.request.urlopen("http://127.0.0.1:8787/api/overview", timeout=2.5).read().decode("utf-8")
            ov = json.loads(raw)
            if ov.get("daemon_health", {}).get("online"):
                print(
                    "5. Verified Live Windowless Daemon:",
                    {
                        "daemon_online": ov["daemon_health"]["online"],
                        "sleep_lock_active": ov["daemon_health"]["sleep_lock_active"],
                        "chrome_online": ov["chrome"]["online"],
                        "needs_login": ov["chrome"]["needs_login"],
                        "sniper_auto_claim": ov["runtime"]["sniper_auto_claim"],
                    },
                )
                return
        except Exception:
            pass
    print("WARNING: Timed out waiting for http://127.0.0.1:8787/api/overview")


if __name__ == "__main__":
    main()
