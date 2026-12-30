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


# The line above a delivery's own text says to the person what happened (`dispatch_session_sweep.delivery_first_line`);
# a run's notice carries its own (`session_notice.HEADLINE`). Everything under it is the text as it was before the line,
# so a reader of sent text looks under it, and a text sent without one reads the same.
_OPENINGS = (("notice.headline.opening", "Hearting notice — "), ("notice.headline.batch_opening", "Hearting notices — "))


def first_line_openings() -> tuple[str, ...]:
    """What such a line begins with, in every language."""
    return tuple(form for key, english in _OPENINGS for form in forms(key, english))


def under_first_line(sent: str) -> str:
    """``sent`` less the line it opens with; itself when it has none."""
    line, newline, rest = sent.partition("\n")
    return rest if newline and line.startswith(first_line_openings()) else sent


def first_line_of(sent: str) -> str:
    """The line ``sent`` opens with (:func:`under_first_line`), or ""."""
    rest = under_first_line(sent)
    return "" if rest is sent else sent[:len(sent) - len(rest) - 1]


def headed(header: str, text: str) -> str:
    """``text`` under a carrier's own ``header``, its first line still first."""
    line = first_line_of(text)
    return (line + "\n" if line else "") + header + "\n\n" + under_first_line(text)


CARRIER_BYTES = 16 * 1024       # what one queue message or one pending peer row holds


def with_first_line(line: str, body: str, limit: int = CARRIER_BYTES - 1024) -> str:
    """``body`` under ``line``; ``body`` as it is when there is no line, or when only the line would take it past
    ``limit`` bytes (by default a carrier's message less what the carrier adds): no line keeps a delivery from going."""
    shown = f"{line}\n{body}" if line else body
    return body if len(shown.encode("utf-8")) > limit and len(body.encode("utf-8")) <= CARRIER_BYTES else shown
