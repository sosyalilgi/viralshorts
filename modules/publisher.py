import os
import json
import time
import hashlib

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

# Uploading is the only scope this needs. Keeping it narrow means the consent
# screen cannot hand out read/write access to the rest of the channel.
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]

TOKEN_URI = "https://oauth2.googleapis.com/token"

PROJECT_ROOT = os.path.dirname(os.path.dirname(__file__))
HISTORY_FILE = os.path.join(PROJECT_ROOT, "youtube_uploads.json")

RETRYABLE_STATUS = (500, 502, 503, 504)


class YouTubeUploader:
    """
    Uploads finished Shorts with a long-lived refresh token so unattended runs
    never need a browser. Also keeps a local history so the same render is
    never uploaded twice, and writes a metadata sidecar next to the video.
    """

    def __init__(self):
        self.client_id = os.getenv("YOUTUBE_CLIENT_ID")
        self.client_secret = os.getenv("YOUTUBE_CLIENT_SECRET")
        self.refresh_token = os.getenv("YOUTUBE_REFRESH_TOKEN")

        missing = [
            name for name, value in (
                ("YOUTUBE_CLIENT_ID", self.client_id),
                ("YOUTUBE_CLIENT_SECRET", self.client_secret),
                ("YOUTUBE_REFRESH_TOKEN", self.refresh_token),
            ) if not value
        ]
        if missing:
            raise RuntimeError(
                f"{', '.join(missing)} not set. Run authorize_youtube.py once and "
                "copy the values it prints into your .env file."
            )

        self.history = self._load_history()

    @staticmethod
    def _load_history():
        if not os.path.exists(HISTORY_FILE):
            return []
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except (json.JSONDecodeError, OSError):
            return []

    @staticmethod
    def _save_history(history):
        try:
            with open(HISTORY_FILE, "w", encoding="utf-8") as f:
                json.dump(history, f, ensure_ascii=False, indent=2)
        except OSError as e:
            print(f"⚠️ Could not save upload history: {e}")

    @staticmethod
    def _fingerprint(path):
        stat = os.stat(path)
        raw = f"{os.path.basename(path)}:{stat.st_size}:{int(stat.st_mtime)}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

    def _service(self):
        credentials = Credentials(
            token=None,
            refresh_token=self.refresh_token,
            client_id=self.client_id,
            client_secret=self.client_secret,
            token_uri=TOKEN_URI,
            scopes=SCOPES,
        )
        credentials.refresh(Request())
        return build("youtube", "v3", credentials=credentials, cache_discovery=False)

    def upload(self, video_path, title, description, tags=None, privacy_status="private",
               category_id="27", language=None):
        """
        Uploads video_path and returns its Shorts URL, or None on failure.

        privacy_status defaults to 'private' on purpose: an unverified Google
        Cloud project has its uploads forced private anyway, and it gives you a
        chance to review before anything goes live.
        """
        if not os.path.exists(video_path):
            print(f"❌ Upload skipped: {video_path} does not exist.")
            return None

        # YouTube truncates past these limits, so trim deliberately instead.
        title = str(title)[:100]
        description = str(description)[:5000]
        clean_tags = [str(t).strip() for t in (tags or []) if str(t).strip()][:15]

        fingerprint = self._fingerprint(video_path)
        for entry in self.history:
            if entry.get("fingerprint") == fingerprint:
                url = entry.get("url")
                print(f"⏭️ Already uploaded: {os.path.basename(video_path)}")
                if url:
                    print(f"   🔗 {url}")
                return url

        snippet = {
            "title": title,
            "description": description,
            "tags": clean_tags,
            "categoryId": str(category_id),
        }
        if language in ("en", "pt-BR"):
            snippet["defaultLanguage"] = language
            snippet["defaultAudioLanguage"] = language

        body = {
            "snippet": snippet,
            "status": {
                "privacyStatus": privacy_status,
                "selfDeclaredMadeForKids": False,
            },
        }

        print(f"📤 Uploading to YouTube as '{privacy_status}': {title}")
        print(f"   🏷️  {len(clean_tags)} tags | 📝 {len(description)} chars")

        try:
            service = self._service()
        except Exception as e:
            print(f"❌ YouTube auth failed: {e}")
            return None

        media = MediaFileUpload(video_path, chunksize=1024 * 1024, resumable=True,
                                mimetype="video/mp4")
        request = service.videos().insert(part="snippet,status", body=body, media_body=media)

        response = None
        errors = 0
        while response is None:
            try:
                status, response = request.next_chunk()
                if status:
                    pct = int(status.progress() * 100)
                    if pct % 20 == 0:
                        print(f"   📈 {pct}%")
            except HttpError as e:
                code = e.resp.status
                reason = ""
                try:
                    detail = json.loads(e.content.decode("utf-8"))
                    reason = detail.get("error", {}).get("errors", [{}])[0].get("reason", "")
                except Exception:
                    pass

                if reason in ("quotaExceeded", "dailyLimitExceeded"):
                    print("❌ YouTube API quota exhausted. Try again after PST midnight.")
                    return None
                if code in RETRYABLE_STATUS and errors < 4:
                    errors += 1
                    wait = 2 ** errors
                    print(f"   ⚠️ Transient error {code}. Retrying in {wait}s...")
                    time.sleep(wait)
                    continue
                print(f"❌ Upload failed ({code} {reason}): {e}")
                return None
            except Exception as e:
                print(f"❌ Upload failed: {e}")
                return None

        video_id = response.get("id")
        if not video_id:
            print(f"❌ Upload returned no video id: {response}")
            return None

        url = f"https://www.youtube.com/shorts/{video_id}"
        print(f"✅ Uploaded: {url}")

        self.history.append({
            "fingerprint": fingerprint,
            "filename": os.path.basename(video_path),
            "title": title,
            "url": url,
            "privacy": privacy_status,
            "tags": clean_tags,
            "uploaded_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        })
        self._save_history(self.history)

        # Keep the exact fields used for this upload next to the render.
        sidecar = os.path.splitext(video_path)[0] + ".youtube.json"
        try:
            with open(sidecar, "w", encoding="utf-8") as f:
                json.dump({
                    "video_id": video_id,
                    "url": url,
                    "title": title,
                    "description": description,
                    "tags": clean_tags,
                    "privacy": privacy_status,
                }, f, ensure_ascii=False, indent=2)
        except OSError as e:
            print(f"⚠️ Could not write metadata sidecar: {e}")

        return url
