"""Windows görev/servis sorguları — PowerShell KULLANMADAN.

Gizli PowerShell çağrıları antivirüs/EDR için şüpheli desen olduğundan
`schtasks.exe`, `sc.exe` ve ctypes kullanılır. Tüm çağrılar modules.quiet
üzerinden penceresiz yapılır.
"""

import csv
import ctypes
import io
import os
import time

from modules import quiet

TASK_PREFIX = "AutoShorts-"


def boot_time():
    """GetTickCount64 ile sistem açılış zamanı (PowerShell WMI yerine)."""
    try:
        milliseconds = ctypes.windll.kernel32.GetTickCount64()
        return time.strftime("%Y-%m-%d %H:%M:%S",
                             time.localtime(time.time() - milliseconds / 1000.0))
    except Exception:
        return "bilinmiyor"


def task_list():
    """AutoShorts görevlerini schtasks CSV çıktısından okur."""
    try:
        raw = quiet.check_output(
            ["schtasks", "/query", "/fo", "CSV", "/v"],
            text=True, encoding="utf-8", errors="replace", timeout=25,
        )
    except Exception:
        return []
    result = []
    try:
        for row in csv.DictReader(io.StringIO(raw)):
            name = (row.get("TaskName") or "").strip().lstrip("\\")
            if not name.startswith(TASK_PREFIX):
                continue
            result.append({
                "name": name,
                "state": (row.get("Status") or "").strip(),
                "next": (row.get("Next Run Time") or "").strip(),
                "last": (row.get("Last Run Time") or "").strip(),
                "result": (row.get("Last Result") or "").strip(),
                "enabled": (row.get("Scheduled Task State") or "").strip(),
                "start_time": (row.get("Start Time") or "").strip(),
            })
    except Exception:
        return []
    return result


def service_status(name):
    try:
        raw = quiet.check_output(
            ["sc", "query", name], text=True,
            encoding="utf-8", errors="replace", timeout=10,
        )
    except Exception:
        return "yok"
    for line in raw.splitlines():
        if "STATE" in line.upper():
            value = line.strip().split(":")[-1].strip()
            for word in ("RUNNING", "STOPPED", "START_PENDING", "STOP_PENDING"):
                if word in value.upper():
                    return word
            return value
    return "bilinmiyor"


def start_service(name):
    try:
        quiet.run(["sc", "start", name], capture_output=True, timeout=15)
        return service_status(name)
    except Exception:
        return service_status(name)


def set_slot_start_time(index, local_hhmm):
    """Görev tetikleyicisinin saatini değiştirir (PowerShell gerektirmez)."""
    task = f"{TASK_PREFIX}Slot-{index}"
    try:
        result = quiet.run(
            ["schtasks", "/change", "/tn", task, "/st", local_hhmm],
            capture_output=True, text=True, timeout=20,
        )
        return result.returncode == 0
    except Exception:
        return False
