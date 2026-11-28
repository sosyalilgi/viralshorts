"""Verify that a Short really is publicly reachable after an upload.

YouTube Studio sometimes reports success while the video stays a draft. The
public oEmbed endpoint is a simple, authentication-free way to confirm it.
"""

import re

import requests


def video_id_from_url(url):
    match = re.search(r"(?:shorts/|watch\?v=|/video/)([\w-]{11})", url or "")
    return match.group(1) if match else None


def verify_public(url, expected_title=None, timeout=15):
    """Return {'ok', 'title', 'error'} using YouTube's public oEmbed endpoint."""
    video_id = video_id_from_url(url)
    if not video_id:
        return {"ok": False, "error": "no video id in URL"}

    try:
        response = requests.get(
            "https://www.youtube.com/oembed",
            params={"url": f"https://www.youtube.com/shorts/{video_id}", "format": "json"},
            timeout=timeout,
        )
        if response.status_code != 200:
            return {"ok": False, "error": f"oEmbed HTTP {response.status_code}"}
        data = response.json()
        title = str(data.get("title") or "")
        ok = True
        if expected_title:
            # Titles can be normalized slightly by YouTube; compare loosely.
            normalize = lambda s: re.sub(r"[^a-z0-9]+", "", (s or "").lower())
            ok = normalize(expected_title)[:40] == normalize(title)[:40]
        return {"ok": ok, "title": title, "video_id": video_id}
    except Exception as e:
        return {"ok": False, "error": str(e)[:150]}
