"""Platform soyutlama katmanı — Windows ve Linux/Docker'da aynı arayüz.

Windows: schtasks, pythonw.exe, GetTickCount64
Linux:   /proc/uptime, subprocess.Popen(start_new_session=True), scheduler thread
"""
import os
import subprocess
import sys
import time

IS_WINDOWS = os.name == "nt"
IS_DOCKER = os.path.exists("/.dockerenv")


def boot_time():
    """Sistem açılış zamanı ( insan okunabilir )."""
    if IS_WINDOWS:
        try:
            import ctypes

            ms = ctypes.windll.kernel32.GetTickCount64()
            return time.strftime("%Y-%m-%d %H:%M:%S",
                                 time.localtime(time.time() - ms / 1000.0))
        except Exception:
            pass
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as f:
            seconds = float(f.read().split()[0])
        return time.strftime("%Y-%m-%d %H:%M:%S",
                             time.localtime(time.time() - seconds))
    except Exception:
        return "bilinmiyor"


def platform_name():
    if IS_DOCKER:
        return "docker"
    return "windows" if IS_WINDOWS else "linux"


def spawn_detached(script, args=()):
    """Süreci arka planda, konsolsuz başlatır."""
    from modules import quiet

    cmd = [sys_executable(), os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), script)]
    cmd += list(args)
    if IS_WINDOWS:
        return quiet.Popen(cmd, creationflags=0x00000008 | 0x08000000)  # DETACHED | NO_WINDOW
    return quiet.Popen(cmd, start_new_session=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def sys_executable():
    return "python3" if IS_DOCKER else sys.executable
