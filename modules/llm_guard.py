"""Keeps the local FreeLLMAPI router alive for scheduled runs.

The router is a Microsoft Store app installed under the user profile. If it is
closed from the tray, every generation task fails. This module probes /v1/models
and relaunches the app from its Start Menu shortcut (or its AppUserModelID).
"""

import os
import subprocess
import time

import requests

from dotenv import load_dotenv

from modules import quiet

load_dotenv()

BASE_URL = (os.getenv("LLM_BASE_URL") or os.getenv("LLM_FALLBACK_BASE_URL")
            or "http://127.0.0.1:31415/v1").rstrip("/")
API_KEY = (os.getenv("LLM_API_KEY") or os.getenv("LLM_FALLBACK_API_KEY") or "").strip()

SHORTCUT = os.getenv("FREELLMAPI_SHORTCUT") or os.path.join(
    os.environ.get("APPDATA", ""),
    "Microsoft", "Windows", "Start Menu", "Programs", "Startup", "FreeLLMAPI.lnk",
)
AUMID = os.getenv("FREELLMAPI_AUMID") or "TashAhmed.FreeLLMAPI_6nczed04ys4da!FreeLLMAPI"


def is_alive(timeout=5):
    try:
        headers = {"Authorization": f"Bearer {API_KEY}"} if API_KEY else {}
        response = requests.get(f"{BASE_URL}/models", headers=headers, timeout=timeout)
        return response.status_code == 200 and bool(response.json().get("data"))
    except Exception:
        return False


def launch():
    """Try the .lnk first, then the Store app via its AUMID."""
    launched = False
    try:
        if os.path.exists(SHORTCUT):
            os.startfile(SHORTCUT)  # noqa: S110 - Windows-only by design
            launched = True
    except Exception:
        launched = False

    if not launched:
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            quiet.Popen(
                ["explorer.exe", f"shell:AppsFolder\\{AUMID}"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=flags,
            )
            launched = True
        except Exception:
            pass
    return launched


def ensure(wait=90):
    """Return {'ok': bool, 'action': ..., 'detail': ...}."""
    if is_alive():
        return {"ok": True, "action": "already_running"}

    if not launch():
        return {"ok": False, "action": "launch_failed",
                "detail": f"shortcut={SHORTCUT}, aumid={AUMID}"}

    deadline = time.time() + wait
    while time.time() < deadline:
        if is_alive():
            return {"ok": True, "action": "started"}
        time.sleep(3)
    return {"ok": False, "action": "start_timeout",
            "detail": f"router did not answer within {wait}s"}
