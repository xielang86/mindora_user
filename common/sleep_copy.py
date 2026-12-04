"""Select reviewed sleep phrasing while retaining the facts produced by rules."""
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
import logging
from pathlib import Path

from common.languages import normalize_language

WEEK_SECONDS = 7 * 86400
WEEKLY_HISTORY_LIMIT = 8
CATALOG = Path(__file__).resolve().parents[1] / "data" / "sleep_copy.json"
ANALYSIS_TEXT_SLOTS = {
    "analysis_overview": {"sleep_insight": ("home_summary", "description")},
    "analysis_sleep_day": {"sleep_scenarios": ("sleep_scenarios", "description")},
    "analysis_sleep_week": {"sleep_trends": ("trend7", "description")},
    "analysis_sleep_month": {"sleep_trends": ("trend30", "description")},
    "analysis_explore": {
        "header_summary": ("greeting", "intro_text"),
        "onset_efficiency": ("onset", "description"),
        "sleep_structure": ("architecture", "description"),
        "night_fluctuation": ("intervention", "description"),
        "scene_preference": ("scene_preference", "description"),
        "sleep_advice": ("advice", "description"),
    },
}


@lru_cache(maxsize=1)
def _catalog():
    try:
        with CATALOG.open(encoding="utf-8") as stream:
            return json.load(stream)
    except (OSError, ValueError) as error:
        logging.warning("Sleep copy catalog unavailable: %s", error)
        return {}


def _preferences(profile):
    details = profile.profile
    health = profile.sleep_health
    coacher = (getattr(details, "coacher", None) or "").strip().casefold()
    tone = {"direct": "brief", "concise": "brief", "简洁": "brief", "直接": "brief",
            "gentle": "gentle", "温柔": "gentle", "鼓励": "gentle"}.get(coacher, "neutral")
    quality = (getattr(health, "sleep_quality", None) or "").strip().casefold()
    difficulty = {"very poor": "ongoing", "很差": "ongoing", "very bad": "ongoing",
                  "poor": "mild", "bad": "mild", "较差": "mild", "不好": "mild"}.get(quality, "any")
    gender = (getattr(details, "gender", None) or "").strip().casefold()
    gender = {"female": "female", "male": "male", "女": "female", "男": "male"}.get(gender, "any")
    goal = (getattr(health, "improvement_goal", None) or "").casefold()
    goal = next((key for key, markers in (
        ("regularity", ("规律", "regular", "schedule")),
        ("winddown", ("入睡", "放松", "fall asleep", "relax")),
        ("tracking", ("记录", "track")),
    ) if any(marker in goal for marker in markers)), "any")
    return {"tone": tone, "difficulty": difficulty, "gender": gender, "goal": goal}


def variants(uid, profile, slot, language, facts, now, *, limit=1):
    """Stable choices for a user and week. The fact text is inserted verbatim."""
    if not facts or not facts.strip():
        return []
    entry = _catalog().get(slot)
    if not entry:
        return []
    options = entry["variants"][normalize_language(language)]
    prefs = _preferences(profile)
    # Gender never changes the advice or factual content. Ineligible variants
    # are skipped rather than inferring gender or a severity category.
    allowed = [option for option in options
               if option["gender"] in {"any", prefs["gender"]}
               and option["difficulty"] in {"any", prefs["difficulty"]}]
    if not allowed:
        return []
    def match_score(option):
        return sum(option[key] == value and value != "any" for key, value in prefs.items())

    best = max(map(match_score, allowed))
    # Rotate through near-matches as well, so weekly selection can use the bank.
    ranked = [option for option in allowed if match_score(option) >= best - 1]
    salt = hashlib.sha256(f"{uid}:{slot}:{language}".encode()).digest()
    week = datetime.fromtimestamp(now, timezone.utc).date().toordinal() // 7
    start = (int.from_bytes(salt[:4], "big") + week) % len(ranked)
    ordered = ranked[start:] + ranked[:start]
    return [item["text"].replace("{facts}", facts) for item in ordered[:limit]]


def apply_analysis_copy(uid, profile, request_type, language, data, *, now):
    """Decorate only text fields; scores, dates, and absent modules stay intact."""
    for key, (slot, field) in ANALYSIS_TEXT_SLOTS.get(request_type, {}).items():
        module = data.get(key)
        if isinstance(module, dict) and isinstance(module.get(field), str):
            choices = variants(uid, profile, slot, language, module[field], now)
            if choices:
                module[field] = choices[0]
    if request_type == "analysis_sleep_day":
        for stage in (data.get("stage_insights") or {}).values():
            if isinstance(stage, dict) and isinstance(stage.get("description"), str):
                choices = variants(uid, profile, "stage_insights", language, stage["description"], now)
                if choices:
                    stage["description"] = choices[0]


def recent_copy(profile, language, now, *, limit=8):
    """Bounded previous-week wording examples, never inputs to factual rules."""
    previous = []
    advice = profile.bedtime_advice
    if advice and advice.language == language and now - WEEK_SECONDS <= advice.generated_at <= now:
        previous.append((advice.generated_at, "bedtime_advice", advice.content))
    for item in profile.weekly_sleep_copy:
        if item.language == language and now - WEEK_SECONDS <= item.attempted_at <= now:
            previous.extend((item.attempted_at, key, text) for key, text in (
                ("weekly_summary", item.summary), ("bedtime_advice", item.advice),
            ) if text)
    insight = profile.sleep_insight
    if insight and insight.language == language and now - WEEK_SECONDS <= (insight.generated_at or 0) <= now:
        for key in ("greeting", "onset", "architecture", "intervention", "scene_preference"):
            module = getattr(insight, key)
            if module.visible and module.content.strip():
                previous.append((insight.generated_at, key, module.content))
    for request_type, reports in (profile.analysis_reports or {}).items():
        for report in reports:
            if report.language != language or not now - WEEK_SECONDS <= report.generated_at <= now:
                continue
            for module_key, (_, field) in ANALYSIS_TEXT_SLOTS.get(request_type, {}).items():
                module = report.modules.get(module_key)
                text = module.get(field) if isinstance(module, dict) else None
                if isinstance(text, str) and text.strip():
                    previous.append((report.generated_at, module_key, text))
    distinct = {}
    for _, module, text in sorted(previous, reverse=True):
        distinct.setdefault(text.strip()[:220], module)
    return [{"section": module, "text": text} for text, module in list(distinct.items())[:limit]]
