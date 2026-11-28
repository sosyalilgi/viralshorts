"""Run bazlı uçtan uca kayıt (append-only JSONL).

Her üretim/iyileştirme denemesi tek bir run_id altında toplanır:
konu, aşamalar, hatalar, healer kararları, çıktı ve yayın sonucu.
Web `/api/runs`, Telegram /kontrol ve iyileştirme ajanı bu dosyayı okur.
"""

import json
import os
import time
import uuid
from datetime import datetime

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNS_FILE = os.path.join(PROJECT_ROOT, "intelligence", "pipeline_runs.jsonl")
LOCK_FILE = os.path.join(PROJECT_ROOT, ".mp", "run_log.lock")
MAX_LINES = 500


def _now():
    return datetime.now().isoformat(timespec="seconds")


def _load():
    try:
        with open(RUNS_FILE, "r", encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    except (OSError, json.JSONDecodeError):
        return []


def _save(records):
    try:
        os.makedirs(os.path.dirname(RUNS_FILE), exist_ok=True)
        temp = RUNS_FILE + ".tmp"
        with open(temp, "w", encoding="utf-8") as f:
            for record in records[-MAX_LINES:]:
                f.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        os.replace(temp, RUNS_FILE)
    except OSError:
        pass


def _locked(fn):
    acquired = False
    try:
        os.makedirs(os.path.dirname(LOCK_FILE), exist_ok=True)
        fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
        acquired = True
    except FileExistsError:
        try:
            if time.time() - os.path.getmtime(LOCK_FILE) > 60:
                os.remove(LOCK_FILE)
                fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                acquired = True
        except OSError:
            pass
    try:
        return fn()
    finally:
        if acquired:
            try:
                os.remove(LOCK_FILE)
            except OSError:
                pass


def start_run(kind="generate", **meta):
    run_id = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"
    record = {
        "run_id": run_id,
        "kind": kind,
        "started_at": _now(),
        "finished_at": None,
        "status": "running",
        "stages": {},
        "errors": [],
        "healing": [],
        "output": None,
        "publish": None,
        "meta": meta,
    }

    def work():
        records = _load()
        records.append(record)
        _save(records)

    _locked(work)
    return run_id


def update(run_id, **changes):
    def work():
        records = _load()
        for record in records:
            if record.get("run_id") == run_id:
                record.update(changes)
                break
        _save(records)

    _locked(work)


def stage(run_id, name, status, **meta):
    def work():
        records = _load()
        for record in records:
            if record.get("run_id") != run_id:
                continue
            record["stages"][name] = {
                "status": status, "at": _now(), **meta,
            }
            break
        _save(records)

    _locked(work)


def error(run_id, stage_name, message, **meta):
    def work():
        records = _load()
        for record in records:
            if record.get("run_id") != run_id:
                continue
            record["errors"].append({
                "stage": stage_name, "message": str(message)[:400],
                "at": _now(), **meta,
            })
            record["status"] = "failed"
            break
        _save(records)

    _locked(work)


def heal(run_id, strategy, result, **meta):
    def work():
        records = _load()
        for record in records:
            if record.get("run_id") != run_id:
                continue
            record["healing"].append({
                "strategy": strategy, "result": str(result)[:200],
                "at": _now(), **meta,
            })
            break
        _save(records)

    _locked(work)


def finish(run_id, status, **meta):
    update(run_id, status=status, finished_at=_now(), **meta)


def _mark_stale_running(records, stale_hours=2):
    """1 saatten uzun 'running' kayıtları 'failed' işaretle (process ölmüş)."""
    from datetime import datetime

    changed = False
    for r in records:
        if r.get("status") != "running":
            continue
        started = str(r.get("started_at") or "")
        try:
            when = datetime.fromisoformat(started.replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.astimezone()
            if (datetime.now().astimezone() - when).total_seconds() > stale_hours * 3600:
                r["status"] = "failed"
                errs = r.setdefault("errors", [])
                errs.append({"stage": "stale", "message": "takılı run otomatik kapatıldı",
                             "at": _now()})
                changed = True
        except ValueError:
            pass
    return changed


def latest(limit=25):
    records = _load()
    if _mark_stale_running(records):
        _save(records)
    return list(reversed(records[-limit:]))


def find_failed(limit=10, stale_running_hours=2):
    """Başarısız run'lar + bayat 'running' kayıtları (takılı kalmış) döner.

    Bir run 2 saatten uzun 'running' kaldıysa process ölmüş demektir;
    healer onu da iyileştirme adayı olarak görmeli.
    """
    from datetime import datetime

    result = []
    for r in reversed(_load()):
        status = r.get("status")
        if status == "failed":
            result.append(r)
        elif status == "running":
            started = str(r.get("started_at") or "")
            try:
                when = datetime.fromisoformat(started.replace("Z", "+00:00"))
                if when.tzinfo is None:
                    when = when.astimezone()
                age = (datetime.now().astimezone() - when).total_seconds()
                if age > stale_running_hours * 3600:
                    result.append(r)
            except ValueError:
                pass
        if len(result) >= limit:
            break
    return result


def find(run_id):
    for record in _load():
        if record.get("run_id") == run_id:
            return record
    return None
