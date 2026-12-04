"""Language selection for account preferences and sleep content."""
import json
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from user_profile import UserProfile


def _key(language: str) -> str:
    return language.strip().lower().replace("_", "-")


_config_path = Path(__file__).resolve().parents[1] / "data" / "languages.json"
with _config_path.open(encoding="utf-8") as _file:
    _config = json.load(_file)
DEFAULT_LANGUAGE = _config["default"]
_supported = set(_config["supported"])
if DEFAULT_LANGUAGE not in _supported or not set(_config["aliases"].values()) <= _supported:
    raise ValueError("Invalid language configuration")
_codes = {_key(code): code for code in _supported}
_codes.update({_key(alias): code for alias, code in _config["aliases"].items()})


def normalize_language(language: str | None) -> str:
    key = _key(language or "")
    if key in _codes:
        return _codes[key]
    return _codes.get(key.split("-", 1)[0], DEFAULT_LANGUAGE)


def stored_account_language(profile: "UserProfile | None") -> str | None:
    if profile is None or profile.profile is None:
        return None
    language = (profile.profile.language or "").strip()
    # Older servers serialized their zh-CN model default even with no selection.
    # New explicit selections are persisted using the canonical code.
    return normalize_language(language) if language and language != "zh-CN" else None


def account_language(profile: "UserProfile | None") -> str:
    return stored_account_language(profile) or DEFAULT_LANGUAGE
