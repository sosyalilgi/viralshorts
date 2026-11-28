"""FreeLLMAPI media endpoint'leri için küçük ortak HTTP istemcisi.

`llm.py` text/chat akışını yönetir; bu modül **media catalog** (görsel, ses)
üzerinden gider. Tüm çağrılarda `model=auto` kullanılır — sabit provider ID'leri
zamanla bayatlayabilir (404/503) ve üretimi durdurur.

Başarısızlık her zaman fail-open: çağıran modül mevcut stok/gradient veya
edge-tts yoluna döner.
"""

import json
import os
import time
import urllib.error
import urllib.request
import uuid

from dotenv import load_dotenv

load_dotenv()


def config():
    base = (os.getenv("LLM_BASE_URL") or os.getenv("LLM_FALLBACK_BASE_URL")
            or "http://127.0.0.1:31415/v1").rstrip("/")
    key = (os.getenv("LLM_API_KEY") or os.getenv("LLM_FALLBACK_API_KEY") or "").strip()
    return base, key


def flag(name, default=False):
    raw = (os.getenv(name) or "").strip().lower()
    return default if not raw else raw in ("1", "true", "yes", "on")


def number(name, default, cast=int):
    try:
        return cast((os.getenv(name) or "").strip())
    except (TypeError, ValueError):
        return default


def _request(url, body, headers, timeout):
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def post_json(path, payload, attempts=2):
    """OpenAIJSON benzeri media isteği; 2 deneme + kısa backoff."""
    base, key = config()
    timeout = number("MEDIA_TIMEOUT_SECONDS", 90)
    last_error = None
    for index in range(max(1, attempts)):
        try:
            raw = _request(
                base + path,
                json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                {"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                timeout,
            )
            return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code in (400, 401, 403, 404):
                break
            time.sleep(1.5 * (index + 1))
        except Exception as exc:
            last_error = exc
            time.sleep(1.0 * (index + 1))
    raise last_error or RuntimeError("media isteği başarısız")


def post_binary(path, payload, attempts=1):
    """Video gibi binary dönen media endpoint'leri için (JSON parse edilmez)."""
    base, key = config()
    timeout = number("MEDIA_TIMEOUT_SECONDS", 120)
    last_error = None
    for index in range(max(1, attempts)):
        try:
            return _request(
                base + path,
                json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                {"Authorization": "Bearer " + key, "Content-Type": "application/json"},
                timeout,
            )
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code in (400, 401, 402, 403, 404, 413):
                break
            time.sleep(1.5 * (index + 1))
        except Exception as exc:
            last_error = exc
            time.sleep(1.0 * (index + 1))
    raise last_error or RuntimeError("binary media isteği başarısız")


def post_multipart(path, fields, files, attempts=1):
    """fields: {name: value}; files: [(name, filename, mime, bytes)]."""
    base, key = config()
    timeout = number("MEDIA_TIMEOUT_SECONDS", 90)
    boundary = "----shortstube" + uuid.uuid4().hex
    chunks = []
    for name, value in (fields or {}).items():
        chunks.append(
            ("--" + boundary + "\r\n"
             'Content-Disposition: form-data; name="' + name + '"\r\n\r\n'
             + str(value) + "\r\n").encode("utf-8")
        )
    for name, filename, mime, content in (files or []):
        chunks.append(
            ("--" + boundary + "\r\n"
             'Content-Disposition: form-data; name="' + name + '"; filename="'
             + filename + '"\r\nContent-Type: ' + mime + "\r\n\r\n").encode("utf-8")
        )
        chunks.append(content)
        chunks.append(b"\r\n")
    chunks.append(("--" + boundary + "--\r\n").encode("utf-8"))
    body = b"".join(chunks)

    last_error = None
    for index in range(max(1, attempts)):
        try:
            raw = _request(
                base + path, body,
                {"Authorization": "Bearer " + key,
                 "Content-Type": "multipart/form-data; boundary=" + boundary},
                timeout,
            )
            return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code in (400, 401, 403, 404, 413):
                break
            time.sleep(1.5 * (index + 1))
        except Exception as exc:
            last_error = exc
            time.sleep(1.0 * (index + 1))
    raise last_error or RuntimeError("media multipart isteği başarısız")
