"""
FreeLLMAPI multi-model orchestration layer.

One OpenAI-compatible endpoint exposes 300+ models. This module maps each
pipeline task to a capability profile, discovers which models are actually
available, and walks a fallback chain so a single busy/dead model never stops
an unattended Shorts run.

Usage:
    from modules import llm
    response = llm.ask(task="script", prompt="...", json_mode=True)
    response.text / response.model / response.attempts
"""

import json
import os
import re
import time
from types import SimpleNamespace

import requests
from dotenv import load_dotenv

load_dotenv()

BASE_URL = (os.getenv("LLM_BASE_URL") or os.getenv("LLM_FALLBACK_BASE_URL")
            or "http://127.0.0.1:31415/v1").rstrip("/")
API_KEY = (os.getenv("LLM_API_KEY") or os.getenv("LLM_FALLBACK_API_KEY") or "").strip()
MODELS_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".mp", "llm_models.json")
USAGE_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".mp", "llm_usage.jsonl")
CACHE_TTL = 600  # seconds

# Geçici gateway hatalarında aynı model için üstel backoff.
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
try:
    RETRY_LIMIT = max(0, int(os.getenv("LLM_MAX_RETRIES") or "2"))
except ValueError:
    RETRY_LIMIT = 2
try:
    RETRY_BASE = max(0.5, float(os.getenv("LLM_RETRY_BASE") or "2"))
except ValueError:
    RETRY_BASE = 2.0

# Ordered preference lists. Names are matched against /v1/models output.
CAPABILITIES = {
    # Bu API key ile ölçülen çalışan modeller: auto, gemini-flash-lite,
    # gpt-oss-120b, qwen3-guard-4b. free-router/auto-route/fusion 429/503,
    # qwq-32b 404, qwen3-reranker-8b 400 dönüyor — ilk sıralara alınmaz.
    "topic":    ["auto", "gemini-flash-lite", "gpt-oss-120b", "qwen3-guard-4b"],
    "script":   ["auto", "gemini-flash-lite", "gpt-oss-120b", "qwen3-guard-4b"],
    "metadata": ["auto", "gemini-flash-lite", "gpt-oss-120b", "qwen3-guard-4b"],
    "judge":    ["auto", "gemini-flash-lite", "gpt-oss-120b", "qwen3-guard-4b"],
    "vision":   ["auto", "gemini-flash-lite", "qwen2.5-vl-72b", "qwen3-vl-30b",
                 "qwen3-vl-235b-a22b-instruct", "nemotron-3.5-super-vl",
                 "llama-3.2-11b-vision", "aya-vision-32b"],
    "ocr":      ["auto", "gemini-flash-lite", "deepseek-ocr-2", "dots-ocr", "nemotron-parse-2.0"],
    "code":     ["auto", "gemini-flash-lite", "north-mini-code",
                 "qwen3-coder-480b-a35b-instruct", "qwen2.5-coder-32b",
                 "codestral", "devstral-2"],
    # qwen3-guard-4b bir safety classifier; istenen JSON şemasını uygulamaz
    # (her yanıt {"Safety": ...}). Bu yüzden son sıraya alındı.
    "guard":    ["auto", "gemini-flash-lite", "gpt-oss-120b", "qwen3-guard-4b"],
    "rank":     ["auto", "gemini-flash-lite", "gpt-oss-120b", "qwen3-guard-4b"],
    "analyst":  ["auto", "gemini-flash-lite", "gpt-oss-120b", "qwen3-guard-4b"],
    "optimizer": ["auto", "gemini-flash-lite", "gpt-oss-120b", "qwen3-guard-4b"],
    "agent": ["auto", "gemini-flash-lite", "gpt-oss-120b", "qwen3-guard-4b"],
    "ceo": ["auto", "gemini-flash-lite", "gpt-oss-120b", "qwen3-guard-4b"],
    # viralshorts Telegram ajanları
    "support": ["auto", "gemini-flash-lite", "qwen3-guard-4b"],
    "creative": ["auto", "gemini-flash-lite", "gpt-oss-120b", "qwen3-guard-4b"],
    "sched": ["auto", "gemini-flash-lite", "qwen3-guard-4b"],
}

GLOBAL_FALLBACK = ["auto", "gemini-flash-lite", "gpt-oss-120b", "qwen3-guard-4b"]

# Optional user-facing speed/quality profiles.
PROFILE = (os.getenv("LLM_PROFILE") or "auto").strip().lower()
PROFILE_PREFER = {
    "quality": ["auto", "gpt-oss-120b", "gemini-flash-lite"],
    "fast": ["gemini-flash-lite", "auto", "qwen3-guard-4b"],
}

LAST_CALLS = []
_MODELS_CACHE = {"at": 0, "ids": []}


# ------------------------------------------------------------- discovery ---
def _headers():
    if not API_KEY:
        raise RuntimeError(
            "LLM_API_KEY / LLM_FALLBACK_API_KEY is not set. Add the FreeLLMAPI key to .env."
        )
    return {"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"}


def discover_models(force=False, allow_stale=True):
    """Return model ids, cached for CACHE_TTL seconds.

    allow_stale=False disables the on-disk fallback: health checks must never
    treat a cached list as proof that the gateway is reachable.
    """
    now = time.time()
    if not force and _MODELS_CACHE["ids"] and now - _MODELS_CACHE["at"] < CACHE_TTL:
        return _MODELS_CACHE["ids"]

    ids = []
    try:
        response = requests.get(f"{BASE_URL}/models", headers=_headers(), timeout=10)
        if response.status_code == 200:
            payload = response.json()
            ids = [item.get("id") for item in payload.get("data", []) if item.get("id")]
    except Exception as e:
        print(f"⚠️ Model discovery failed: {e}")

    if not ids and allow_stale and os.path.exists(MODELS_FILE):
        try:
            with open(MODELS_FILE, "r", encoding="utf-8") as f:
                ids = json.load(f).get("ids", [])
        except (json.JSONDecodeError, OSError):
            pass

    _MODELS_CACHE.update({"at": now, "ids": ids})
    if ids:
        try:
            os.makedirs(os.path.dirname(MODELS_FILE), exist_ok=True)
            with open(MODELS_FILE, "w", encoding="utf-8") as f:
                json.dump({"fetched_at": now, "ids": ids}, f, ensure_ascii=False, indent=2)
        except OSError:
            pass
    return ids


def endpoint_alive(timeout=8):
    """Live-only gateway probe — no in-memory or on-disk model cache."""
    try:
        response = requests.get(f"{BASE_URL}/models", headers=_headers(),
                                timeout=timeout)
        if response.status_code != 200:
            return False
        return bool([m for m in response.json().get("data", []) if m.get("id")])
    except Exception:
        return False


def _resolve(name, available):
    """Find the closest real model id for a preference name."""
    if not available:
        return name
    if name in available:
        return name
    lowered = name.lower()
    for model_id in available:
        if model_id.lower() == lowered:
            return model_id
    for model_id in available:
        ml = model_id.lower()
        if ml.startswith(lowered) or lowered in ml:
            return model_id
    return None


def candidates(task, prefer=None, fallback=None, available=None):
    available = available if available is not None else discover_models()
    ordered = []
    for group in (prefer or [], CAPABILITIES.get(task, []), fallback or [], GLOBAL_FALLBACK):
        for name in group:
            resolved = _resolve(name, available)
            if resolved and resolved not in ordered:
                ordered.append(resolved)
    return ordered


# ------------------------------------------------------------------ call ---
def _log_call(record):
    LAST_CALLS.append(record)
    if len(LAST_CALLS) > 100:
        del LAST_CALLS[:50]
    try:
        os.makedirs(os.path.dirname(USAGE_FILE), exist_ok=True)
        with open(USAGE_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _clean_json(text):
    text = (text or "").strip()
    for fence in ("```json", "```JSON", "```"):
        if text.startswith(fence):
            text = text[len(fence):].strip()
    if text.endswith("```"):
        text = text[:-3].strip()
    return text


def ask(task, prompt, json_mode=False, temperature=0.8, max_tokens=None,
        prefer=None, fallback=None, timeout=90, votes=1, required_keys=None):
    """
    Ask the best available model for this task.

    Returns SimpleNamespace(text, model, task, attempts, votes).
    Raises RuntimeError only when every candidate failed.
    """
    available = discover_models()
    profile_prefer = PROFILE_PREFER.get(PROFILE, []) if task != "vision" else []
    models = candidates(task, profile_prefer + list(prefer or []), fallback, available)
    if not models:
        models = [prefer[0]] if prefer else ["auto"]

    attempts = []
    for model in models:
        body = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": temperature,
        }
        if max_tokens:
            body["max_tokens"] = max_tokens
        if json_mode:
            body["response_format"] = {"type": "json_object"}

        started = time.time()
        try:
            response = requests.post(
                f"{BASE_URL}/chat/completions",
                headers=_headers(),
                json=body,
                timeout=timeout,
            )
            status = response.status_code
            retries = 0
            # 429/5xx geçici hatalarda aynı modeli üstel gecikmeyle yeniden dene.
            while status in RETRYABLE_STATUS and retries < RETRY_LIMIT:
                time.sleep(RETRY_BASE * (2 ** retries))
                response = requests.post(
                    f"{BASE_URL}/chat/completions",
                    headers=_headers(),
                    json=body,
                    timeout=timeout,
                )
                status = response.status_code
                retries += 1
            latency = round(time.time() - started, 2)

            if status != 200:
                attempts.append({"model": model, "status": status,
                                 "ok": False, "retries": retries})
                _log_call({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "task": task,
                           "model": model, "status": status, "ok": False,
                           "retries": retries, "latency": latency})
                continue

            content = response.json()["choices"][0]["message"]["content"]
            if json_mode:
                content = _clean_json(content)
                # Some routers ignore response_format but still return valid JSON.
                parsed = json.loads(content)
                # Bazı modeller (ör. qwen3-guard-4b) şemayı yoksayıp kendi
                # JSON'larını döner. Eksik anahtar = başarısız deneme sayılır.
                missing = [k for k in (required_keys or []) if k not in parsed]
                if missing:
                    attempts.append({"model": model, "status": 200, "ok": False,
                                     "schema_missing": missing, "latency": latency})
                    _log_call({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "task": task,
                               "model": model, "status": 200, "ok": False,
                               "schema_missing": missing, "latency": latency})
                    continue

            attempts.append({"model": model, "status": 200, "ok": True, "latency": latency})
            _log_call({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "task": task,
                       "model": model, "status": 200, "ok": True, "latency": latency})
            return SimpleNamespace(text=content, model=model, task=task,
                                   attempts=attempts, votes=votes)
        except Exception as e:
            attempts.append({"model": model, "status": "error", "ok": False, "error": str(e)[:120]})
            _log_call({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "task": task,
                       "model": model, "status": "error", "ok": False, "error": str(e)[:120]})

    raise RuntimeError(
        f"All {len(models)} models failed for task '{task}': "
        + ", ".join(f"{a['model']}({a['status']})" for a in attempts)
    )


def ask_json(task, prompt, required_keys=None, **kwargs):
    """Ask and guarantee a parsed JSON object with the expected keys."""
    response = ask(task, prompt, json_mode=True,
                   required_keys=required_keys, **kwargs)
    return json.loads(_clean_json(response.text)), response


def ask_vision(task, prompt, image_path, prefer=None, fallback=None, timeout=120):
    """Send one image plus a prompt to a vision-capable model.

    Tries the OpenAI-style multimodal content list first; if the router rejects
    it, retries with a plain image_url string. Returns the same namespace as
    ask() with an extra 'vision' flag.
    """
    import base64

    with open(image_path, "rb") as f:
        raw = f.read()
    mime = "image/png" if str(image_path).lower().endswith(".png") else "image/jpeg"
    data_url = f"data:{mime};base64,{base64.b64encode(raw).decode()}"

    available = discover_models()
    models = candidates(task, prefer, fallback, available)
    attempts = []

    for model in models:
        for style in ("list", "string"):
            image_part = (
                {"type": "image_url", "image_url": {"url": data_url}}
                if style == "list" else data_url
            )
            content = (
                [{"type": "text", "text": prompt}, image_part]
                if style == "list" else prompt
            )
            body = {
                "model": model,
                "messages": [{"role": "user",
                              "content": content if style == "list" else [
                                  {"type": "text", "text": prompt},
                                  {"type": "image_url", "image_url": {"url": data_url}},
                              ]}],
            }
            if style == "string":
                # Some routers want a content list but a bare URL string.
                body["messages"][0]["content"] = [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": data_url},
                ]
            started = time.time()
            try:
                response = requests.post(f"{BASE_URL}/chat/completions",
                                         headers=_headers(), json=body, timeout=timeout)
                latency = round(time.time() - started, 2)
                if response.status_code != 200:
                    attempts.append({"model": model, "style": style,
                                     "status": response.status_code, "ok": False})
                    continue
                text = response.json()["choices"][0]["message"]["content"]
                attempts.append({"model": model, "style": style,
                                 "status": 200, "ok": True, "latency": latency})
                _log_call({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "task": task + "_vision",
                           "model": model, "status": 200, "ok": True, "latency": latency})
                return SimpleNamespace(text=text, model=model, task=task,
                                       attempts=attempts, vision=True)
            except Exception as e:
                attempts.append({"model": model, "style": style, "status": "error",
                                 "ok": False, "error": str(e)[:100]})

    raise RuntimeError(f"All vision models failed for '{task}': "
                       + ", ".join(f"{a['model']}({a['status']})" for a in attempts))


def capability_summary():
    """For the info pool / web UI: which models are configured per task."""
    available = discover_models()
    return {
        task: [m for m in (_resolve(name, available) or name for name in names)]
        for task, names in CAPABILITIES.items()
    }
