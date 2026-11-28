import os
import random
import re
import math
import struct
import wave
import ffmpeg

from modules import quiet

quiet.patch_ffmpeg()

class Composer:

    def __init__(self, style=None):
        self.style = style or {}
        self.temp_dir = os.path.join(os.getcwd(), "assets", "temp")
        self.final_dir = os.path.join(os.getcwd(), "assets", "final")
        self.avatar_path = os.path.join(os.getcwd(), "assets", "avatar", "avatars.mp4")
        
        os.makedirs(self.temp_dir, exist_ok=True)
        os.makedirs(self.final_dir, exist_ok=True)
        self.transitions = ['fade', 'diagbr', 'diagtl']
        self.last_report = {
            "captions": True,
            "caption_engine": "ASS/ffmpeg (scene-timed)",
            "hook_text": True,
            "keyword_labels": True,
            "ambient_bgm": True,
            "transitions": [],
            "avatar_scenes": [],
            # Deterministik render kaydı: aynı girdi → aynı frame → aynı çıktı.
            # (Fikir: HyperFrames/HeyGen, Apache-2.0; kod kopyalanmadı.)
            "fps": 30,
            "timeline": [],
            "style": self.style.get("name") or "default",
        }

    @staticmethod
    def _ass_time(seconds):
        """Seconds -> ASS timestamp H:MM:SS.cc."""
        seconds = max(0.0, float(seconds))
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        secs = seconds % 60
        return f"{hours}:{minutes:02d}:{secs:05.2f}"

    def _build_caption_file(self, scene, total_duration):
        """
        Builds an ASS subtitle file from the scene narration. Timing is spread
        over the scene duration proportionally to each phrase's length, so the
        captions stay in sync with the edge-tts voiceover without Whisper.
        """
        scene_id = scene['id']
        text = str(scene.get('text', '')).strip()
        if not text:
            return None

        words = text.split()
        phrases = []
        current = []
        for word in words:
            current.append(word)
            if len(current) >= 6 or word.endswith(('.', '!', '?', ',', ';', ':')):
                phrases.append(' '.join(current))
                current = []
        if current:
            phrases.append(' '.join(current))

        weights = [max(1, len(p)) for p in phrases]
        total_weight = sum(weights)
        # Keep captions away from scene boundaries: the composer crossfades the
        # last 0.5s of a scene with the next one, which would otherwise show two
        # captions stacked on top of each other for half a second.
        usable_start = 0.15
        usable_end = max(usable_start + 0.5, total_duration - 0.6)
        span = usable_end - usable_start
        events = []
        cursor = 0.0
        for phrase, weight in zip(phrases, weights):
            start = usable_start + span * cursor / total_weight
            cursor += weight
            end = usable_start + span * cursor / total_weight
            clean = phrase.replace('{', '').replace('}', '').replace(',', ' ')
            events.append(
                f"Dialogue: 0,{self._ass_time(start)},{self._ass_time(end)},"
                f"Default,,0,0,0,,{clean}"
            )

        # Keyword labels in the middle of the frame. Each half of the scene
        # shows the visual search term used for that half of the A/B split,
        # so abstract gradient clips still carry concrete, topical meaning.
        visual_1 = str(scene.get('visual_1') or '').strip()
        visual_2 = str(scene.get('visual_2') or visual_1).strip()

        def clean_keyword(value):
            value = value.replace('{', '').replace('}', '').replace(',', ' ')
            return ' '.join(value.split()[:6]).upper()

        if visual_1:
            events.append(
                f"Dialogue: 1,{self._ass_time(0.2)},{self._ass_time(total_duration / 2)},"
                f"Keyword,,0,0,0,,{clean_keyword(visual_1)}"
            )
        if visual_2 and visual_2 != visual_1:
            events.append(
                f"Dialogue: 1,{self._ass_time(total_duration / 2)},"
                f"{self._ass_time(max(total_duration / 2, total_duration - 0.6))},"
                f"Keyword,,0,0,0,,{clean_keyword(visual_2)}"
            )

        # Hook: first complete sentence at the top of the opening scene.
        if scene_id == 1:
            first_sentence = re.split(r'[.!?]', text)[0].strip()
            hook_words = first_sentence.split()[:10]
            hook = ' '.join(hook_words).upper().replace('{', '').replace('}', '').replace(',', ' ')
            if len(first_sentence.split()) > 10:
                hook += '...'
            events.append(
                f"Dialogue: 1,{self._ass_time(0.15)},{self._ass_time(2.4)},"
                f"Hook,,0,0,0,,{hook}"
            )

        ass_path = os.path.join(self.temp_dir, f"caption_scene_{scene_id}.ass")
        ass_content = (
            "[Script Info]\n"
            "ScriptType: v4.00+\n"
            "PlayResX: 1080\n"
            "PlayResY: 1920\n"
            "\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, "
            "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, "
            "Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
            "MarginR, MarginV, Encoding\n"
            f"Style: Default,{self.style.get('default_font', 'Arial')},"
            f"{self.style.get('default_size', 64)},{self.style.get('default_color', '&H00FFFFFF')},"
            f"{self.style.get('outline', '&H00000000')},&H90000000,-1,0,0,0,"
            "100,100,0,0,3,4,2,2,70,70,150,1\n"
            f"Style: Hook,{self.style.get('hook_font', 'Arial')},"
            f"{self.style.get('hook_size', 76)},{self.style.get('hook_color', '&H0000FFFF')},"
            f"{self.style.get('outline', '&H00000000')},{self.style.get('hook_box', '&H90000000')},-1,0,0,0,"
            f"100,100,0,0,3,{self.style.get('hook_outline', 5)},{self.style.get('shadow', 2)},8,70,70,140,1\n"
            f"Style: Keyword,{self.style.get('default_font', 'Arial')},58,"
            f"{self.style.get('keyword_color', '&H00E8FFFF')},{self.style.get('outline', '&H00000000')},"
            "&H70000000,-1,0,0,0,"
            "100,100,0,0,3,3,1,5,90,90,0,1\n"
            "\n"
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            + "\n".join(events) + "\n"
        )
        with open(ass_path, "w", encoding="utf-8") as f:
            f.write(ass_content)
        return ass_path

    def _generate_bgm(self, duration):
        """
        Creates a soft ambient pad (24 kHz mono WAV) with a slow tremolo and
        gentle fades. Kept quiet on purpose so narration always stays clear.
        """
        bgm_path = os.path.join(self.temp_dir, "ambient_bgm.wav")

        sample_rate = 24000
        frame_count = int(sample_rate * duration)
        freqs = (110.0, 164.81, 220.0, 277.18)

        with wave.open(bgm_path, 'wb') as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(sample_rate)
            chunk = []
            for i in range(frame_count):
                t = i / sample_rate
                # Slow breathing tremolo plus fade in/out at the edges.
                tremolo = 0.65 + 0.35 * math.sin(2 * math.pi * 0.12 * t)
                fade = min(1.0, t / 1.5, (duration - t) / 1.5)
                fade = max(0.0, fade)
                sample = 0.0
                for f in freqs:
                    sample += math.sin(2 * math.pi * f * t) / len(freqs)
                sample *= 0.055 * tremolo * fade
                chunk.append(struct.pack('<h', int(sample * 32767)))
                if len(chunk) >= 24000:
                    wav.writeframes(b''.join(chunk))
                    chunk = []
            if chunk:
                wav.writeframes(b''.join(chunk))
        return bgm_path

    def get_duration(self, filepath):
        try:
            probe = ffmpeg.probe(filepath)
            return float(probe['format']['duration'])
        except:
            return 0.0

    def process_scene(self, scene, video_pair, is_avatar=False):
        """
        Combines Audio with Visuals.
        - If Avatar: Loop single video + CROP LOGO.
        - If Stock: Split duration 50/50 between Video A and Video B.
        """
        scene_id = scene['id']
        audio_path = scene['audio_path']
        total_duration = scene['duration']
        output_path = os.path.join(self.temp_dir, f"scene_{scene_id}.mp4")

        try:
            input_audio = ffmpeg.input(audio_path)

            if is_avatar:
                # --- AVATAR MODE (Single Loop + CROP) ---
                print(f"   ⚙️ Processing Scene {scene_id}: 🤖 Avatar Mode (Cropped)")
                
                video_stream = (
                    ffmpeg.input(video_pair[0], stream_loop=-1)
                    .trim(duration=total_duration + 0.5)
                    .setpts('PTS-STARTPTS')
                    
                    # ---------------------------------------------------------
                    # ✂️ LOGO REMOVAL CROP
                    # ---------------------------------------------------------
                    # Current setting: Removes 150px from BOTTOM.
                    .filter('crop', 'iw', 'ih-150', 0, 0) 
                    
                    # ---------------------------------------------------------
                    # 📏 RESIZE & CENTER
                    # ---------------------------------------------------------
                    .filter('scale', 1080, 1920, force_original_aspect_ratio='increase')
                    .filter('crop', 1080, 1920)
                    .filter('setsar', '1')
                    .filter('fps', fps=30, round='up')
                )
            else:
                # --- DUAL VIDEO MODE (50/50 Split) ---
                print(f"   ⚙️ Processing Scene {scene_id}: 🎞️ A/B Split Mode")
                path_a, path_b = video_pair
                
                duration_a = total_duration / 2
                duration_b = (total_duration / 2) + 0.5 

                # force_original_aspect_ratio='increase' fills the 9:16 frame and
                # lets the crop trim the overflow; a bare scale would squash any
                # clip Pexels returns in a different aspect ratio.
                stream_a = (
                    ffmpeg.input(path_a, stream_loop=-1)
                    .trim(duration=duration_a)
                    .setpts('PTS-STARTPTS')
                    .filter('scale', 1080, 1920, force_original_aspect_ratio='increase')
                    .filter('crop', 1080, 1920)
                    .filter('setsar', '1')
                    .filter('fps', fps=30, round='up')
                )

                stream_b = (
                    ffmpeg.input(path_b, stream_loop=-1)
                    .trim(duration=duration_b)
                    .setpts('PTS-STARTPTS')
                    .filter('scale', 1080, 1920, force_original_aspect_ratio='increase')
                    .filter('crop', 1080, 1920)
                    .filter('setsar', '1')
                    .filter('fps', fps=30, round='up')
                )

                video_stream = ffmpeg.concat(stream_a, stream_b, v=1, a=0)

            # Burn in captions + the opening hook.
            caption_file = self._build_caption_file(scene, total_duration)
            if caption_file:
                subtitle_path = caption_file.replace('\\', '/')
                video_stream = video_stream.filter('subtitles', filename=subtitle_path)
                print(f"   💬 Captions added for scene {scene_id}")

            # Combine Video + Audio
            runner = ffmpeg.output(
                video_stream, 
                input_audio, 
                output_path, 
                vcodec='libx264', 
                acodec='aac', 
                pix_fmt='yuv420p',
                shortest=None
            )
            
            runner.run(overwrite_output=True, quiet=True)
            return output_path

        except ffmpeg.Error as e:
            print(f"❌ Render Fail Scene {scene_id}: {e.stderr.decode('utf8') if e.stderr else str(e)}")
            return None

    def render_all_scenes(self, script_data, video_pairs):
        """
        Iterates script, handles Avatar injection logic (TWICE), and renders individual scenes.
        """
        rendered_paths = []
        
        # 1. Randomly pick TWO distinct middle scenes for the Avatar
        # We pick from range [1, len-2] to avoid the Hook (0) and Outro (last)
        avatar_indices = []
        
        # Only inject if we have enough scenes (need at least 4 scenes to safely pick 2 middle ones)
        if len(script_data) >= 4 and os.path.exists(self.avatar_path):
            valid_range = list(range(1, len(script_data) - 1)) # All valid middle indices
            
            # Pick 2 unique indices if possible, otherwise just 1
            count_to_pick = 2 if len(valid_range) >= 2 else 1
            avatar_indices = random.sample(valid_range, count_to_pick)
            
            # Sort them just for cleaner logging
            avatar_indices.sort()
            human_readable_indices = [i + 1 for i in avatar_indices]
            self.last_report["avatar_scenes"] = human_readable_indices
            print(f"🎲 Avatar set for Scenes: {human_readable_indices}")

        # 2. Render Loop
        for i, scene in enumerate(script_data):
            current_pair = video_pairs[i] if i < len(video_pairs) else None
            is_avatar = False

            # Injection Logic: Check if current index is in our chosen list
            if i in avatar_indices:
                current_pair = (self.avatar_path, None)
                is_avatar = True
            elif current_pair is None:
                # Bir sahne için stok çifti üretilemediyse sessizce ATLAMA —
                # 5 sahne yerine 4'ü montajlamak hikâyeyi koparıyor.
                # Son çifti tekrar kullan (görsel tekrarı, ama sahne kaybolmaz).
                if rendered and video_pairs:
                    current_pair = video_pairs[-1]
                    print(f"   ♻️ Sahne {i + 1}: stok çifti yok, önceki klip tekrar kullanıldı.")
                else:
                    continue

            output_path = self.process_scene(scene, current_pair, is_avatar)
            if output_path:
                rendered_paths.append(output_path)
        
        return rendered_paths

    def concatenate_with_transitions(self, video_paths, output_filename="final_short.mp4",
                                     fixed_transitions=None):
        """
        Stitches rendered scenes together.
        INCLUDES FIXES FOR: Windows 0x80004005 Error & Playback Issues.
        """
        print("🎬 Stitching final video...")
        output_path = os.path.join(self.final_dir, output_filename)
        
        if os.path.exists(output_path):
            try:
                os.remove(output_path)
            except:
                print("⚠️ Warning: Could not delete old file. It might be open in a player.")

        if not video_paths:
            return None

        input1 = ffmpeg.input(video_paths[0])
        v_stream = input1.video
        a_stream = input1.audio
        
        fps = int(self.last_report.get("fps") or 30)
        trans_dur = 0.5

        # Deterministik timeline: her sahnenin kesin frame aralığı.
        # xfade geçişi nedeniyle komşu sahneler trans_dur kadar örtüşür;
        # dolayısıyla sahne i'nin başlangıcı = önceki toplam - trans_dur.
        def _frame(value):
            return int(round(value * fps))

        durations = [self.get_duration(p) for p in video_paths]
        cursor = 0.0
        timeline = []
        for i, dur in enumerate(durations):
            start = 0.0 if i == 0 else cursor - trans_dur
            timeline.append({
                "scene": i + 1,
                "filename": os.path.basename(video_paths[i]),
                "start_sec": round(start, 3),
                "duration_sec": round(dur, 3),
                "start_frame": _frame(start),
                "frame_count": _frame(dur),
            })
            cursor = (cursor + dur) if i == 0 else (start + dur)
        self.last_report["timeline"] = timeline

        current_dur = durations[0]
        print(f"   📐 Timeline: {len(timeline)} sahne · {_frame(current_dur)} frame @ {fps}fps")

        for i in range(1, len(video_paths)):
            next_clip = ffmpeg.input(video_paths[i])
            next_dur = durations[i]

            offset = current_dur - trans_dur

            # Resume sırasında aynı geçişleri kullan (deterministik render).
            if fixed_transitions and i - 1 < len(fixed_transitions):
                effect = fixed_transitions[i - 1]
            else:
                effect = random.choice(self.transitions)
            self.last_report["transitions"].append(effect)
            print(f"   ✨ Transition {i}: '{effect}' at {offset:.2f}s")

            v_stream = ffmpeg.filter(
                [v_stream, next_clip.video], 
                'xfade', 
                transition=effect, 
                duration=trans_dur, 
                offset=offset
            )
            
            a_stream = ffmpeg.filter(
                [a_stream, next_clip.audio], 
                'acrossfade', 
                d=trans_dur
            )
            
            current_dur = (current_dur + next_dur) - trans_dur

        # Mix a quiet ambient pad under the narration.
        bgm_path = self._generate_bgm(current_dur)
        bgm_stream = ffmpeg.input(bgm_path).audio
        a_stream = ffmpeg.filter(
            [a_stream, bgm_stream],
            'amix',
            inputs=2,
            duration='first',
            normalize=0,
        )
        print("🎵 Ambient BGM mixed in (low volume)")

        try:
            runner = ffmpeg.output(
                v_stream, 
                a_stream, 
                output_path, 
                vcodec='libx264',   # Standard H.264 video
                acodec='aac',       # Standard AAC audio
                pix_fmt='yuv420p',  # 🔥 FIX 1: Windows compatibility
                movflags='faststart', # 🔥 FIX 2: Corruption fix
                preset='medium' 
            )
            
            runner.run(overwrite_output=True, quiet=False)
            
            print(f"✅ FINAL VIDEO SAVED: {output_path}")
            return output_path

        except ffmpeg.Error as e:
            error_log = e.stderr.decode('utf8') if e.stderr else str(e)
            print(f"❌ Stitching Error: {error_log}")
            return None