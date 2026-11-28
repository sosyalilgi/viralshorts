"""Açılış sonrası kendi kendine iyileşme (self-healing) katmanı.

Windows'ta iki görev çalıştırır ( AutoShorts-Boot-Restore / Health-Watchdog ).
Üretim VM'de Windows görevleri YOK'tur — aynı kontrol `cf-tunnel.service` ve
`scheduler.py --loop` daemon'u üzerinden yapılır; Windows servisi aranmaz.

Yapılanlar:
- Webapp (8000) ayakta değilse pythonw ile sessizce başlatılır, tekrarlanan
  kopyalar temizlenir.
- Cloudflared servisi ve public tünel kontrol edilir (servis zaten Automatic).
- FreeLLMAPI router'ı llm_guard.ensure() ile ayağa kaldırılır.
- 5 Ana zamanlayıcı görevin varlığı doğrulanır.

Tüm sonuçlar olay akışına yazılır; onarım/hata mesajları Telegram'a gider,
rutin "her şey tamam" mesajları gönderilmez (spam olmasın diye).
"""

import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager

import requests
from dotenv import load_dotenv

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

from modules import quiet, win_tasks

WEBAPP_HEALTH = "http://127.0.0.1:" + (os.getenv("PORT") or "8001").strip() + "/health"
PYTHONW = os.path.join(PROJECT_ROOT, "venv", "Scripts", "pythonw.exe")
PYTHON_UI = os.path.join(PROJECT_ROOT, "venv", "bin", "python")
WEBAPP_SCRIPT = os.path.join(PROJECT_ROOT, "webapp.py")
TUNNEL_URL = (os.getenv("PUBLIC_TUNNEL_URL") or "").strip()
REQUIRED_TASKS = [
    "AutoShorts-Slot-0", "AutoShorts-Slot-1", "AutoShorts-Slot-2",
    "AutoShorts-LLM-Watchdog", "AutoShorts-Upload-Retry",
    "AutoShorts-Boot-Restore", "AutoShorts-Health-Watchdog",
]
_DETACHED = (
    getattr(subprocess, "DETACHED_PROCESS", 0x8)
    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
    | getattr(subprocess, "CREATE_NO_WINDOW", 0x8000000)
)
IS_WINDOWS = os.name == "nt"
IS_DOCKER = os.path.exists("/.dockerenv")


def _emit(level, stage, message, telegram=None):
    from modules import activity

    kwargs = {} if telegram is None else {"telegram": telegram}
    return activity.emit("resilience", level, stage, message, **kwargs)


def webapp_alive():
    try:
        response = requests.get(WEBAPP_HEALTH, timeout=5)
        return response.status_code == 200 and bool(response.json().get("ok"))
    except Exception:
        return False


def ensure_webapp():
    """Webapp ayakta değilse başlatır. Sağlıklıysa hiçbir şey yapmaz.

    Not: fazla kopya temizliği kaldırıldı — iki onarım süreci aynı anda
    çalışırsa birbirinin başlattığı süreci öldürebiliyordu. Kopyalar zararsız;
    önemli olan /health'in 200 dönmesi.
    """
    if webapp_alive():
        return {"ok": True, "action": "already_running"}

    if IS_WINDOWS:
        if not os.path.isfile(PYTHONW):
            _emit("error", "webapp", "pythonw.exe bulunamadi — webapp baslatilamadi.", telegram=True)
            return {"ok": False, "action": "no_pythonw"}
        python_bin, flags = PYTHONW, _DETACHED
    else:
        python_bin = sys.executable if not IS_DOCKER else PYTHON_UI
        if not os.path.isfile(python_bin) and shutil.which("python3"):
            python_bin = shutil.which("python3")
        flags = 0
        if IS_DOCKER:
            _emit("warn", "webapp", "Docker icinde webapp CMD ile yonetiliyor, otomatik baslatma atlandi.")
            return {"ok": False, "action": "docker_managed"}

    try:
        kwargs = dict(
            cwd=PROJECT_ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
        )
        if IS_WINDOWS:
            kwargs["creationflags"] = flags
        else:
            kwargs["start_new_session"] = True
        quiet.Popen(
            [python_bin, WEBAPP_SCRIPT, "--host", "0.0.0.0", "--port", "8000"],
            **kwargs,
        )
    except Exception as e:
        _emit("error", "webapp", f"Webapp başlatılamadı: {e}", telegram=True)
        return {"ok": False, "action": "start_failed", "detail": str(e)[:160]}

    for _ in range(30):
        time.sleep(1)
        if webapp_alive():
            _emit("success", "webapp", "Webapp yeniden başlatıldı ve /health 200 dönüyor.",
                  telegram=True)
            return {"ok": True, "action": "started"}

    _emit("error", "webapp", "Webapp 30 sn içinde ayağa kalkmadı.", telegram=True)
    return {"ok": False, "action": "start_timeout"}


def router_alive():
    # Docker'da FreeLLMAPI harici (host/tunnel) — yerel router baslatmak gerekmez.
    if IS_DOCKER:
        from modules import llm

        try:
            return bool(llm.discover_models())
        except Exception:
            return False
    from modules import llm_guard

    return llm_guard.is_alive()


def ensure_router():
    if IS_DOCKER:
        # Harici LLM erisilemiyorsa sadece bildir; Windows shortcut'i calistirma.
        alive = router_alive()
        if not alive:
            _emit("warn", "router", "FreeLLMAPI erisilemiyor (harici servis).", telegram=True)
        return {"ok": alive, "action": "external"}
    from modules import llm_guard

    result = llm_guard.ensure(wait=45)
    if result.get("action") == "started":
        _emit("success", "router", "FreeLLMAPI router otomatik yeniden başlatıldı.", telegram=True)
    elif result.get("action") in ("launch_failed", "start_timeout"):
        _emit("error", "router", f"Router başlatılamadı: {result.get('detail')}", telegram=True)
    return result


def _is_windows():
    return os.name == "nt"


def tunnel_status():
    """Windows'ta Cloudflared servisi; VM'de host systemd (container'dan görünmez).

    VM'de tünel sağlığının tek güvenilir göstergesi public health URL'dir —
    `/health` 302 (Cloudflare Access) döner, 500+ gerçek arızadır.
    """
    reachable = None
    if TUNNEL_URL:
        try:
            response = requests.get(TUNNEL_URL, timeout=10)
            reachable = response.status_code < 500
        except requests.RequestException:
            reachable = False
    if _is_windows():
        return {"service": win_tasks.service_status("Cloudflared"),
                "start_type": "Automatic", "reachable": reachable}
    return {
        "service": "active(host)" if reachable is not False else "inactive",
        "start_type": "host-managed (cf-tunnel.service)",
        "reachable": reachable,
    }


def ensure_tunnel():
    info = tunnel_status()
    healthy = (info["service"].upper() in ("RUNNING", "ACTIVE")
               or info["service"].lower().startswith("active"))
    if not healthy:
        if _is_windows():
            info["service"] = win_tasks.start_service("Cloudflared")
            healthy = info["service"].upper() == "RUNNING"
            if not healthy:
                _emit("warn", "tünel", f"Cloudflared servisi çalışmıyor ({info['service']}).",
                      telegram=True)
        # VM'de servis host systemd'de; container'dan restart edilmez.
        # VM autofix servisi / systemd Restart=always zaten ilgileniyor.
    if not healthy and not _is_windows():
        _emit("warn", "tünel", "VM tüneli erişilemiyor (cf-tunnel.service kontrol et).",
              telegram=True)
    if info["reachable"] is False:
        _emit("warn", "tünel", "Public tünel adresine ulaşılamıyor.", telegram=True)
    return info


def task_status():
    if not _is_windows():
        # Üretim VM: Windows görevleri yok; scheduler.py --loop daemon çalışır.
        return {"found": {}, "missing": [], "disabled": [], "production": True,
                "note": "VM: scheduler.py --loop (3 slot/gün) — Windows görevleri devre dışı."}
    found = {}
    for task in win_tasks.task_list():
        found[task["name"]] = {
            "state": task.get("state", ""),
            "enabled": task.get("enabled", ""),
            "last_result": task.get("result", ""),
        }
    missing = [name for name in REQUIRED_TASKS if name not in found]
    disabled = [
        name for name, info in found.items()
        if info["enabled"].lower() not in ("enabled", "true")
    ]
    return {"found": found, "missing": missing, "disabled": disabled}


def status():
    router = router_alive()
    return {
        "webapp": webapp_alive(),
        "webapp_processes": 1 if webapp_alive() else 0,
        "router": router,
        "tunnel": tunnel_status(),
        "tasks": task_status(),
    }


def _repair_unlocked(boot=False):
    if boot:
        _emit("info", "açılış", "Açılış onarımı başlatıldı.", telegram=False)

    webapp = ensure_webapp()
    tunnel = ensure_tunnel()
    router = ensure_router()
    tasks = task_status()

    problems = []
    if not webapp.get("ok"):
        problems.append("webapp")
    svc = str(tunnel.get("service", ""))
    if svc.upper() != "RUNNING" and not svc.lower().startswith("active"):
        problems.append("tünel-servis")
    if tunnel.get("reachable") is False:
        problems.append("tünel-erşim")
    if not router.get("ok"):
        problems.append("router")
    if tasks["missing"] or tasks["disabled"]:
        problems.append("görevler")

    if problems:
        _emit("warn", "onarım", "Kontrol sonrası eksikler: " + ", ".join(problems), telegram=True)
    else:
        _emit("info", "onarım", "Tüm bileşenler sağlıklı (webapp, tünel, router, 7 görev).",
              telegram=False)

    return {
        "ok": not problems,
        "problems": problems,
        "webapp": webapp,
        "tunnel": tunnel,
        "router": router,
        "tasks": tasks,
    }


@contextmanager
def _repair_lock():
    """Aynı anda birden fazla onarım çalışmasını engeller."""
    lock_path = os.path.join(PROJECT_ROOT, ".mp", "resilience.lock")
    acquired = False
    try:
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode("utf-8"))
        os.close(fd)
        acquired = True
    except FileExistsError:
        try:
            if time.time() - os.path.getmtime(lock_path) > 180:
                os.remove(lock_path)
                fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                acquired = True
        except OSError:
            pass
    except OSError:
        pass
    try:
        yield acquired
    finally:
        if acquired:
            try:
                os.remove(lock_path)
            except OSError:
                pass


def repair(boot=False):
    with _repair_lock() as acquired:
        if not acquired:
            return {"ok": True, "action": "another_repair_running"}
        return _repair_unlocked(boot=boot)


# --- CLI ---
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Açılış/self-healing kontrolü")
    parser.add_argument("--boot", action="store_true", help="Açılış onarımı")
    parser.add_argument("--repair", action="store_true", help="Onarım turu")
    parser.add_argument("--status", action="store_true", help="Durum görüntüsü")
    args = parser.parse_args()

    if args.boot:
        print(json.dumps(repair(boot=True), indent=2, ensure_ascii=False))
    elif args.repair:
        print(json.dumps(repair(), indent=2, ensure_ascii=False))
    else:
        print(json.dumps(status(), indent=2, ensure_ascii=False))
