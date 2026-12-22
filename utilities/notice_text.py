#!/usr/bin/env python3
"""Fixed headings and instructions Hearting puts into a session, in the user's language.

The words live in ``tools/i18n/messages.json``. The English literal at each call is
the fallback, so a delivery never fails over its words. Identifiers, commands and
receipt lines are passed as fields or stay outside the template. A reader that
compares delivered text takes every language (``forms``).
"""
from __future__ import annotations

import sys
from pathlib import Path

LANGUAGES = ("en", "ko")
_CATALOG_DIR = str(Path(__file__).resolve().parents[1] / "tools" / "i18n")


def _ui():
    if _CATALOG_DIR not in sys.path:
        sys.path.append(_CATALOG_DIR)
    import ui_text
    return ui_text


def language() -> str:
    """``en`` or ``ko`` from the declared preference; ``en`` when it cannot be read."""
    try:
        return _ui().language()
    except Exception:  # noqa: BLE001 -- a broken preference never blocks a delivery
        return "en"


def languages() -> tuple[str, ...]:
    """Every language, the declared one first: the order a reader tries sent wordings in."""
    current = language()
    return (current, *(other for other in LANGUAGES if other != current))


def text(key: str, english: str, lang: str | None = None, /, **fields) -> str:
    """The message ``key`` in ``lang`` (default: the declared language)."""
    try:
        return _ui().text(key, lang or language(), **fields)
    except Exception:  # noqa: BLE001 -- an unreadable catalog keeps the English form
        return english.format(**fields) if fields else english


def forms(key: str, english: str, /, **fields) -> tuple[str, ...]:
    """Every language's rendering of ``key``, for a reader matching sent text."""
    return tuple(dict.fromkeys(text(key, english, lang, **fields) for lang in LANGUAGES))
