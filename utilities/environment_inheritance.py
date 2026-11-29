"""What a process Hearting starts on the caller's behalf takes over from the caller.

One rule for every such start: the registered workers (`dispatch_headless_main`
re-exports it for the three wrappers and the Codex same-attempt respawn), the
dispatch summary owner whose title refresh runs a model, the Claude capacity
probe, the prior-art scan's model at work start, and the sealed-cycle review and
campaign-title model. It stays this small, with nothing but `os`, so a light path
such as the usage check pays nothing for loading it.

`HEARTING_SHELL_*` (the session-shell window host's socket and token, its display
state and descriptors) belongs to the one window a person works in; whatever is
started from that window sends it no events and paints no status line as if it
were that window. `AGENT_DISPATCH_BROKER_*` are the retired broker bindings.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping

NOT_INHERITED_PREFIXES = ("AGENT_DISPATCH_BROKER_", "HEARTING_SHELL_")
# The Claude window's red-emphasis mod (session-shell/entry.py adds one cache folder to `CLAUDE_CODE_PLUGIN_DIRS`) stays with that window.
WINDOW_MOD = re.compile(r"emphasis-color-[0-9a-f]{16}")


def window_mod_root(environ: Mapping[str, str]) -> str:
    """The cache folder that holds the window's mod copies."""
    cache = environ.get("XDG_CACHE_HOME") or os.path.join(environ.get("HOME") or os.path.expanduser("~"), ".cache")
    return os.path.join(cache, "hearting", "session-shell", "mods")


def without_window_mod(environ: Mapping[str, str]) -> dict[str, str]:
    """A copy of `environ` without exactly the folder the shell added (`<root>/emphasis-color-<hash16>`); other entries keep their order."""
    env = dict(environ)
    root = window_mod_root(env)
    entries = env.get("CLAUDE_CODE_PLUGIN_DIRS", "").split(":")
    kept = [d for d in entries if not (os.path.dirname(d) == root and WINDOW_MOD.fullmatch(os.path.basename(d)))]
    if kept != entries:
        env["CLAUDE_CODE_PLUGIN_DIRS"] = ":".join(kept)
        if not any(kept):
            del env["CLAUDE_CODE_PLUGIN_DIRS"]
    return env


def inherited_environment(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """A new dict of `environ` (default `os.environ`) without `NOT_INHERITED_PREFIXES` and the window's mod folder."""
    environ = os.environ if environ is None else environ
    return without_window_mod({key: value for key, value in environ.items() if not key.startswith(NOT_INHERITED_PREFIXES)})
