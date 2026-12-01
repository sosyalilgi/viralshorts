import json
import random
import re

from modules import format_spec, llm

# Last model actually used, written into the info pool by main.py.
LAST_ENGINE = "freellmapi:unknown"


def _generate(prompt, task="script", json_mode=False):
    """
    All generation goes through the FreeLLMAPI orchestrator. It picks a model
    by task capability, retries with other models on failure, and logs usage.
    """
    global LAST_ENGINE
    response = llm.ask(task=task, prompt=prompt, json_mode=json_mode)
    LAST_ENGINE = f"freellmapi:{response.model}"
    note = " (after fallback)" if len(response.attempts) > 1 else ""
    print(f"   🧠 {task}: {response.model}{note}")
    return response

class ContentBrain:
    def get_trending_topic(self, direction=None, max_attempts=3):
        """Pick a fresh topic; reject titles close to recently produced videos."""
        from modules import intelligence

        if direction is None:
            direction = intelligence.select_creative_direction()

        recent_topics = [
            (row.get("topic") or "").strip()
            for row in intelligence.load_registry()[:20]
            if (row.get("topic") or "").strip()
        ]
        avoid_block = ""
        if recent_topics:
            avoid_block = (
                "\n\nTOPICS ALREADY PRODUCED — do NOT repeat, reword or make a near-duplicate:\n"
                + "\n".join(f"- {t}" for t in recent_topics)
            )

        topic = ""
        for attempt in range(max_attempts):
            retry = ""
            if attempt:
                retry = (
                    "\n\nIMPORTANT: your previous title was too similar to an existing video. "
                    "Choose a DIFFERENT core subject, not just different wording."
                )
            prompt = (
                "Write ONE specific, surprising, fact-based topic title (under 90 characters) "
                f"for a short documentary in the niche '{direction['niche']['name']}'.\n"
                f"Creative direction: {direction['hook']['instruction']}\n"
                f"Inspiration seed (never copy it verbatim): {direction.get('topic_seed', '')}\n"
                "It must be a real, verifiable subject that can be narrated in 3rd person. "
                "Return ONLY the topic title."
                + avoid_block + retry
            )
            try:
                response = _generate(prompt, task="topic")
                topic = response.text.strip().strip('"').strip("'")[:120]
            except Exception as e:
                print(f"   ⚠️ Topic refinement failed ({e}); using the playbook seed.")
                topic = direction.get("topic_seed") or direction["niche"]["name"]

            if not topic:
                topic = direction.get("topic_seed") or "A surprising science fact"

            worst = max(
                (intelligence.topic_similarity(topic, old) for old in recent_topics),
                default=0.0,
            )
            if worst < 0.4:
                break
            print(f"   ♻️ Konu çok benzer ({worst:.2f}): '{topic}' — yeniden seçiliyor...")
        else:
            seeds = [
                s for s in direction["niche"].get("seeds", [])
                if max((intelligence.topic_similarity(s, old) for old in recent_topics),
                       default=0.0) < 0.4
            ]
            topic = random.choice(seeds) if seeds else (
                direction.get("topic_seed") or "A surprising science fact"
            )

        self.last_direction = direction
        self.last_topic_source = "viral_playbook+gemini+freshness-guard"
        print(f"🎯 Selected Topic: {topic}")
        print(f"   🧭 Direction: {direction['niche']['name']} / {direction['hook']['name']} / {direction['storyline']['name']}")
        return topic

    def generate_script(self, topic, lang="pt-BR", direction=None, max_attempts=4,
                        source_brief="", source_map=None):
        """
        Generates an original, structured JSON script with visual cues.
        Retries when a script is too similar to anything in the registry.
        """
        from modules import intelligence

        lang_instruction = "Strictly in PORTUGUESE (Brasil)" if lang == "pt-BR" else "Strictly in ENGLISH"
        if direction is None:
            direction = getattr(self, "last_direction", None) or intelligence.select_creative_direction()
        viral_block = intelligence.prompt_block(direction)
        source_block = ""
        if source_map:
            scenes_text = "\n".join(
                f"  Scene {s.get('id')}: FACT = {s.get('fact')} | VISUAL = {s.get('visual_hint')}"
                for s in (source_map.get("scenes") or [])[:6]
            )
            forbidden = ", ".join(source_map.get("forbidden") or []) or "yok"
            source_block = f"""
    ### SOURCE OF TRUTH — ABSOLUTE, OVERRIDES EVERY OTHER INSTRUCTION BELOW
    The verified topic is: {source_map.get('topic_claim', topic)}
    These are the ONLY facts that exist for this video. Use them VERBATIM:
    {scenes_text}
    Forbidden claims (never write these): {forbidden}

    HARD RULES — a strict judge will REJECT the script if you break any of these:
    1. Write ONLY the facts listed above. Nothing else is known to be true.
    2. NEVER invent or guess a number, distance, date, year, percentage, place,
       cause, study, comparison, name, or mechanism — even if the topic title
       suggests one. The title is NOT a source of facts.
    3. NO OUTSIDE KNOWLEDGE: do NOT add any scientific term, molecule name,
       chemical, wavelength, measurement, species name, researcher, institution
       or mechanism that is not written VERBATIM in the facts above. You trained
       on such facts — IGNORE that knowledge. If a detail is not in the source,
       DELETE it rather than rephrasing it.
    4. Do NOT add adjectives of magnitude (huge, ancient, extreme, record, bright)
       unless the exact word is in a FACT above.
    5. Rephrase facts with different wording if needed, but keep the meaning
       identical. Never add a detail to make a sentence sound more dramatic.
    6. The hook must come from a FACT above — a real detail, not a fabricated
       number or contrast. Interest comes from pacing, questions and word choice.
    7. Before outputting, mentally check EVERY sentence: "is each concrete detail
       in the SOURCE OF TRUTH?" If not, remove that detail. Output the safe version.
"""
        elif source_brief:
            source_block = f"""
    ### SOURCE OF TRUTH — ABSOLUTE, OVERRIDES EVERY OTHER INSTRUCTION BELOW
    {str(source_brief)[:3000]}

    HARD RULES — a strict judge will REJECT the script if you break any of these:
    1. Write ONLY facts from the source above. Nothing else is known to be true.
    2. NEVER invent or guess a number, distance, date, year, percentage, place,
       cause, study, comparison, name, or mechanism — even if the topic title
       suggests one. The title is NOT a source of facts.
    3. NO OUTSIDE KNOWLEDGE: do NOT add any scientific term, molecule name,
       chemical, wavelength, measurement, species name, researcher, institution
       or mechanism not written VERBATIM in the source. You trained on such
       facts — IGNORE that knowledge. If a detail is not in the source, DELETE it.
    4. Do NOT add adjectives of magnitude unless the exact word is in the source.
    5. Interest comes from pacing, questions and word choice — NOT fiction.
    6. Before outputting, check EVERY sentence against the source; remove unsafe
       details. Output the safe version.
"""
        print(f"📝 Writing script in {lang} for: {topic}...")
        format_block = "\n".join(format_spec.prompt_lines())
        prompt = f"""
{viral_block}{source_block}
    You are the lead scriptwriter for a high-retention "Edutainment" YouTube Shorts channel.
    Topic: {topic}

    ### GOAL:
    Create a script where every sentence has a "Visual Switch". 
    To keep retention high, we need TWO different stock videos for every single scene.

    ### 1. SCRIPT REQUIREMENTS (The Voiceover):
    - **Language:** Write the text strictly in {lang_instruction}.
    - **Perspective:** Strictly **3rd Person** ("Scientists found..." / "Cientistas descobriram...").
    - **Tone:** Engaging, fast-paced, logical. No fluff.
{format_block}
    - **Retention engineering:** Scene 1 must open a loop using a REAL detail from
      the SOURCE OF TRUTH (a genuine fact, never an invented number). Follow it
      with a short question/tease whose answer arrives later. Never answer the
      hook in the same sentence. End the final scene with one genuine question
      that invites a comment — the question may introduce no new claim.

    ### 2. VISUAL REQUIREMENTS (Dual Visuals):
    - For EVERY scene, provide TWO distinct search terms in **ENGLISH** (Pexels works best in English):
      - **visual_1:** Matches the *start* of the sentence.
      - **visual_2:** Matches the *end* of the sentence or provides a reaction/context.
    - **Strictly Literal:** If the text is "The economy crashed," do NOT search "sad man". Search "Stock market red chart".

    ### OUTPUT FORMAT (Strict JSON):
    [
        {{
            "id": 1,
            "text": "Wolves returned to the park, and the rivers changed course.",
            "visual_1": "wolves running snow aerial",
            "visual_2": "river flowing forest drone",
            "mood": "intriguing" 
        }},
        {{
            "id": 2,
            "text": "It sounds impossible, but the biology is actually simple math.",
            "visual_1": "person shocked looking at camera",
            "visual_2": "blackboard math equations chalk",
            "mood": "educational"
        }}
    ]
    """
    #     prompt = f"""
    # You are a master visual storyteller creating a viral YouTube Short.
    # Topic: {topic}
    
    # ### CRITICAL REQUIREMENTS:
    # 1. **Perspective:** Strictly **3rd Person** (e.g., "Scientists discovered..." or "The world changed..."). No "I" or "You".
    # 2. **Tone:** Cinematic, high-stakes, and slightly exaggerated.
    #    - Use **Power Words**: Instead of "big," use "colossal." Instead of "scary," use "terrifying."
    #    - The vibe should be "Mystery Documentary" (like Vox or National Geographic but faster).
    # 3. **Length:** Exactly **8 to 9 scenes**. Total read time 40-50 seconds.
    # 4. **Visual Strategy:** Keywords must be optimized for Pexels Stock Footage.
    #    - Use simple, broad nouns: "storm clouds", "ancient ruins", "laboratory microscope".
    #    - Avoid complex actions or specific people.
    
    # ### STRUCTURE GUIDE:
    # - **Scene 1 (The Hook):** A mind-blowing statement or paradox. Grab attention immediately.
    # - **Scene 2-3 (The Mystery):** Establish why this is strange, dangerous, or important.
    # - **Scene 4-7 (The Climax):** The "Wait, what?" moment. The biggest twist or fact.
    # - **Scene 8-9 (The Mic Drop):** A final haunting thought or powerful conclusion.
    
    # ### OUTPUT FORMAT (Strict JSON):
    # [
    #     {{
    #         "id": 1,
    #         "text": "Deep beneath the Antarctic ice, something IMPOSSIBLE has just been detected.",
    #         "keywords": "glacier aerial drone cinematic",
    #         "mood": "ominous" 
    #     }},
    #     {{
    #         "id": 2,
    #         "text": "For centuries, maps showed this area as empty... they were wrong.",
    #         "keywords": "old map ancient paper table",
    #         "mood": "mystery"
    #     }}
    # ]
    # """
    

        # Phase 3: fusion + hook ranking + judge. Falls back to a single model.
        from modules import creative

        self.last_creative = None
        format_note = ""
        for attempt in range(max_attempts):
            retry_note = (
                "\n\nIMPORTANT: The previous attempt was rejected for being too similar "
                "to an existing video. Use a completely different angle, entities and wording."
                if attempt else ""
            ) + format_note

            script_data = None
            try:
                script_data, creative_meta = creative.fusion_script(
                    prompt, topic, direction=direction, count=2, retry_note=retry_note
                )
                self.last_creative = creative_meta
                print(f"   🧩 Fusion: {len(creative_meta['candidates'])} aday → "
                      f"hook #{creative_meta['rank'].get('model')} → "
                      f"hakem {creative_meta['judge'].get('model')}")
            except Exception as e:
                print(f"   ⚠️ Fusion unavailable ({e}); using single-model generation.")

            if script_data is None:
                response = _generate(prompt + retry_note, task="script")
                clean_text = response.text.replace('```json', '').replace('```', '').strip()
                try:
                    script_data = json.loads(clean_text)
                except json.JSONDecodeError:
                    print(f"   ⚠️ Invalid JSON (attempt {attempt+1}/{max_attempts}). Raw output:")
                    print(clean_text[:500])
                    continue

            script_data = self._sanitize(script_data)
            if not script_data:
                print(f"   ⚠️ Script had no usable scenes (attempt {attempt+1}/{max_attempts}).")
                continue

            fmt_ok, fmt_reason = format_spec.validate_script(script_data)
            if not fmt_ok:
                print(f"   ⚠️ Format: {fmt_reason} (attempt {attempt+1}/{max_attempts}).")
                total_words = format_spec.word_count(" ".join(s.get("text","")) for s in script_data if isinstance(s,dict))
                # 72-76 kelimede kalırsa reddetmek yerine uzatmaya yönlendir.
                extend_hint = ""
                if not fmt_ok and "kelime" in fmt_reason.lower():
                    match = re.search(r"toplam (\d+) kelime", fmt_reason)
                    if match and format_spec.ACCEPT_MIN <= int(match.group(1)) <= format_spec.WORDS_MIN - 1:
                        extend_hint = (
                            f"\n\nFORMAT EXTEND HINT: The script is {match.group(1)} words, "
                            f"which is close to the target range. "
                            f"Rewrite each scene slightly longer (add detail/visual) "
                            f"to reach {format_spec.WORDS_MIN}-{format_spec.WORDS_MAX} words total."
                        )
                format_note = (
                    f"\n\nFORMAT VIOLATION: {fmt_reason}. "
                    f"Return EXACTLY {format_spec.SCENES} scenes and "
                    f"{format_spec.WORDS_MIN}-{format_spec.WORDS_MAX} total words."
                    + extend_hint
                )
                continue

            report = intelligence.originality_report(script_data)
            self.last_originality = report
            if report["ok"]:
                print(f"   ✅ Originality check passed (worst similarity {report['worst']['similarity'] if report['worst'] else 0:.2f})")
                return script_data
            print(f"   ⚠️ Too similar to {report['worst']['filename']} "
                  f"({report['worst']['similarity']:.2f}). Regenerating...")

        print(f"❌ Script generation failed after {max_attempts} attempts.")
        return None

    def generate_metadata(self, topic, script_data, lang="en"):
        """
        Writes algorithm-friendly YouTube Shorts metadata: a searchable but
        curiosity-driven title, a description that invites comments (a ranking
        signal), and specific tags. Falls back to the bare topic if Gemini
        misbehaves — a weak upload is better than no upload.
        """
        narration = " ".join(scene['text'] for scene in script_data)
        language_note = "Portuguese (Brazil)" if lang == "pt-BR" else "English"

        prompt = f"""
    You are a YouTube Shorts growth strategist. Write metadata for a {format_spec.target_seconds()}-second
    faceless edutainment Short. Language: {language_note}.

    Topic: {topic}
    Narration: {narration}

    RULES — follow exactly:
    1. "title": MAX 60 characters. Put the main search keyword in the first 3
       words. Use one concrete number, contrast, or surprising detail. Create a
       curiosity gap — make the viewer need to watch to resolve it. No emoji
       spam, no ALL CAPS, no "!" chains, no "viral"/"FYP" filler.
    2. "description": exactly 3 short lines:
       - Line 1: expand the hook with the main keyword (one sentence).
       - Line 2: one sentence that hints at the answer without fully spoiling it.
       - Line 3: ONE genuine question that invites a comment, then a blank line
         and 3-5 specific hashtags. Always include #Shorts. Never use
         #FYP, #Viral, #ForYou or #ViralVideo — generic tags look like spam.
    3. "tags": 8-12 lowercase, SPECIFIC search phrases about this topic and its
       niche (no "#" prefix, no generic "viral"/"fyp"/"trending"). Include the
       words "shorts" and the core subject.

    Return ONLY strict JSON:
    {{"title": "...", "description": "...", "tags": ["...", "..."]}}
    """

        fallback = {
            "title": str(topic)[:60],
            "description": (
                f"{topic}\n\nWhat do you think? Tell me in the comments.\n\n#Shorts"
            ),
            "tags": ["shorts", str(topic).lower()[:30]],
        }

        try:
            response = _generate(prompt, task="metadata", json_mode=True)
            clean_text = response.text.replace('```json', '').replace('```', '').strip()
            metadata = json.loads(clean_text)
        except Exception as e:
            print(f"   ⚠️ Metadata generation failed ({e}). Using the topic as the title.")
            return fallback

        if not isinstance(metadata, dict) or not str(metadata.get('title', '')).strip():
            print("   ⚠️ Metadata had no usable title. Using the topic as the title.")
            return fallback

        title = str(metadata['title']).strip()[:100]

        description = str(metadata.get('description', '')).strip() or fallback['description']
        banned = ("#fyp", "#viralfyp", "#foryou", "#viralvideo", "#viral", "#foryoupage")
        lines = [
            line for line in description.splitlines()
            if not any(bad in line.lower() for bad in banned)
        ]
        description = "\n".join(lines).strip()[:5000]
        if "#Shorts" not in description and "#shorts" not in description.lower():
            description = f"{description}\n\n#Shorts"

        raw_tags = metadata.get('tags') or []
        if not isinstance(raw_tags, list):
            raw_tags = []
        tags = []
        for raw in raw_tags:
            tag = str(raw).strip().lower().lstrip('#')
            if tag and tag not in banned and tag not in tags:
                tags.append(tag)
        if "shorts" not in tags:
            tags.insert(0, "shorts")

        return {
            "title": title,
            "description": description,
            "tags": tags[:15],
        }

    @staticmethod
    def _sanitize(script_data):
        """
        Drops malformed scenes and renumbers ids so downstream modules can rely
        on 'id' and 'text' always being present.
        """
        if not isinstance(script_data, list):
            print(f"   ⚠️ Expected a list of scenes, got {type(script_data).__name__}.")
            return None

        scenes = []
        for raw in script_data:
            if not isinstance(raw, dict):
                continue
            text = str(raw.get('text', '')).strip()
            if not text:
                continue
            scene = dict(raw)
            scene['text'] = text
            scene['id'] = len(scenes) + 1
            scenes.append(scene)

        return scenes or None
        
# --- TESTING THE MODULE ---
if __name__ == "__main__":
    brain = ContentBrain()
    topic = brain.get_trending_topic()
    script = brain.generate_script(topic)
    
    # Save to file to verify
    with open("script.json", "w") as f:
        json.dump(script, f, indent=4)
        print("✅ Script saved to script.json")