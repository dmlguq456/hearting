#!/usr/bin/env python3
"""Shared user-facing text: one catalog, English by default, Korean on request.

Language comes from the preference path Hearting already has
(`tools/fleet/config.py declared_language()`: `FLEET_NOW_LANG`, then
`fleet.json` `title_language`, then Claude's native `language` setting). With no
declaration the text is English; a Korean declaration (`ko`, `Korean`, `한국어`)
selects Korean; any other declared language also gets English because the
catalog carries only those two. No new setting exists.

Python callers use `translator()`; shell and JavaScript read the same data with
`python3 ui_text.py get <key> [name=value ...]` or by loading `messages.json`
directly (`{"messages": {key: {"en": ..., "ko": ...}}}`, `{name}` placeholders).
"""
from __future__ import annotations

import functools
import importlib.util
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CATALOG = HERE / "messages.json"
DEFAULT_LANGUAGE = "en"
LANGUAGES = ("en", "ko")
_KOREAN_NAMES = {"ko", "kor", "korean", "한국어", "한글"}
_ENGLISH_NAMES = {"en", "eng", "english", "영어"}


def _declared_language() -> str:
    """The operator's declared language through Fleet's single reader, or ''."""
    try:
        spec = importlib.util.spec_from_file_location(
            "_hearting_ui_fleet_config", HERE.parent / "fleet" / "config.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return str(module.declared_language() or "")
    except Exception:  # a missing or broken preference never blocks a screen
        return ""


def normalize(declared: str | None) -> str:
    name = (declared or "").strip().lower().replace("_", "-")
    if name in _KOREAN_NAMES or name.startswith("ko-"):
        return "ko"
    return DEFAULT_LANGUAGE


def language(declared: str | None = None) -> str:
    """`en` or `ko`; resolves the declared preference unless one is passed."""
    return normalize(_declared_language() if declared is None else declared)


def reply_line(message: str, declared: str | None = None) -> str:
    """One `reply.*` line naming the declared reply language; '' for none or English.

    Unlike screen text, any declared language counts: the line names it, in
    Korean for Korean and in English for the others. The name goes into model
    context as written, so it passes the other language settings' check (at most
    40 characters: letters, spaces, `_-`), whichever source it came from. A value
    the screens read as Korean (`ko_KR.UTF-8` too) is not written into the line,
    which says `한국어`, so it needs no check: the screen and the line agree.
    """
    name = (_declared_language() if declared is None else declared or "").strip()
    key = name.lower().replace("_", "-").replace(" ", "-")
    if not name or key in _ENGLISH_NAMES or key.startswith(("en-", "english-")):
        return ""
    lang = normalize(name)
    if lang != "ko" and (len(name) > 40 or not all(ch.isalpha() or ch in " _-" for ch in name)):
        return ""
    return text(message, lang, language="한국어" if lang == "ko" else name)


@functools.lru_cache(maxsize=1)
def _messages() -> dict:
    data = json.loads(CATALOG.read_text(encoding="utf-8"))
    return data["messages"]


def text(message: str, lang: str = DEFAULT_LANGUAGE, /, **fields) -> str:
    """One message in `lang`; a missing Korean entry falls back to English."""
    entry = _messages()[message]
    template = entry.get(lang) or entry[DEFAULT_LANGUAGE]
    # Korean `와`/`과` after a name follows the name's last sound (`기준 모델과`, `배치와`).
    if lang == "ko" and "{name}와" in template and "name" in fields:
        template = template.replace("{name}와", "{name}" + with_particle(fields["name"]))
    return template.format(**fields) if fields else template


def with_particle(word) -> str:
    """Korean `와`/`과` after `word`: `과` after a final consonant (batchim), else `와`."""
    last = str(word or "").rstrip()[-1:]
    return "과" if last and 0xAC00 <= ord(last) <= 0xD7A3 and (ord(last) - 0xAC00) % 28 else "와"


def translator(declared: str | None = None):
    """`t(key, **fields)` bound to the resolved language (resolve once per screen)."""
    lang = language(declared)

    def t(message: str, /, **fields) -> str:
        return text(message, lang, **fields)

    t.lang = lang
    return t


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    lang_override = None
    if "--lang" in args:
        at = args.index("--lang")
        lang_override = args[at + 1]
        del args[at:at + 2]
    if args[:1] == ["lang"]:
        print(language(lang_override))
        return 0
    if args[:1] == ["get"] and len(args) >= 2:
        fields = dict(item.split("=", 1) for item in args[2:] if "=" in item)
        try:
            print(text(args[1], language(lang_override), **fields))
        except KeyError as exc:
            print(f"ui_text: unknown key or field {exc}", file=sys.stderr)
            return 2
        return 0
    print("usage: ui_text.py [--lang en|ko] lang | get <key> [name=value ...]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
