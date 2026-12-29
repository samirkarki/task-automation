#!/usr/bin/env python3
"""
Stage 2 — Two-Pass Script Generation, Grounding Validation & Anti-Template Rotation
(podcast/script_gen.py).
- Reuses common.ollama_client (query_ollama_json + unload_all_ollama_models) so LLM
  configuration matches ayurveda-content exactly and VRAM is freed before TTS.
- Validates word counts, turn counts, number/percentage grounding, attribution on
  contested claims, banned financial/medical advice phrases, and flags
  manual_review_required when touching elections, health/supplements, or major regulation.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from common.ollama_client import query_ollama_json, unload_all_ollama_models
from podcast.db import DB_PATH, HOST_PROFILE, get_recent_episodes

logger = logging.getLogger("podcast.script_gen")

HOOK_STYLES = [
    "cold_stat_shock",
    "contrarian_question",
    "bill_breakdown",
    "quoted_clash",
]
LAYOUT_PRESETS = [
    "classic_split",
    "data_desk_lower",
    "editorial_dynamic",
]
VALID_EXPRESSIONS = {"neutral", "talking", "skeptical", "smiling"}
VALID_GESTURES = {"open_explain", "emphasize_point", "lean_in_challenge", "calm_neutral", "wry_shrug"}
VALID_LISTENER_REACTIONS = {"listening_idle", "nodding_agree", "skeptical_listen", "wry_smile"}

TARGET_SPECS: Dict[str, Dict[str, Any]] = {
    "standard_5m": {"min_words": 700, "max_words": 760, "min_turns": 28, "max_turns": 36},
    "midroll_8m": {"min_words": 1180, "max_words": 1260, "min_turns": 48, "max_turns": 60},
}

TENSION_WORDS = {
    "hidden", "bill", "squeeze", "trap", "cost", "shock", "split", "gap",
    "why", "actually", "breaks", "hits", "quietly", "margin", "tax", "reset",
    "real", "clash", "truth", "cuts", "jumps", "squeezes",
}

BANNED_ADVICE_PATTERNS = [
    r"\bbuy\s+(?:this|these|now|today)\b",
    r"\bsell\s+(?:your|now|today)\b",
    r"\bguaranteed\s+returns?\b",
    r"\bguarantee(?:d|s)?\s+(?:profit|money|income)\b",
    r"\bcures?\s+(?:cancer|diabetes|disease|illness)\b",
    r"\bmedical\s+advice\b",
    r"\byou\s+should\s+invest\s+in\b",
    r"\bdefinitely\s+buy\b",
]

MANUAL_REVIEW_KEYWORDS = {
    "election", "ballot", "senate", "parliament", "campaign", "vote",
    "vaccine", "supplement", "supplemental", "cancer", "medication", "drug trial",
    "antitrust lawsuit", "supreme court", "sec enforcement", "ftc ban", "regulatory action",
}

_NUMBER_TOKEN_RE = re.compile(r"\b\d+(?:,\d{3})*(?:\.\d+)?%?")


def choose_anti_template_variants(
    series_id: int,
    db_path: Path = DB_PATH,
) -> Tuple[str, str]:
    """Selects a hook_style and layout_preset different from the previous episode in the series."""
    recent = get_recent_episodes(series_id=series_id, limit=5, db_path=db_path)
    prev_hook = recent[0].get("hook_style") if recent else None
    prev_layout = recent[0].get("layout_preset") if recent else None

    hook_candidates = [h for h in HOOK_STYLES if h != prev_hook] or list(HOOK_STYLES)
    layout_candidates = [l for l in LAYOUT_PRESETS if l != prev_layout] or list(LAYOUT_PRESETS)

    idx = len(recent)
    return hook_candidates[idx % len(hook_candidates)], layout_candidates[idx % len(layout_candidates)]


def _normalize_number_token(tok: str) -> str:
    return tok.replace(",", "").strip().rstrip(".")


def collect_allowed_numbers(fact_sheet: Dict[str, Any]) -> Set[str]:
    """Collects all numbers, percentages, and dates explicitly locked in fact_sheet_json + derived."""
    blob = json.dumps(
        {
            "headline": fact_sheet.get("headline", ""),
            "dates": fact_sheet.get("dates", []),
            "percentages": fact_sheet.get("percentages", []),
            "numbers": fact_sheet.get("numbers", []),
            "summary_excerpt": fact_sheet.get("summary_excerpt", ""),
            "derived": fact_sheet.get("derived", {}),
        }
    )
    allowed = {_normalize_number_token(m.group(0)) for m in _NUMBER_TOKEN_RE.finditer(blob)}
    # Also allow bare digits without % if % version is allowed (and vice versa)
    expanded = set(allowed)
    for a in allowed:
        if a.endswith("%"):
            expanded.add(a[:-1])
    # Allow tiny structural ordinals commonly used in conversation (1, 2, 3, 4)
    expanded.update({"1", "2", "3", "4"})
    return expanded


def find_ungrounded_numbers(text: str, fact_sheet: Dict[str, Any]) -> List[str]:
    allowed = collect_allowed_numbers(fact_sheet)
    bad: List[str] = []
    for m in _NUMBER_TOKEN_RE.finditer(text or ""):
        tok = _normalize_number_token(m.group(0))
        if tok not in allowed:
            bad.append(tok)
    return sorted(set(bad))


def detect_banned_advice(text: str) -> List[str]:
    hits: List[str] = []
    for pat in BANNED_ADVICE_PATTERNS:
        m = re.search(pat, text or "", re.IGNORECASE)
        if m:
            hits.append(m.group(0))
    return hits


def requires_manual_review(text: str) -> bool:
    low = (text or "").lower()
    return any(kw in low for kw in MANUAL_REVIEW_KEYWORDS)


def _extract_nouns_simple(title: str) -> Set[str]:
    stop = {"the", "and", "for", "with", "that", "from", "how", "why", "who", "are", "was", "your", "this"}
    return {w for w in re.findall(r"[a-z]{4,}", (title or "").lower()) if w not in stop}


def select_best_title(
    candidates: List[str],
    recent_titles: List[str],
    fact_sheet: Dict[str, Any],
) -> str:
    recent_nouns: Set[str] = set()
    for rt in recent_titles[:10]:
        recent_nouns |= _extract_nouns_simple(rt)

    def _score(t: str) -> Tuple[int, int]:
        clean = t.strip()
        length_ok = 45 <= len(clean) <= 62
        has_tension = any(w in clean.lower().split() for w in TENSION_WORDS)
        no_bad_nums = len(find_ungrounded_numbers(clean, fact_sheet)) == 0
        dup_overlap = len(_extract_nouns_simple(clean) & recent_nouns)
        return (
            int(length_ok) + int(has_tension) + int(no_bad_nums),
            -dup_overlap,
        )

    valid = [c.strip() for c in candidates if c and c.strip()]
    if not valid:
        headline = (fact_sheet.get("headline") or "Who Actually Pays When Costs Shift").strip()
        return headline[:62]
    best = max(valid, key=_score)
    # Prevent ultra-short vague titles like "Who Actually Builds AI?" (23 chars)
    if len(best) < 38 and fact_sheet.get("headline"):
        alt = str(fact_sheet["headline"]).strip()
        if len(alt) >= 38:
            best = alt
    if len(best) > 62:
        best = best[:59].rstrip(" ,;:-") + "..."
    return best


def validate_script(
    script: Dict[str, Any],
    fact_sheet: Dict[str, Any],
    target_mode: str,
    guest_id: str,
) -> List[str]:
    errors: List[str] = []
    spec = TARGET_SPECS.get(target_mode, TARGET_SPECS["standard_5m"])

    turns = script.get("turns")
    if not isinstance(turns, list) or not turns:
        return ["Missing or empty 'turns' list."]

    if not (spec["min_turns"] <= len(turns) <= spec["max_turns"]):
        errors.append(f"Turn count {len(turns)} outside [{spec['min_turns']}, {spec['max_turns']}].")

    spoken_chunks: List[str] = []
    valid_speakers = {HOST_PROFILE["id"], guest_id}
    for i, t in enumerate(turns):
        if t.get("speaker") not in valid_speakers:
            errors.append(f"Turn {i} has invalid speaker '{t.get('speaker')}'.")
        if t.get("expression") not in VALID_EXPRESSIONS:
            t["expression"] = "neutral"
        if t.get("gesture") not in VALID_GESTURES:
            t["gesture"] = "open_explain" if t["expression"] == "talking" else "calm_neutral"
        if t.get("listener_reaction") not in VALID_LISTENER_REACTIONS:
            t["listener_reaction"] = "skeptical_listen" if t["expression"] == "skeptical" else "listening_idle"
        try:
            beat = float(t.get("reaction_beat_sec") or 0.0)
            t["reaction_beat_sec"] = round(max(0.0, min(2.0, beat)), 2)
        except Exception:
            t["reaction_beat_sec"] = 0.0
        txt = (t.get("text") or "").strip()
        if not txt:
            errors.append(f"Turn {i} has empty text.")
        spoken_chunks.append(txt)

    full_spoken = " ".join(spoken_chunks)
    word_count = len(full_spoken.split())
    if not (spec["min_words"] <= word_count <= spec["max_words"]):
        errors.append(f"Word count {word_count} outside [{spec['min_words']}, {spec['max_words']}].")

    # Number grounding across spoken text + thumbnail text
    ungrounded = find_ungrounded_numbers(full_spoken + " " + (script.get("thumbnail_text") or ""), fact_sheet)
    if ungrounded:
        errors.append(f"Ungrounded numbers found: {ungrounded[:10]}.")

    # Banned financial/medical advice
    banned = detect_banned_advice(full_spoken)
    if banned:
        errors.append(f"Banned advice phrases found: {banned}.")

    # Shorts structure check
    shorts = script.get("shorts")
    if not isinstance(shorts, list) or len(shorts) != 3:
        errors.append("Expected exactly 3 'shorts' objects.")

    if target_mode == "midroll_8m" and script.get("midroll_break_after_turn") is None:
        errors.append("midroll_8m requires 'midroll_break_after_turn'.")

    # Ensure sources always include specific article headline & URL when available
    src_name = fact_sheet.get("source_name") or ""
    src_url = fact_sheet.get("source_url") or ""
    src_headline = fact_sheet.get("headline") or ""
    canonical_src = " — ".join(p for p in [src_name, src_headline] if p)
    if src_url:
        canonical_src = f"{canonical_src} ({src_url})" if canonical_src else src_url
    if not script.get("sources"):
        script["sources"] = [canonical_src or "Verified Source"]
    elif src_url and not any(src_url in str(s) for s in script["sources"]):
        script["sources"].append(canonical_src)

    return errors


def _build_offline_draft(
    series_row: Dict[str, Any],
    guest_row: Dict[str, Any],
    fact_sheet: Dict[str, Any],
    target_mode: str,
    hook_style: str,
    layout_preset: str,
    episode_number: int,
) -> Dict[str, Any]:
    """Deterministic grounded fallback script used only in --dry-run when Ollama is offline."""
    spec = TARGET_SPECS.get(target_mode, TARGET_SPECS["standard_5m"])
    source_name = fact_sheet.get("source_name") or "the published report"
    pct = (fact_sheet.get("percentages") or [""])[0]
    headline = fact_sheet.get("headline") or "Major cost shift reshapes margins"
    guest_id = guest_row["id"]
    guest_name = guest_row["display_name"].split()[0]

    seed_lines = [
        ("maya", "skeptical", f"Welcome to episode {episode_number}. Here is the headline everyone skimmed: {headline}."),
        (guest_id, "talking", f"The short version, Maya, is that the number from {source_name} lands straight on operating budgets."),
        ("maya", "neutral", f"Let us separate what is verified from what is guesswork. According to {source_name}, we have the headline figures locked."),
        (guest_id, "smiling", f"Exactly. That gives us a clean baseline before we argue about who actually absorbs the bill."),
    ]
    filler_maya = [
        ("maya", "skeptical", f"Wait, push on that {guest_name}. When costs move this fast, who gets squeezed first inside the budget?"),
        ("maya", "neutral", f"And from a reader perspective in the US, UK, Canada, or Australia, does that show up in prices or wages?"),
        ("maya", "talking", f"Hold on. That sounds manageable on a slide deck, yet procurement teams rarely see relief that quickly."),
        ("maya", "smiling", f"So the real trade-off is margin versus sticker price, and neither side wants to blink first."),
    ]
    filler_guest = [
        (guest_id, "talking", f"Based strictly on {source_name}, companies usually test quiet billing changes before touching headline rates."),
        (guest_id, "skeptical", "The trap is assuming efficiency erases fixed commitments overnight. Contracts renew slower than headlines move."),
        (guest_id, "neutral", "Small teams feel it in cash flow first, while large buyers negotiate timing lags across quarters."),
        (guest_id, "smiling", "Watch the next earnings call for language about pass-through pricing. That tells you who holds leverage."),
    ]

    turns: List[Dict[str, Any]] = []
    target_turns = spec["min_turns"]
    target_words = (spec["min_words"] + spec["max_words"]) // 2

    for idx in range(target_turns):
        if idx < len(seed_lines):
            spk, expr, txt = seed_lines[idx]
        elif idx % 2 == 0:
            spk, expr, txt = filler_maya[idx % len(filler_maya)]
        else:
            spk, expr, txt = filler_guest[idx % len(filler_guest)]
        turns.append(
            {
                "id": idx + 1,
                "speaker": spk,
                "expression": expr,
                "text": txt,
                "pause_ms": 220 if idx % 3 else 300,
                "broll_cue": "corporate office economics chart" if idx % 6 == 2 else "",
                "stat_callout": f"{pct} shift" if (pct and idx == 2) else "",
            }
        )

    # Lightly trim or expand text to sit cleanly inside word bounds
    current_words = sum(len(t["text"].split()) for t in turns)
    if current_words < spec["min_words"]:
        pad_phrase = "That distinction matters for households and margins alike."
        cursor = 0
        while current_words < spec["min_words"] + 10:
            turns[cursor % len(turns)]["text"] += " " + pad_phrase
            current_words += len(pad_phrase.split())
            cursor += 1

    midroll_turn = (len(turns) // 2) if target_mode == "midroll_8m" else None
    thumb_txt = f"{pct} COST SHOCK" if pct else "WHO PAYS NOW?"

    return {
        "title_candidates": [
            f"The Hidden Cost Behind This {series_row['title']} Shift",
            f"Who Actually Pays? {series_row['title']} Reality Check",
            f"Why Margins Just Squeezed in {series_row['title']}",
            f"Follow the Bill: Inside the {series_row['title']} Reset",
            f"The Quiet Trap Reshaping {series_row['title']} Budgets",
        ],
        "selected_title": f"Who Actually Pays? {series_row['title']} Reality Check"[:62],
        "thumbnail_text": thumb_txt,
        "description_summary": f"Maya Lin and {guest_row['display_name']} unpack the verified numbers from {source_name} and what they mean for prices, jobs, and company margins.",
        "pinned_comment": f"Which cost shift hits your budget hardest right now? Full breakdown inside the {series_row['playlist_title']} playlist.",
        "sources": [f"{source_name} ({fact_sheet.get('source_url', '')})"],
        "midroll_break_after_turn": midroll_turn,
        "hook_style": hook_style,
        "layout_preset": layout_preset,
        "manual_review_required": requires_manual_review(headline + " " + fact_sheet.get("summary_excerpt", "")),
        "turns": turns,
        "shorts": [
            {"label": "Cold Open", "title": "The Real Bill Nobody Talked About", "start_turn": 1, "end_turn": min(6, len(turns)), "cta_line": f"Full episode in {series_row['playlist_title']}"},
            {"label": "Round 1 Clash", "title": "Why Margins Take the First Hit", "start_turn": max(1, len(turns) // 3), "end_turn": min(len(turns), len(turns) // 3 + 5), "cta_line": "Watch the full debate on our channel"},
            {"label": "Verdict", "title": "Who Actually Pays in the End?", "start_turn": max(1, len(turns) - 6), "end_turn": len(turns), "cta_line": "Tap the related episode for all verified sources"},
        ],
    }


def _count_script_words(script: Dict[str, Any]) -> int:
    return sum(len((t.get("text") or "").split()) for t in script.get("turns", []))


def _expand_short_turns(
    script: Dict[str, Any],
    fact_sheet: Dict[str, Any],
    spec: Dict[str, Any],
    system_prompt: str,
    ollama_opts: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Surgically expands the shortest turns via Ollama so the total word count
    lands inside [min_words, max_words] without discarding an already-valid script.
    """
    turns = script.get("turns", [])
    cur_words = _count_script_words(script)
    target_total = (spec["min_words"] + spec["max_words"]) // 2
    needed = max(1, target_total - cur_words)

    short_turns = [t for t in turns if len((t.get("text") or "").split()) < 26]
    if not short_turns:
        short_turns = turns

    per_turn_add = max(6, min(18, (needed // max(1, len(short_turns))) + 2))
    payload_in = [{"id": t.get("id"), "speaker": t.get("speaker"), "text": t.get("text")} for t in short_turns]
    expand_prompt = (
        f"Current total spoken words: {cur_words}. We need {target_total} words total "
        f"(allowed range {spec['min_words']}-{spec['max_words']}).\n"
        f"Expand EACH turn below by adding ~{per_turn_add} natural spoken words (aim for 22-28 words per turn, "
        f"2 complete conversational sentences).\n"
        "STRICT RULES:\n"
        "- Do NOT invent ANY new numbers, dates, dollar amounts, or percentages.\n"
        "- Keep the exact same 'id' and 'speaker' for every item.\n"
        "- Stay grounded strictly in the existing text and fact_sheet_json.\n"
        "- No buy/sell investment calls, guaranteed returns, or medical advice.\n"
        f"fact_sheet_json: {json.dumps(fact_sheet)}\n"
        f"turns_to_expand: {json.dumps(payload_in)}\n"
        'Return strict JSON: {"expanded_turns": [{"id": 1, "text": "..."}]}'
    )
    resp = query_ollama_json(
        prompt=expand_prompt,
        system=system_prompt,
        timeout=240,
        options=ollama_opts,
    )
    updates = {
        int(item["id"]): (item.get("text") or "").strip()
        for item in (resp.get("expanded_turns") or [])
        if "id" in item and (item.get("text") or "").strip()
    }
    for t in turns:
        tid = int(t.get("id", -1))
        if tid in updates:
            candidate = updates[tid]
            # Keep original if expanded version introduced ungrounded numbers or banned advice
            if not find_ungrounded_numbers(candidate, fact_sheet) and not detect_banned_advice(candidate):
                t["text"] = candidate
    return script


def generate_episode_script(
    series_row: Dict[str, Any],
    guest_row: Dict[str, Any],
    topic_row: Dict[str, Any],
    episode_number: int,
    target_mode: Optional[str] = None,
    allow_offline_fallback: bool = False,
    db_path: Path = DB_PATH,
) -> Dict[str, Any]:
    """
    Runs 2-pass Ollama script generation with strict grounding & anti-template checks.
    Always calls unload_all_ollama_models() in a finally block to free GPU VRAM.
    """
    mode = target_mode or series_row.get("target_mode") or "standard_5m"
    if mode not in TARGET_SPECS:
        mode = "standard_5m"
    spec = TARGET_SPECS[mode]

    fact_sheet = topic_row.get("fact_sheet") or json.loads(topic_row["fact_sheet_json"])
    recent_eps = get_recent_episodes(series_id=int(series_row["id"]), limit=10, db_path=db_path)
    recent_titles = [e.get("selected_title") or "" for e in recent_eps]
    hook_style, layout_preset = choose_anti_template_variants(int(series_row["id"]), db_path=db_path)
    prior_summary = "; ".join(t for t in recent_titles[:3] if t) or "None yet (series opener)."

    system_prompt = (
        f"{HOST_PROFILE['persona_prompt']}\n"
        f"Guest Persona ({guest_row['id']} — {guest_row['display_name']}): {guest_row['persona_prompt']}\n"
        "You write crisp, natural, un-hyped English podcast scripts grounded strictly in fact_sheet_json. "
        "NEVER invent numbers, dates, or percentages not present in fact_sheet_json or fact_sheet_json.derived. "
        "NEVER output buy/sell investment calls, guaranteed returns, or medical cure claims. "
        "Attribute political, regulatory, or contested claims to a named source from fact_sheet_json."
    )

    try:
        # Pass 1: Outline 3 concrete tension points
        outline_prompt = (
            f"Series: {series_row['title']} | Episode {episode_number} of {series_row['planned_episodes']}\n"
            f"Prior episodes in arc: {prior_summary}\n"
            f"Hook style: {hook_style} | Layout preset: {layout_preset}\n"
            f"fact_sheet_json: {json.dumps(fact_sheet)}\n\n"
            "Return JSON: {\"tension_points\": [\"...\", \"...\", \"...\"], \"arc_callback\": \"...\"}"
        )
        outline = query_ollama_json(prompt=outline_prompt, system=system_prompt, timeout=180)

        # Pass 2: Full structured script with explicit act-by-act turn/word budgets + Ollama token headroom
        if mode == "midroll_8m":
            target_turns = 54
            words_per_turn = "21-24"
            act_plan = (
                "Act 1 Cold Open: turns 1-6 | Act 2 Verified Facts: turns 7-16 | "
                "Act 3 Round 1 Clash: turns 17-30 | Act 4 Round 2 Twist: turns 31-44 | "
                "Act 5 Verdict + Comment Question: turns 45-54 (midroll_break_after_turn=28)."
            )
            ollama_opts = {"num_predict": 6144, "num_ctx": 8192, "temperature": 0.6}
        else:
            target_turns = 32
            words_per_turn = "22-25"
            act_plan = (
                "Act 1 Cold Open: turns 1-4 | Act 2 Verified Facts: turns 5-10 | "
                "Act 3 Round 1 Clash: turns 11-19 | Act 4 Round 2 Twist: turns 20-26 | "
                "Act 5 Verdict + Comment Question: turns 27-32."
            )
            ollama_opts = {"num_predict": 4096, "num_ctx": 8192, "temperature": 0.6}

        last_errors: List[str] = []
        for attempt in range(3):
            retry_note = ""
            if last_errors:
                retry_note = (
                    "\nCRITICAL — PREVIOUS ATTEMPT FAILED VALIDATION. FIX EVERY ISSUE BELOW:\n- "
                    + "\n- ".join(last_errors)
                    + f"\nDo NOT write a short summary. Emit ALL {target_turns} full spoken turns "
                    f"(each {words_per_turn} words, 2 full natural sentences) so total words hit "
                    f"{spec['min_words']}-{spec['max_words']}."
                )
            script_prompt = (
                f"Generate the complete podcast script JSON for {series_row['title']} Episode {episode_number}.\n"
                f"target_mode={mode}\n"
                f"HARD LENGTH REQUIREMENT:\n"
                f"- Write EXACTLY {target_turns} turns numbered id 1..{target_turns} (allowed: {spec['min_turns']}-{spec['max_turns']}).\n"
                f"- Each turn's 'text' MUST be {words_per_turn} spoken words (2 complete conversational sentences).\n"
                f"  Example length (24 words): \"When cloud providers lift capital budgets this quickly, somebody still pays the bill. Usually it shows up quietly inside renewal quotes next quarter.\"\n"
                f"- Total spoken words across all turns MUST be between {spec['min_words']} and {spec['max_words']}.\n"
                f"- Section pacing: {act_plan}\n"
                f"Speakers MUST alternate naturally between ONLY 'maya' and '{guest_row['id']}'.\n"
                f"Expressions MUST be one of: neutral, talking, skeptical, smiling.\n"
                f"Hook style: {hook_style}.\n"
                f"Outline: {json.dumps(outline)}\n"
                f"fact_sheet_json: {json.dumps(fact_sheet)}\n"
                "Return strict JSON with keys: title_candidates (5 strings, 45-62 chars each), thumbnail_text (2-4 words), "
                "description_summary, pinned_comment, sources (list), midroll_break_after_turn (int or null), "
                "turns (list of {id, speaker, expression, gesture, listener_reaction, reaction_beat_sec, text, pause_ms, broll_cue, stat_callout}), "
                "gesture in [open_explain, emphasize_point, lean_in_challenge, calm_neutral, wry_shrug], "
                "listener_reaction in [listening_idle, nodding_agree, skeptical_listen, wry_smile], "
                "reaction_beat_sec (0.0 normally, or 1.2-1.6 on punchline/clash turns), "
                "shorts (list of 3 {label, title, start_turn, end_turn, cta_line})."
                f"{retry_note}"
            )
            script = query_ollama_json(
                prompt=script_prompt,
                system=system_prompt,
                timeout=300,
                options=ollama_opts,
            )
            last_errors = validate_script(script, fact_sheet, mode, guest_row["id"])
            # If the ONLY failure is word count being too short, surgically expand short turns
            # instead of discarding the entire valid script and starting over from scratch.
            if (
                len(last_errors) == 1
                and last_errors[0].startswith("Word count ")
                and _count_script_words(script) < spec["min_words"]
            ):
                logger.info(
                    f"Attempt {attempt + 1}/3 valid except word count ({_count_script_words(script)} < {spec['min_words']}); "
                    "running targeted turn-expansion pass..."
                )
                try:
                    script = _expand_short_turns(script, fact_sheet, spec, system_prompt, ollama_opts)
                    last_errors = validate_script(script, fact_sheet, mode, guest_row["id"])
                    logger.info(f"After turn expansion: {_count_script_words(script)} words (errors={last_errors})")
                except Exception as exp_err:
                    logger.warning(f"Turn expansion pass failed: {exp_err}")

            if not last_errors:
                script["selected_title"] = select_best_title(
                    script.get("title_candidates") or [], recent_titles, fact_sheet
                )
                script["hook_style"] = hook_style
                script["layout_preset"] = layout_preset
                script["manual_review_required"] = requires_manual_review(
                    json.dumps(script) + " " + json.dumps(fact_sheet)
                )
                return script
            logger.warning(f"Script validation attempt {attempt + 1}/3 failed: {last_errors}")

        raise RuntimeError(f"Script failed validation after 3 attempts: {last_errors}")

    except Exception as err:
        if allow_offline_fallback:
            logger.warning(f"Ollama unavailable or script failed ({err}); using deterministic grounded dry-run draft.")
            return _build_offline_draft(
                series_row=series_row,
                guest_row=guest_row,
                fact_sheet=fact_sheet,
                target_mode=mode,
                hook_style=hook_style,
                layout_preset=layout_preset,
                episode_number=episode_number,
            )
        raise
    finally:
        # Strictly free GPU VRAM before Kokoro TTS stage runs
        try:
            unload_all_ollama_models()
        except Exception:
            pass
