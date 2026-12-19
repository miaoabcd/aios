"""Subscription Gemini model IDs and the native Linux file-backed login."""

import os
from pathlib import Path

ORIGIN = "https://daily-cloudcode-pa.googleapis.com"
HOSTS = (ORIGIN.removeprefix("https://"), "www.googleapis.com", "oauth2.googleapis.com")
LEVELS = ("low", "medium", "high", "xhigh")
MODELS = {
    "gemini-4-neon": LEVELS,
    "gemini-4-carbon": LEVELS[:-1],
    "gemini-4-hydrogen": LEVELS,
}
LOGIN_FILES = (
    ".config/antigravity/credential-user-scope",
    ".gemini/antigravity-cli/antigravity-oauth-token-unified",
    ".gemini/antigravity-cli/antigravity-oauth-token-unified-session",
)


def login_home() -> Path:
    return Path(os.environ.get("AIOS_AGY_LOGIN_HOME") or Path.home())


def model_choices(allowed: frozenset[str]) -> list[str]:
    return [m for m in MODELS if not allowed or m in allowed]


def model_id(allowed: frozenset[str], model: str | None, effort: str | None) -> str:
    # Resolve a concrete listed variant. Never inherit the interactive user's model.
    candidates = model_choices(allowed)
    base = model or next(iter(candidates), None)
    level = effort or "medium"
    if not base or base not in candidates or level not in MODELS.get(base, ()):
        raise ValueError("Unsupported Gemini subscription model or effort")
    return f"{base}-{level}"
