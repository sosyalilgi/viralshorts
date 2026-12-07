"""
Phase 3 — multi-model creative decisions.

- fusion_script: several models write a 6-scene JSON script, a reranker scores
  the hooks and a judge picks the winner (or synthesizes a better one).
- guard_check: a safety model reviews the final metadata before publishing.

All calls go through modules.llm, so model fallback and usage logging are
identical to the rest of the pipeline. Nothing here blocks a run by default;
warnings are written into the info pool for review.
"""

import json
import os
import re

from modules import format_spec, llm


def _parse_script(text):
    """Extract a JSON list of scenes from a model reply."""
    text = (text or "").strip()
    for fence in ("```json", "```JSON", "```"):
        if text.startswith(fence):
            text = text[len(fence):].strip()
    if text.endswith("```"):
        text = text[:-3].strip()

    match = re.search(r"\[.*\]", text, re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, list):
        data = [data]

    scenes = []
    for raw in data:
        if not isinstance(raw, dict):
            continue
        narration = str(raw.get("text", "")).strip()
        if not narration:
            continue
        scene = dict(raw)
        scene["text"] = narration
        scene["id"] = len(scenes) + 1
        scenes.append(scene)
    return scenes or None


def _candidate_prompts(base_prompt, count):
    """Slightly different framings so candidates are genuinely diverse."""
    angles = [
        "Use a concrete surprising statistic in the opening and a clear mechanism in the middle.",
        "Use a short strange scene in the opening and reveal the explanation slowly.",
        "Open with a direct contrast between what people believe and what is true.",
    ]
    return [
        base_prompt + f"\n\nCREATIVE ANGLE {i + 1}: {angles[i % len(angles)]}\n"
                      f"Return ONLY the strict JSON array of {format_spec.SCENES} scenes."
        for i in range(count)
    ]


def _rank_hooks(topic, hooks):
    """Ask the reranker/judge which hook is strongest. Returns (index, meta)."""
    if not hooks:
        return 0, {"model": None, "reason": "no hooks"}
    listing = "\n".join(f"{i + 1}. {h}" for i, h in enumerate(hooks))
    prompt = (
        f"Topic: {topic}\n\nCandidate opening hooks:\n{listing}\n\n"
        "Pick the single hook with the highest retention potential. "
        "Return ONLY strict JSON: {\"choice\": 1, \"reason\": \"short reason\"}"
    )
    try:
        result, response = llm.ask_json(task="rank", prompt=prompt, temperature=0.2)
        choice = int(result.get("choice", 1)) - 1
        choice = max(0, min(len(hooks) - 1, choice))
        return choice, {"model": response.model, "reason": str(result.get("reason", ""))[:200]}
    except Exception as e:
        return 0, {"model": "failed", "reason": str(e)[:120]}


def _judge(topic, candidates, preferred):
    """Final quality check. Returns (script, meta)."""
    if len(candidates) == 1:
        return candidates[0], {"model": None, "reason": "only one candidate"}

    summaries = "\n\n".join(
        f"CANDIDATE {i + 1}:\n" + " | ".join(s.get("text", "") for s in script)
        for i, (script, _meta) in enumerate(candidates)
    )
    prompt = (
        f"Topic: {topic}\n\n{summaries}\n\n"
        f"Choose the best script for a {format_spec.target_seconds()}-second YouTube Short. Criteria: original angle, "
        "strong first sentence, clear mechanism, genuine closing question. "
        "Return ONLY strict JSON: {\"choice\": 1}. Do not rewrite the scenes."
    )
    try:
        result, response = llm.ask_json(task="judge", prompt=prompt, temperature=0.2)
        choice = int(result.get("choice", preferred + 1)) - 1
        choice = max(0, min(len(candidates) - 1, choice))
        return candidates[choice][0], {"model": response.model, "choice": choice + 1}
    except Exception as e:
        return candidates[preferred][0], {"model": "failed", "choice": preferred + 1,
                                          "reason": str(e)[:120]}


def fusion_script(base_prompt, topic, direction=None, count=2, retry_note=""):
    """
    Generate several scripts, rank their hooks, let a judge pick the winner.

    Returns (script_data, meta). Falls back to a single generation on error.
    """
    prompts = _candidate_prompts(base_prompt + retry_note, count)
    candidates = []
    for index, prompt in enumerate(prompts):
        prefer = (["auto", "gemini-flash-lite", "gpt-oss-120b"] if index == 0
                  else ["gemini-flash-lite", "auto", "gpt-oss-120b"])
        try:
            response = llm.ask(task="script", prompt=prompt, prefer=prefer, timeout=120)
            script = _parse_script(response.text)
            if script:
                candidates.append((script, {"model": response.model,
                                            "attempts": len(response.attempts)}))
        except Exception as e:
            candidates.append((None, {"model": "failed", "error": str(e)[:120]}))

    valid = [(s, m) for s, m in candidates if s]
    if not valid:
        raise RuntimeError("Fusion produced no valid scripts")

    hooks = [script[0].get("text", "") for script, _ in valid]
    rank_index, rank_meta = _rank_hooks(topic, hooks)

    chosen_script, judge_meta = _judge(topic, valid, rank_index)

    meta = {
        "candidates": [
            {"model": m.get("model"), "scenes": len(s) if s else 0,
             "attempts": m.get("attempts"), "error": m.get("error")}
            for s, m in candidates
        ],
        "hooks": hooks,
        "rank": rank_meta,
        "judge": judge_meta,
        "chosen_model": valid[rank_index][1].get("model"),
    }
    return chosen_script, meta


def guard_check(title, description, tags=None, script_text=""):
    """
    Pre-publish content/policy check. Never blocks unless GUARD_BLOCK=true.
    Returns {"ok": bool, "reasons": [...], "model": ...}.
    """
    prompt = (
        "You are a YouTube Shorts compliance reviewer. Check the following metadata "
        "for spam, misinformation, harmful claims, clickbait without payoff, or policy risk.\n"
        f"TITLE: {title}\nDESCRIPTION: {description}\nTAGS: {', '.join(tags or [])}\n"
        f"NARRATION: {script_text[:800]}\n\n"
        "Return ONLY strict JSON: {\"ok\": true/false, \"reasons\": [\"short reason\", ...]}. "
        "Be balanced — ordinary edutainment should pass."
    )
    try:
        result, response = llm.ask_json(task="guard", prompt=prompt, temperature=0.1,
                                        required_keys=("ok",))
        ok = bool(result.get("ok", True))
        reasons = [str(r)[:200] for r in (result.get("reasons") or [])][:5]
        return {"ok": ok, "reasons": reasons, "model": response.model}
    except Exception as e:
        return {"ok": True, "reasons": [], "model": "unavailable",
                "note": str(e)[:150], "warning": "guard unavailable — publish allowed"}
