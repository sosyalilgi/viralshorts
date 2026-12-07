import argparse
import asyncio
import json
import os
import re
import shutil
import sys
from datetime import datetime

from dotenv import load_dotenv

from modules import activity, audio_qa, fact_check, format_spec, run_log
from modules.brain import ContentBrain
from modules.asset_manager import AssetManager
from modules.audio import AudioEngine
from modules.composer import Composer
from modules.paths import ensure_ffmpeg_on_path

load_dotenv()

CURRENT_RUN_ID = None
ensure_ffmpeg_on_path()


def clean_cache():
    """
    Safely deletes temporary files.
    Includes a Safety Lock to prevent deleting anything outside the project.
    """
    print("🧹 Cleaning up temporary files...")

    # 1. Define the specific target folders
    folders_to_clean = [
        os.path.join(os.getcwd(), "assets", "audio_clips"),
        os.path.join(os.getcwd(), "assets", "video_clips"),
        os.path.join(os.getcwd(), "assets", "temp")
    ]

    for folder in folders_to_clean:
        # SAFETY CHECK 1: Ensure folder actually exists
        if not os.path.exists(folder):
            continue

        # SAFETY CHECK 2: Double check we are inside our project "assets" folder
        # This prevents the script from ever touching C:\ or System32
        if "assets" not in folder:
            print(f"   🚨 SECURITY ALERT: Skipping {folder} because it looks unsafe!")
            continue

        # Loop through files inside the folder
        for filename in os.listdir(folder):
            file_path = os.path.join(folder, filename)

            try:
                if os.path.isfile(file_path) or os.path.islink(file_path):
                    os.unlink(file_path) # Delete the file
                    print(f"      Deleted: {filename}") # Print so you can see it working
                elif os.path.isdir(file_path):
                    shutil.rmtree(file_path) # Delete subfolders if any
            except Exception as e:
                print(f"   ❌ Failed to delete {file_path}. Reason: {e}")

    print("✨ Workspace clean!")


def resolve_upload_method(args=None):
    """auto -> Firefox if a valid profile is configured, otherwise the API."""
    explicit = getattr(args, 'upload_method', None) if args is not None else None
    if explicit and explicit != "auto":
        return explicit
    env_method = (os.getenv("UPLOAD_METHOD") or "auto").strip().lower()
    if env_method in ("api", "browser"):
        return env_method
    from modules.browser_uploader import bot_profile_dir

    return "browser" if os.path.isdir(bot_profile_dir()) else "api"


def preflight(args=None):
    """
    Verifies everything an unattended run depends on. Returns a list of problems;
    an empty list means the pipeline is safe to start.
    """
    problems = []

    if args is not None and (args.upload or getattr(args, 'upload_existing', None)):
        method = resolve_upload_method(args)
        print(f"📤 Upload method: {method}")
        if method == "browser":
            from modules.browser_uploader import bot_profile_dir

            if not os.path.isdir(bot_profile_dir()):
                problems.append(
                    "İzole bot profili yok — çalıştır: "
                    "python modules\\browser_uploader.py --setup-session"
                )
            try:
                import modules.browser_uploader  # noqa: F401
            except ImportError as e:
                problems.append(f"Browser upload eksik: {e}. pip install -r requirements.txt")
        else:
            try:
                import modules.publisher  # noqa: F401
            except ImportError as e:
                problems.append(f"--upload needs the Google client libraries ({e}). "
                                "Run: pip install -r requirements.txt")
            for key in ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN"):
                if not os.getenv(key):
                    problems.append(f"{key} is not set — run authorize_youtube.py once to mint it.")

    if not shutil.which("ffmpeg"):
        problems.append("ffmpeg not found on PATH — install it (see README Prerequisites).")
    if not shutil.which("ffprobe"):
        problems.append("ffprobe not found on PATH — it ships with ffmpeg.")

    # Üretim LLM'i FreeLLMAPI üzerinden çalışır; GEMINI_API_KEY artık gerekli değil.
    from modules import llm

    if not llm.API_KEY:
        problems.append(
            "LLM_API_KEY / LLM_FALLBACK_API_KEY is not set — add the FreeLLMAPI key to .env."
        )

    # Pexels is optional: AssetManager falls back to locally generated
    # animated gradient clips when no key is configured.
    pexels_key = (os.getenv("PEXELS_API_KEY") or "").strip()
    if not pexels_key or pexels_key.startswith("your_"):
        print("ℹ️ PEXELS_API_KEY not configured — using local gradient clips (no key needed).")

    avatar = os.path.join(os.getcwd(), "assets", "avatar", "avatars.mp4")
    if not os.path.exists(avatar):
        # Not fatal: the composer simply skips avatar injection.
        print(f"⚠️ Avatar clip missing at {avatar} — continuing without avatar injection.")

    return problems


def build_output_name(prefix="short"):
    return f"{prefix}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.mp4"


def publish(video_path, metadata, args, script_text=""):
    """Send one rendered video to the selected YouTube uploader and log it."""
    url = None
    guard = {"ok": True, "reasons": [], "model": "not-run"}
    fact_severity = str(metadata.pop("_fact_severity", "") or "")
    source_url = str(metadata.pop("_source_url", "") or "")

    if fact_severity == "block":
        print("🛑 Fakt doğrulaması bloke etti — yayın iptal edildi.")
        activity.emit("pipeline", "error", "doğrulama",
                      "Fakt kontrolü uydurma/DESTEKlenmeyen iddia buldu; yayın iptal.",
                      source_url=source_url)
        return None

    # Doğru başlık bir sonraki --upload-existing çağrısında da kullanılsın.
    try:
        meta_sidecar = os.path.splitext(video_path)[0] + ".youtube.meta.json"
        with open(meta_sidecar, "w", encoding="utf-8") as f:
            json.dump(metadata, f, ensure_ascii=False, indent=2)
    except OSError:
        pass

    # Phase 3: safety check before anything goes public.
    try:
        from modules import creative

        guard = creative.guard_check(
            metadata['title'], metadata['description'],
            metadata.get('tags'), script_text,
        )
        status = "OK" if guard.get("ok") else "UYARI"
        print(f"   🛡️ Guard: {status} · {guard.get('model')}")
        for reason in guard.get("reasons", [])[:3]:
            print(f"      - {reason}")
        activity.emit("pipeline", "success" if guard.get("ok") else "warn", "güvenlik",
                      f"İçerik guardı: {status} · model {guard.get('model')}")
        if not guard.get("ok") and os.getenv("GUARD_BLOCK", "false").lower() in ("1", "true", "yes"):
            print("🛑 GUARD_BLOCK is set — upload cancelled.")
            activity.emit("pipeline", "warn", "yayın", "GUARD_BLOCK açık — yükleme iptal edildi.")
            return None
    except Exception as e:
        guard = {"ok": True, "model": "unavailable", "reasons": [str(e)[:120]]}
        print(f"   ⚠️ Guard skipped: {e}")

    try:
        if resolve_upload_method(args) == "browser":
            from modules.browser_uploader import FirefoxBrowserUploader

            url = FirefoxBrowserUploader(privacy=args.privacy).upload(
                video_path,
                title=metadata['title'],
                description=metadata['description'],
                tags=metadata.get('tags'),
                language=getattr(args, 'lang', 'en'),
            )
        else:
            from modules.publisher import YouTubeUploader

            url = YouTubeUploader().upload(
                video_path,
                title=metadata['title'],
                description=metadata['description'],
                tags=metadata.get('tags'),
                privacy_status=args.privacy,
                language=getattr(args, 'lang', 'en'),
            )
        if url:
            print(f"🔗 Live at: {url}")
            activity.emit("pipeline", "success", "yayın",
                          f"YouTube yüklemesi tamamlandı ({args.privacy}) · {url}")
    except Exception as e:
        # A failed upload must never discard the rendered video.
        print(f"❌ Upload Error: {e}")
        activity.emit("pipeline", "error", "yayın", f"YouTube yükleme hatası: {e}")

    # Confirm the video is really reachable (Studio sometimes leaves a draft).
    verified = False
    verify_info = {}
    status = "failed"
    if url:
        if args.privacy in ("public", "unlisted"):
            # Firefox yükleyicisi açık oturumla Studio'da görünürlüğü okuduysa
            # oEmbed (sık 403 döner) yerine o sonucu kullan.
            studio_check = None
            if resolve_upload_method(args) == "browser":
                sidecar = os.path.splitext(video_path)[0] + ".youtube.json"
                try:
                    with open(sidecar, "r", encoding="utf-8") as f:
                        studio_check = (json.load(f).get("visibility_check") or {})
                except (OSError, json.JSONDecodeError):
                    pass

            if studio_check and studio_check.get("ok"):
                verified = True
                verify_info = studio_check
                status = "published"
                print(f"   🔎 Studio görünürlük kontrolü: OK ({studio_check.get('state')})")
                activity.emit("pipeline", "success", "doğrulama",
                              f"Studio görünürlüğü doğrulandı: {studio_check.get('state')}")
            else:
                try:
                    from modules import upload_verify

                    verify_info = upload_verify.verify_public(url, metadata.get("title"))
                    verified = bool(verify_info.get("ok"))
                    status = "published" if verified else "unverified"
                    print(f"   🔎 Public check: {'OK' if verified else 'FAIL'} "
                          f"({verify_info.get('title') or verify_info.get('error', '')})")
                    activity.emit("pipeline", "success" if verified else "warn", "doğrulama",
                                  f"Herkese açık kontrol: {'OK' if verified else 'BAŞARISIZ'}"
                                  f" · {verify_info.get('title') or verify_info.get('error', '')}")
                except Exception as e:
                    verify_info = {"ok": False, "error": str(e)[:120]}
                    status = "unverified"
        else:
            # oEmbed cannot see private videos; trust the uploader's URL.
            status = "published"

    # Update the info pool even on failure, so the record shows what happened.
    try:
        from modules import intelligence

        records = intelligence.load_registry()
        name = os.path.basename(video_path)
        for record in records:
            if record.get("filename") == name:
                record["guard"] = guard
                record["upload"] = {
                    "method": resolve_upload_method(args),
                    "privacy": args.privacy,
                    "url": url,
                    "status": status,
                    "verified": verified,
                    "verification": verify_info,
                    "metadata": metadata,
                    "uploaded_at": datetime.now().isoformat(timespec="seconds"),
                }
                intelligence.save_registry(records)
                break
    except Exception as e:
        print(f"⚠️ Could not update upload record: {e}")
    return url if status == "published" else None


def upload_existing(args):
    """Upload one already-rendered file without regenerating it."""
    global CURRENT_RUN_ID
    run_id = run_log.start_run("upload", filename=args.upload_existing,
                               privacy=args.privacy)
    CURRENT_RUN_ID = run_id
    name = os.path.basename(args.upload_existing)
    path = os.path.join(os.getcwd(), "assets", "final", name)
    if not os.path.isfile(path):
        print(f"❌ Video not found: {path}")
        return 1

    # Tekrar yükleme koruması — test / gerçek / ajan fark etmeksizin.
    # Bilinen gerçek URL varsa video zaten YouTube'da demektir.
    from modules import upload_ledger

    hit = upload_ledger.find(path)
    if hit and hit.get("uploaded"):
        print(f"⏭️ Already uploaded ({hit['match']} · {hit.get('privacy') or '?'}) "
              "— tekrar yüklenmedi.")
        print(f"   🔗 {hit['url']}")
        activity.emit("pipeline", "info", "yayın",
                      f"Tekrar yükleme engellendi: {name} · {hit['url']}")
        run_log.stage(run_id, "yayın", "skip", url=hit["url"],
                      privacy=hit.get("privacy"), reason="already_uploaded")
        run_log.finish(run_id, "ok", output=name, publish=hit["url"],
                       skipped=True, reason="already_uploaded")
        return 0

    meta_path = os.path.splitext(path)[0] + ".youtube.meta.json"
    metadata = None
    script_data = None
    topic = ""
    if os.path.exists(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                metadata = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            print(f"⚠️ Could not read prepared metadata ({e}); regenerating.")

    if not metadata:
        stem = os.path.splitext(name)[0]
        topic = re.sub(r'^short_\d{8}_\d{6}_?', '', stem).replace('_', ' ').strip()
        script_data = None

        script_sidecar = os.path.splitext(path)[0] + ".script.json"
        if os.path.exists(script_sidecar):
            try:
                with open(script_sidecar, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                topic = saved.get("topic") or topic
                script_data = saved.get("script")
            except (json.JSONDecodeError, OSError):
                pass

        if not topic:
            topic = "A surprising science fact"
        print(f"📝 Preparing metadata for: {topic}")
        metadata = ContentBrain().generate_metadata(
            topic,
            script_data if script_data else [{'text': topic}],
            lang=getattr(args, 'lang', 'en'),
        )

    # Pre-fill a registry entry for older videos with no generation record.
    try:
        from modules import intelligence

        if not any(e.get("filename") == name for e in intelligence.load_registry()):
            intelligence.upsert_registry({
                "filename": name,
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "topic": topic,
                "language": getattr(args, 'lang', 'en'),
                "script": script_data or [{'text': topic}],
                "creative_direction": {"niche": "legacy video", "hook": "n/a", "storyline": "n/a"},
                "originality": {"ok": None, "note": "generated before the info pool existed"},
                "script_source": {"engine": "Google Gemini", "model": os.getenv("GEMINI_MODEL") or "gemini-3.5-flash"},
                "audio": {"engine": "edge-tts (online)", "voice": "unknown"},
                "assets": {"provider": "unknown", "api_used": None},
                "render": {"engine": "FFmpeg (H.264/AAC, 1080x1920)"},
                "upload": None,
            })
    except Exception:
        pass

    print(f"📤 Uploading existing video: {name}")
    narration = " ".join(s.get("text", "") for s in (script_data or []) if isinstance(s, dict))
    url = publish(path, metadata, args, script_text=narration)
    run_log.stage(run_id, "yayın", "ok" if url else "warn", url=url, privacy=args.privacy)
    run_log.finish(run_id, "ok" if url else "failed", output=name, publish=url)
    return 0 if url else 1


async def generate_one(args):
    """
    Runs the full pipeline once. Returns the final video path, or None on failure.
    """
    global CURRENT_RUN_ID
    lang = getattr(args, 'lang', 'pt-BR')
    default_voice = 'pt-BR-FranciscaNeural' if lang == 'pt-BR' else 'en-US-AvaNeural'
    voice = args.voice if args.voice != 'en-US-AvaNeural' else default_voice

    run_id = run_log.start_run(
        "generate", lang=lang, voice=voice, upload=bool(args.upload),
        topic=args.topic or "", runs=args.runs,
    )
    CURRENT_RUN_ID = run_id

    def fail(stage_name, message):
        activity.emit("pipeline", "error", stage_name, message)
        run_log.error(run_id, stage_name, message)
        run_log.finish(run_id, "failed")
        return None

    activity.emit("pipeline", "info", "başlatma",
                  f"Üretim başladı · {args.runs} video · dil {lang} · ses {voice} · run {run_id}",
                  run_id=run_id, upload=bool(args.upload))

    # Aynı/çok yakın konu daha önce üretilip YouTube'a yüklendiyse tekrar üretme.
    # (Otomatik konu seçici zaten registry'ye bakar; bu kontrol açık --topic içindir.)
    if getattr(args, "topic", None) and \
            (os.getenv("ALLOW_REPEAT_TOPIC") or "").lower() not in ("1", "true", "yes"):
        from modules import upload_ledger

        repeat = upload_ledger.topic_already_uploaded(args.topic)
        if repeat:
            message = (
                f"Konu daha önce üretilip yüklendi (benzerlik {repeat['similarity']:.2f}): "
                f"{repeat['topic']} · {repeat['url']} — tekrar üretilmedi."
            )
            print("⏭️ " + message)
            activity.emit("pipeline", "warn", "konu", message, run_id=run_id)
            run_log.stage(run_id, "konu", "skip", reason="repeat_topic",
                          similarity=repeat["similarity"], url=repeat["url"])
            run_log.finish(run_id, "ok", skipped=True, reason="repeat_topic")
            return None

    # 1. INTELLIGENCE + BRAIN: pick a fresh viral direction and script it
    from modules import intelligence

    brain = ContentBrain()
    direction = intelligence.select_creative_direction()
    refresh = intelligence.refresh_topics_from_firecrawl()

    # viralshorts'a özel aşama: trend sinyali (kaynak video İNDİRİLMEZ).
    try:
        from modules import trend_discovery

        trend = trend_discovery.discover()
        trend_titles = [c.get("title", "") for c in (trend.get("candidates") or [])[:5]]
    except Exception:
        trend_titles = []
    run_log.stage(run_id, "trend", "ok", signals=trend_titles)
    activity.emit("trend", "info", "sinyal",
                  f"Trend radarı: {len(trend_titles)} konu sinyali (kaynak indirilmedi)",
                  run_id=run_id, telegram=False)
    try:
        verification = None
        topic = ""
        for attempt in range(3):
            if attempt == 0:
                topic = args.topic or brain.get_trending_topic(direction)
            else:
                # Doğrulanmayan başlıktan sonra yeni bir yön dene.
                topic = brain.get_trending_topic(intelligence.select_creative_direction())
            if args.topic:
                print(f"🎯 Using provided topic: {topic}")
            activity.emit("pipeline", "info", "konu", f"Konu seçildi: {topic}", run_id=run_id)

            verification = fact_check.verify_topic(topic, direction.get("topic_seed", ""))
            if verification.get("infra_error"):
                # LLM erişimi yoksa 3 farklı konu denemek anlamsız — tek net hata.
                reason = verification.get("reason_tr", "LLM erişilemiyor")
                activity.emit("pipeline", "error", "doğrulama",
                              f"LLM erişimi yok — konu doğrulanamadı: {reason}",
                              run_id=run_id)
                return fail("konu", f"LLM erişilemiyor: {reason}")
            if verification.get("verified"):
                break
            activity.emit("pipeline", "warn", "konu",
                          f"Konu doğrulanamadı ({attempt + 1}/3): {verification.get('reason_tr', '')}",
                          run_id=run_id, telegram=False)
            if args.topic:
                break
        else:
            return fail("konu", f"Konu 3 denemede doğrulanamadı: {verification.get('reason_tr', '')}")
        if not verification.get("verified"):
            return fail("konu", f"Konu doğrulanamadı: {verification.get('reason_tr', '')}")

        activity.emit("pipeline", "success", "doğrulama",
                      f"Konu kaynakla doğrulandı: {verification.get('source_title', '')}",
                      run_id=run_id, source_url=verification.get("source_url"))
        run_log.stage(run_id, "konu", "ok", topic=topic[:120],
                      source_url=verification.get("source_url"),
                      confidence=verification.get("confidence", 0))
        source_map = verification.get("source_map")
        source_basis = (verification.get("source_text") or verification.get("brief")
                        or verification.get("fact") or "")
        if source_map:
            scene_facts = "\n".join(
                f"Sahne {s.get('id')}: {s.get('fact')}" for s in source_map.get("scenes", [])
            )
            source_basis = scene_facts + "\nYasaklı iddialar: " + ", ".join(
                source_map.get("forbidden") or []
            )
        script = brain.generate_script(topic, lang=lang, direction=direction,
                                       source_brief=source_basis, source_map=source_map)
    except Exception as e:
        print(f"❌ Brain Error: {e}")
        return fail("senaryo", f"Konu/senaryo hatası: {e}")

    if not script:
        print("❌ Script generation failed.")
        return fail("senaryo", "Senaryo üretilemedi.")

    similarity = (getattr(brain, "last_originality", {}) or {}).get("worst") or {}
    activity.emit("pipeline", "success", "senaryo",
                  f"Senaryo hazır: {len(script)} sahne · özgünlük {similarity.get('similarity', 0):.2f}",
                  run_id=run_id,
                  model=((getattr(brain, "last_creative", {}) or {}).get("judge") or {}).get("model"))
    run_log.stage(run_id, "senaryo", "ok", scenes=len(script),
                  originality=similarity.get("similarity", 0), script=script)

    fact_result = fact_check.verify_script(script, source_basis)
    for fact_retry in range(2):
        if fact_result.get("severity") != "block":
            break
        activity.emit("pipeline", "warn", "senaryo",
                      f"Fakt kontrolü reddetti ({fact_retry + 1}/3): "
                      f"{', '.join(fact_result.get('unsupported') or [])[:160]}",
                      run_id=run_id, telegram=False)
        script = brain.generate_script(topic, lang=lang, direction=direction,
                                       source_brief=source_basis, source_map=source_map)
        if not script:
            return fail("senaryo", "Yeniden senaryo üretilemedi.")
        fact_result = fact_check.verify_script(script, source_basis)
    if fact_result.get("severity") == "block":
        # Başlıktaki uydurma iddia (ör. kaynakta olmayan "4000 mil") yüzünden
        # aynı konuyla 3 kez denendi ve hepsi reddedildi. Konuyu doğrulanmış
        # olguya göre yeniden yazıp bir kez daha dene — üretimi çöpe atma.
        verified_fact = str(verification.get("fact") or "").strip()
        if verified_fact and not getattr(args, "topic", None):
            activity.emit("pipeline", "warn", "konu",
                          "Başlıktaki iddia kaynakta yok; konu doğrulanmış olguya göre "
                          "yeniden yazılıyor.", run_id=run_id, telegram=False)
            try:
                topic_report, _ = __import__("modules.llm", fromlist=["ask_json"]).ask_json(
                    task="metadata",
                    prompt=(
                        "Rewrite this video topic title using ONLY the verified fact below. "
                        "Remove any number, distance, date, cause or comparison that is NOT "
                        "in the verified fact. Keep it under 90 characters, specific and real.\n"
                        f"Original title: {topic}\nVerified fact: {verified_fact[:600]}\n"
                        'Return ONLY JSON: {"title": "..."}'
                    ),
                    temperature=0.2,
                )
                fixed_title = str(topic_report.get("title") or "").strip()[:120]
                if fixed_title:
                    topic = fixed_title
                    script = brain.generate_script(topic, lang=lang, direction=direction,
                                                   source_brief=source_basis,
                                                   source_map=source_map)
                    if script:
                        fact_result = fact_check.verify_script(script, source_basis)
            except Exception as e:
                activity.emit("pipeline", "warn", "konu",
                              f"Konu yeniden yazılamadı: {str(e)[:100]}",
                              run_id=run_id, telegram=False)

    if fact_result.get("severity") == "block":
        return fail("senaryo",
                    f"Senaryo 3 denemede doğrulanamadı: {fact_result.get('reason_tr', '')} "
                    f"· {', '.join(fact_result.get('unsupported') or [])[:180]}")
    activity.emit("pipeline", "success", "doğrulama",
                  f"Senaryo fakt kontrolünden geçti ({fact_result.get('model', 'llm')})",
                  run_id=run_id)
    run_log.stage(run_id, "fakt_kontrol", "ok", severity=fact_result.get("severity"))

    # 2. AUDIO: Generate Voice
    audio_engine = AudioEngine(voice=voice)
    try:
        script = await audio_engine.process_script(script)
    except Exception as e:
        print(f"❌ Audio Error: {e}")
        return fail("ses", f"Seslendirme hatası: {e}")

    if not script:
        print("❌ No scene produced audio.")
        return fail("ses", "Hiçbir sahne için ses üretilmedi.")

    activity.emit("pipeline", "success", "ses", f"Seslendirme hazır · {voice}", run_id=run_id)
    run_log.stage(run_id, "ses", "ok", voice=voice, scenes=len(script), script=script)

    # 2b. SES QA (STT) — varsayılan log-only; AUDIO_QA_BLOCK=true ise engeller.
    try:
        audio_qa_result = audio_qa.check_script(script, run_id=run_id)
    except Exception as exc:
        audio_qa_result = {"enabled": False, "reason": str(exc)[:120]}
    if audio_qa_result.get("enabled"):
        severity = audio_qa_result.get("severity", "ok")
        stage_status = ("fail" if severity == "block" else
                        "warn" if severity == "warn" else "ok")
        run_log.stage(run_id, "ses_qa", stage_status,
                      scenes=audio_qa_result.get("scenes"),
                      mismatch=audio_qa_result.get("mismatch"),
                      unavailable=audio_qa_result.get("unavailable"))
        if audio_qa_result.get("blocking"):
            return fail("ses_qa",
                        f"Ses QA uyuşmazlığı engelledi: "
                        f"{audio_qa_result.get('mismatch')} sahne "
                        f"(ort. benzerlik {audio_qa_result.get('avg_similarity')})")

    # 3. ASSETS: Get Stock Video (görsel stili prompt'a geçilir)
    visual_style = direction.get("style") if direction else None
    asset_manager = AssetManager(style=visual_style)
    assets_map = asset_manager.get_videos(script)
    activity.emit("pipeline", "success", "görseller",
                  f"Görseller hazır · {len(assets_map)} sahne · kaynak {asset_manager.provider}",
                  run_id=run_id)
    run_log.stage(run_id, "görseller", "ok", provider=asset_manager.provider,
                  scenes=len(assets_map), manifest=asset_manager.last_manifest)

    # 4. COMPOSER: Merge Video + Audio (görsel stil kategoriye göre seçilir)
    composer = Composer(style=visual_style)

    final_scene_paths = composer.render_all_scenes(script, assets_map)
    activity.emit("pipeline", "info", "montaj",
                  f"Sahneler render edildi · {len(final_scene_paths)}/{len(script)}",
                  run_id=run_id)
    run_log.stage(run_id, "montaj", "ok", scenes=len(final_scene_paths))

    # 5. STITCH WITH TRANSITIONS
    if not final_scene_paths:
        print("❌ Failed to generate any scenes.")
        return fail("montaj", "Hiçbir sahne render edilemedi.")

    output_name = args.output if (args.output and args.runs == 1) else build_output_name()
    final_path = composer.concatenate_with_transitions(final_scene_paths, output_name)
    if final_path:
        activity.emit("pipeline", "success", "render",
                      f"Video hazır: {os.path.basename(final_path)}", run_id=run_id)
        run_log.stage(run_id, "render", "ok", output=os.path.basename(final_path))
        # Opsiyonel: biten klibi Telegram'a da gönder (kapalıysa hiçbir şey yapmaz).
        try:
            from modules import telegram

            telegram.send_video(final_path, f"🎬 {topic}\n{os.path.basename(final_path)}")
        except Exception:
            pass
    else:
        fail("render", "Son video birleştirilemedi.")

    # 6. RECORD: full provenance of this render in the shared info pool
    metadata = None
    if final_path:
        record = {
            "filename": os.path.basename(final_path),
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "pipeline": {
                "name": "viralshorts",
                "mode": "A",  # trend sinyali -> orijinal üretim, kaynak klibi yok
                "format": "long-short",
                "target_scenes": format_spec.SCENES,
                "target_seconds": format_spec.target_seconds(),
                "trend_signals": trend_titles,
            },
            "topic": topic,
            "language": lang,
            "script": script,
            "creative_direction": intelligence.direction_summary(direction),
            "originality": getattr(brain, "last_originality", {}),
            "creative": getattr(brain, "last_creative", None),
            "script_source": {
                "engine": "freellmapi",
                "model": __import__("modules.brain", fromlist=["LAST_ENGINE"]).LAST_ENGINE.split(":", 1)[-1],
                "model_profile": __import__("modules.brain", fromlist=["LAST_ENGINE"]).LAST_ENGINE,
                "playbook_version": "1.0",
                "firecrawl_refresh": refresh,
            },
            "audio": audio_engine.last_report,
            "audio_qa": audio_qa_result,
            "assets": {
                "provider": asset_manager.provider,
                "api_used": asset_manager.provider in ("pexels", "pixabay", "coverr"),
                "comfyui": asset_manager.comfy.config_summary() if asset_manager.comfy else None,
                "scenes": asset_manager.last_manifest,
            },
            "render": {
                "engine": "FFmpeg (H.264/AAC, 1080x1920)",
                "details": composer.last_report,
            },
            "fact_check": {
                "source_url": verification.get("source_url"),
                "source_title": verification.get("source_title"),
                "confidence": verification.get("confidence"),
                "severity": fact_result.get("severity"),
                "unsupported": fact_result.get("unsupported"),
                "source_map": source_map,
            },
            "upload": None,
        }

        script_sidecar = os.path.splitext(final_path)[0] + ".script.json"
        try:
            with open(script_sidecar, "w", encoding="utf-8") as f:
                json.dump({"topic": topic, "script": script,
                           "creative_direction": record["creative_direction"]},
                          f, ensure_ascii=False, indent=2)
        except OSError:
            pass

        intelligence.upsert_registry(record)
        print("📚 Registered in assets/final/video_registry.json")
        activity.emit("pipeline", "info", "kayıt",
                      f"Bilgi havuzuna kaydedildi: {os.path.basename(final_path)}",
                      run_id=run_id)
        run_log.stage(run_id, "kayıt", "ok", filename=os.path.basename(final_path))

    # 7. PUBLISH (optional)
    publish_result = None
    if final_path and args.upload:
        metadata = brain.generate_metadata(topic, script, lang=lang)
        metadata["_fact_severity"] = fact_result.get("severity")
        metadata["_source_url"] = verification.get("source_url")
        narration = " ".join(s.get('text', '') for s in script if isinstance(s, dict))
        publish_result = publish(final_path, metadata, args, script_text=narration)
        run_log.stage(run_id, "yayın", "ok" if publish_result else "warn",
                      url=publish_result, privacy=args.privacy)

    if final_path:
        run_log.finish(run_id, "ok", output=os.path.basename(final_path),
                       publish=publish_result)
    if final_path and not args.keep_cache:
        clean_cache()

    return final_path


def resume_run(args):
    """Başarısız bir run'ı önbellekteki ses/görselle render'dan devam ettirir."""
    global CURRENT_RUN_ID
    run_id = str(args.resume)
    record = run_log.find(run_id)
    if not record:
        print(f"❌ Run bulunamadı: {run_id}")
        return 1

    stages = record.get("stages") or {}
    script = ((stages.get("ses") or {}).get("script")
              or (stages.get("senaryo") or {}).get("script"))
    manifest = (stages.get("görseller") or {}).get("manifest") or []
    if not script or not manifest:
        msg = ("Resume için önbellek yok — bu run kurtarılamaz, "
               "yeni konu scheduler'a bırakıldı.")
        print("❌ " + msg)
        run_log.error(run_id, "resume", msg)
        return 1

    pairs = []
    for item in manifest:
        clip_a = os.path.join(os.getcwd(), "assets", "video_clips", str(item.get("clip_a") or ""))
        clip_b = os.path.join(os.getcwd(), "assets", "video_clips", str(item.get("clip_b") or ""))
        if not (os.path.isfile(clip_a) and os.path.isfile(clip_b)):
            msg = (f"Klip önbelleği eksik ({os.path.basename(clip_a)}) — "
                   "geçici dosyalar temizlenmiş, yeni konu scheduler'a bırakıldı.")
            print("❌ " + msg)
            run_log.error(run_id, "resume", msg)
            return 1
        pairs.append((clip_a, clip_b))

    CURRENT_RUN_ID = run_id
    print(f"🔁 Resume: {run_id} · {len(pairs)} sahne")
    prior_render = (stages.get("render") or {}).get("details") or {}
    from modules import intelligence as _intel

    _style_id = prior_render.get("style")
    _style_data = (_intel.load_video_styles().get("styles") or {}).get(_style_id) if _style_id else None
    composer = Composer(style=_style_data)
    rendered = composer.render_all_scenes(script, pairs)
    if len(rendered) != len(pairs):
        run_log.error(run_id, "resume", "Sahne render başarısız")
        return 1

    output_name = build_output_name()
    # Aynı run'ın geçişlerini kullan — resume deterministik olsun.
    fixed_transitions = prior_render.get("transitions") or None
    final_path = composer.concatenate_with_transitions(
        rendered, output_name, fixed_transitions=fixed_transitions
    )
    if not final_path:
        run_log.error(run_id, "resume", "Birleştirme başarısız")
        return 1

    from modules import intelligence

    intelligence.upsert_registry({
        "filename": os.path.basename(final_path),
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "topic": (record.get("meta") or {}).get("topic") or "Resume",
        "language": (record.get("meta") or {}).get("lang", "en"),
        "script": script,
        "creative_direction": {"niche": "resume", "hook": "n/a", "storyline": "n/a"},
        "script_source": {"engine": "freellmapi", "model": "resume"},
        "audio": {"engine": "edge-tts (cached)"},
        "assets": {"provider": "cache", "scenes": manifest},
        "render": {"engine": "FFmpeg (H.264/AAC, 1080x1920)", "details": composer.last_report},
        "upload": None,
    })

    publish_result = None
    if getattr(args, "upload", False):
        metadata = ContentBrain().generate_metadata(
            (record.get("meta") or {}).get("topic") or "Resume", script,
            lang=(record.get("meta") or {}).get("lang", "en"),
        )
        publish_result = publish(final_path, metadata, args,
                                 script_text=" ".join(
                                     s.get("text", "") for s in script if isinstance(s, dict)
                                 ))
    run_log.stage(run_id, "resume", "ok", output=os.path.basename(final_path))
    run_log.finish(run_id, "ok", output=os.path.basename(final_path),
                   publish=publish_result, healed=True)
    print(f"✅ Resume tamamlandı: {final_path}")
    return 0


async def main_async(args):
    if getattr(args, "llm_profile", "auto") in ("quality", "fast"):
        os.environ["LLM_PROFILE"] = args.llm_profile

    if args.check:
        problems = preflight(args)
        for problem in problems:
            print(f"❌ {problem}")
        if problems:
            return 1
        print("✅ Preflight passed — ready to run.")
        return 0

    problems = preflight(args)
    if problems:
        for problem in problems:
            print(f"❌ {problem}")
        return 1

    if getattr(args, 'upload_existing', None):
        return upload_existing(args)

    if getattr(args, 'resume', None):
        return resume_run(args)

    produced = []
    for run_index in range(args.runs):
        if args.runs > 1:
            print(f"\n===== RUN {run_index + 1}/{args.runs} =====")
        print("🚀 STARTING AUTOMATION...")

        try:
            final_path = await generate_one(args)
        except Exception as e:
            print(f"❌ Unexpected failure: {e}")
            message = f"{type(e).__name__}: {str(e)[:300]}"
            activity.emit("pipeline", "error", "beklenmeyen", message,
                          run_id=CURRENT_RUN_ID)
            if CURRENT_RUN_ID:
                run_log.error(CURRENT_RUN_ID, "beklenmeyen", message)
                run_log.finish(CURRENT_RUN_ID, "failed")
            final_path = None

        if final_path:
            produced.append(final_path)
        elif args.fail_fast:
            print("🛑 Stopping: --fail-fast is set.")
            break

    print(f"\n📦 Produced {len(produced)}/{args.runs} video(s).")
    for path in produced:
        print(f"   • {path}")

    # Non-zero exit tells cron/CI the run needs attention.
    return 0 if len(produced) == args.runs else 1


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="AutoShorts AI — generate faceless YouTube Shorts end-to-end."
    )
    parser.add_argument("--topic", help="Skip the AI topic picker and use this topic.")
    parser.add_argument("--runs", type=int, default=1, help="How many videos to generate (default: 1).")
    parser.add_argument("--lang", choices=["pt-BR", "en"], default="en", help="Language for voiceover and script (default: en).")
    parser.add_argument("--voice", default="en-US-AvaNeural", help="edge-tts voice.")
    parser.add_argument("--output", help="Output filename for a single run (default: timestamped).")
    parser.add_argument("--resume", metavar="RUN_ID",
                        help="Resume a failed run from cached audio/video.")
    parser.add_argument("--keep-cache", action="store_true", help="Keep intermediate audio/video files.")
    parser.add_argument("--fail-fast", action="store_true", help="Stop the batch on the first failed run.")
    parser.add_argument("--check", action="store_true", help="Run preflight checks and exit.")
    parser.add_argument("--upload", action="store_true", help="Upload each finished video to YouTube.")
    parser.add_argument(
        "--upload-existing", metavar="FILENAME",
        help="Upload an existing file from assets/final without regenerating it.",
    )
    parser.add_argument(
        "--upload-method", choices=("auto", "api", "browser"), default="auto",
        help="auto uses the isolated bot profile if present, otherwise the YouTube API.",
    )
    parser.add_argument(
        "--llm-profile", choices=("auto", "quality", "fast"), default="auto",
        help="Model profile: quality (fusion/reasoning), fast (lite), or auto.",
    )
    parser.add_argument("--privacy", choices=("private", "unlisted", "public"), default="private",
                        help="Privacy status for uploads (default: private).")

    args = parser.parse_args(argv)
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    return args


if __name__ == "__main__":
    sys.exit(asyncio.run(main_async(parse_args())))
