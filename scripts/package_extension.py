#!/usr/bin/env python3
r"""
IT-Safe & EDR-Clean Manifest V3 Extension Packager (`scripts/package_extension.py`)
-----------------------------------------------------------------------------------
Produces ONLY clean, transparent, human-auditable MV3 artifacts with ZERO Base64
PowerShell decode scripts (`.b64.txt`), ZERO `.bat` registry/clipboard runners,
ZERO `innerHTML`/`eval`, ZERO Web Speech cloud calls, and ZERO hardcoded PII/secrets:

  1. `dist/LeapFar_Chrome_Extension/`      (Plain readable unpacked MV3 folder + `INSTALL_STEPS.txt`)
  2. `dist/LeapFar_Chrome_Extension.zip`   (Standard clean ZIP archive of the unpacked folder)
"""

import hashlib
import json
import os
import re
import shutil
import sys
import zipfile

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXT_SRC_DIR = os.path.join(ROOT_DIR, "extension")
DIST_DIR = os.path.join(ROOT_DIR, "dist")
DIST_EXT_DIR = os.path.join(DIST_DIR, "LeapFar_Chrome_Extension")
DIST_ZIP_PATH = os.path.join(DIST_DIR, "LeapFar_Chrome_Extension.zip")
LEGACY_WORK_PKG_DIR = os.path.join(ROOT_DIR, "Work_PC_Installation_Package")

FORBIDDEN_CODE_PATTERNS = (
    (re.compile(r"\binnerHTML\b"), "DOM XSS prohibited: innerHTML found"),
    (re.compile(r"\bouterHTML\b"), "DOM XSS prohibited: outerHTML found"),
    (re.compile(r"\binsertAdjacentHTML\b"), "DOM XSS prohibited: insertAdjacentHTML found"),
    (re.compile(r"\beval\s*\("), "Code injection prohibited: eval() found"),
    (re.compile(r"\bnew\s+Function\s*\("), "Code injection prohibited: new Function() found"),
    (re.compile(r"webkitSpeechRecognition|SpeechRecognition"), "Cloud speech streaming prohibited in extension"),
    (re.compile(r"Ctrl\+Enter", re.IGNORECASE), "Ctrl+Enter string prohibited in extension"),
    (re.compile(r"\bauto" + r"disp\b", re.IGNORECASE), "Legacy automated tag prohibited in extension"),
    (re.compile(r"(?<![A-Za-z0-9])[6-9]\d{9}(?![A-Za-z0-9])"), "Hardcoded 10-digit Indian phone PII found"),
    (re.compile(r"bot\d{6,12}:[A-Za-z0-9_-]{20,}"), "Hardcoded Telegram bot token found"),
    (re.compile(r"AIza[0-9A-Za-z_-]{35}"), "Hardcoded Google API key found"),
)

INSTALL_STEPS_TEXT = """LEAPFAR CHROME EXTENSION (v2.2) — CLEAN MANUAL INSTALL STEPS
============================================================

BEFORE INSTALLING ON A CORPORATE / WORK PC:
  • Open `chrome://policy` in Chrome first to check `ExtensionInstallBlocklist` / Developer Mode policy.
  • This folder contains ONLY plain, human-readable Manifest V3 JavaScript/HTML/JSON files (zero .exe/.bat/.ps1/obfuscation).

60-SECOND INSTALL ON PERSONAL PC (OR UNRESTRICTED CHROME):
  1. Open Google Chrome and type `chrome://extensions` in the address bar (press Enter).
     (Note: If you also use the isolated automation Chrome window, open `chrome://extensions` inside THAT Chrome window too if you want the HUD there.)
  2. Toggle ON "Developer mode" in the top-right corner.
  3. Click "Load unpacked" (top-left) and select the `LeapFar_Chrome_Extension` folder.
  4. Open any SuperLeap lead (`https://app.superleap.com/lead/records/...` or `https://guvi.superleap.com/lead/records/...`):
       • Top-right SL-Green Live TAT Pill appears automatically (`Alt+T` for follow-up timers, `Alt+M` to collapse).
       • Press `Alt+D` for the Zero-Mouse Disposition Bar, `Alt+N` for Lead Scratchpad, or `Alt+O` to jump between SuperLeap and Dora.
"""


def run_security_and_manifest_gate() -> list[str]:
    manifest_path = os.path.join(EXT_SRC_DIR, "manifest.json")
    if not os.path.isfile(manifest_path):
        raise RuntimeError(f"Missing manifest.json at {manifest_path}")

    manifest = json.loads(open(manifest_path, "r", encoding="utf-8").read())
    if manifest.get("manifest_version") != 3:
        raise RuntimeError("manifest_version must be 3")

    raw_manifest = json.dumps(manifest)
    if "<all_urls>" in raw_manifest:
        raise RuntimeError("manifest.json must NEVER request <all_urls>")

    allowed_hosts = {"https://guvi.superleap.com/*", "https://zen-dora.guvilabs.com/*"}
    actual_hosts = set(manifest.get("host_permissions") or [])
    if actual_hosts != allowed_hosts:
        raise RuntimeError(f"host_permissions must strictly equal {sorted(allowed_hosts)}, got {sorted(actual_hosts)}")

    for icon_rel in (manifest.get("icons") or {}).values():
        if not os.path.isfile(os.path.join(EXT_SRC_DIR, icon_rel)):
            raise RuntimeError(f"Missing icon referenced in manifest.json: {icon_rel}")

    prod_files: list[str] = []
    for root, _dirs, files in os.walk(EXT_SRC_DIR):
        for fn in sorted(files):
            if fn.startswith(".") or fn.endswith((".pyc", ".map", ".b64", ".bat", ".ps1", ".exe")):
                continue
            full = os.path.join(root, fn)
            rel = os.path.relpath(full, EXT_SRC_DIR)
            prod_files.append(rel)
            if fn.endswith((".js", ".html", ".json", ".css")):
                txt = open(full, "r", encoding="utf-8").read()
                for rx, err_msg in FORBIDDEN_CODE_PATTERNS:
                    m = rx.search(txt)
                    if m:
                        raise RuntimeError(f"[SECURITY GATE FAILED] {rel}: {err_msg} ('{m.group(0)}')")

    return prod_files


def package_clean_extension() -> dict:
    prod_files = run_security_and_manifest_gate()

    # Purge ALL legacy EDR-triggering `.b64.txt` and `.bat` bundles from `dist/` and `Work_PC_Installation_Package/`
    if os.path.isdir(DIST_DIR):
        shutil.rmtree(DIST_DIR)
    if os.path.isdir(LEGACY_WORK_PKG_DIR):
        shutil.rmtree(LEGACY_WORK_PKG_DIR)

    os.makedirs(DIST_EXT_DIR, exist_ok=True)
    for rel in prod_files:
        src = os.path.join(EXT_SRC_DIR, rel)
        dst = os.path.join(DIST_EXT_DIR, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)

    install_txt_path = os.path.join(DIST_EXT_DIR, "INSTALL_STEPS.txt")
    with open(install_txt_path, "w", encoding="utf-8") as fp:
        fp.write(INSTALL_STEPS_TEXT)
    with open(os.path.join(DIST_DIR, "INSTALL_STEPS.txt"), "w", encoding="utf-8") as fp:
        fp.write(INSTALL_STEPS_TEXT)

    with zipfile.ZipFile(DIST_ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for root, _dirs, files in os.walk(DIST_EXT_DIR):
            for fn in sorted(files):
                full = os.path.join(root, fn)
                arcname = os.path.join("LeapFar_Chrome_Extension", os.path.relpath(full, DIST_EXT_DIR))
                zf.write(full, arcname)

    # Round-trip verify ZIP contains zero `.bat`, `.ps1`, `.b64`, or `.exe` files
    with zipfile.ZipFile(DIST_ZIP_PATH, "r") as zf_chk:
        names = zf_chk.namelist()
        bad = [n for n in names if n.lower().endswith((".bat", ".ps1", ".b64", ".b64.txt", ".exe", ".vbs"))]
        if bad:
            raise RuntimeError(f"EDR-triggering files found inside ZIP: {bad}")
        assert any(n.endswith("manifest.json") for n in names), "manifest.json missing from ZIP"

    # Sync unpacked folder to `%USERPROFILE%\LeapFar_Chrome_Extension` for 1-click Personal PC `Load unpacked`
    user_prof = os.environ.get("USERPROFILE", "")
    user_ext_dir = ""
    if user_prof and os.path.isdir(user_prof):
        user_ext_dir = os.path.join(user_prof, "LeapFar_Chrome_Extension")
        os.makedirs(user_ext_dir, exist_ok=True)
        for rel in prod_files:
            src = os.path.join(DIST_EXT_DIR, rel)
            dst = os.path.join(user_ext_dir, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
        shutil.copy2(install_txt_path, os.path.join(user_ext_dir, "INSTALL_STEPS.txt"))

    sha256_zip = hashlib.sha256(open(DIST_ZIP_PATH, "rb").read()).hexdigest()
    print("=" * 76)
    print("LEAPFAR v2.2.0 CLEAN MV3 EXTENSION PACKAGED (ZERO B64 / ZERO BAT / EDR-SAFE)")
    print("=" * 76)
    print(f"  • Unpacked Folder  : {DIST_EXT_DIR}")
    print(f"  • Clean ZIP Bundle : {DIST_ZIP_PATH} ({os.path.getsize(DIST_ZIP_PATH)} bytes)")
    print(f"  • ZIP SHA-256      : {sha256_zip}")
    if user_ext_dir:
        print(f"  • Personal PC Sync : {user_ext_dir}")
    return {"dist_ext_dir": DIST_EXT_DIR, "dist_zip": DIST_ZIP_PATH, "sha256": sha256_zip}


if __name__ == "__main__":
    try:
        package_clean_extension()
    except Exception as exc:
        print(f"PACKAGING FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
