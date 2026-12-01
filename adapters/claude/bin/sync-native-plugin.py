#!/usr/bin/env python3
"""Generate the Claude-native plugin projection for the portable harness.

Claude is the native runtime — skills/agents live at the repo-root SoT
directly (`adapters/claude/skills/`, `adapters/claude/agents/`), unlike
Codex which needs a sync-native-skills generator first. This is the
*first* Claude sync-native generator: it exists only to physically
materialize the plugin channel (Claude Code plugin installs are
self-contained — a plugin cannot reference `../` outside its own root,
so all content must be copied in, not symlinked).

Mirrors `adapters/codex/bin/sync-native-plugin.py` (const block /
`plugin_json`+`marketplace_json` literals / `write_json` / `sync()` /
`check()`+`check_file()` / `main()`), extended: Codex's generator carries
skills only; this one carries skills + agents + two self-contained hooks
and hooks.json.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tools"))
import harness_manifest

# S-5d (owner-supervisor-liveness, core/OPERATIONS.md §5.10): enforce the
# generated-plugin-JSON mode invariant on every write rather than trusting
# the platform default, since it is umask-dependent and has been observed
# drifting off 0644 across regenerate cycles.
JSON_MODE = 0o644


ROOT = Path(__file__).resolve().parents[3]
ADAPTER = ROOT / "adapters" / "claude"
PLUGIN_NAME = "hearting-claude"
MARKETPLACE_ROOT = ADAPTER / "plugin-marketplace"
MARKETPLACE = MARKETPLACE_ROOT / ".claude-plugin" / "marketplace.json"
PLUGIN_ROOT = MARKETPLACE_ROOT / "plugins" / PLUGIN_NAME
# The red-emphasis mod: its source stays at `adapters/claude/mods/emphasis-color/` (like
# `skills/` and `hooks/`); its own marketplace, `hearting-mods`, is generated, so the generator
# copies the three files and `--check` compares them. It is a separate marketplace from
# `hearting` so that `hearting install --runtime claude --plugin` (which registers `hearting` at
# a numbered release path) can never re-point it. The user turns the mod on in Claude's
# settings; this never does.
MOD_NAME = "hearting-emphasis-color"
MOD_MARKET_NAME = "hearting-mods"
MOD_SOURCE = ADAPTER / "mods" / "emphasis-color"
MOD_MARKET_ROOT = ADAPTER / "mods-marketplace"
MOD_MARKETPLACE = MOD_MARKET_ROOT / ".claude-plugin" / "marketplace.json"
MOD_ROOT = MOD_MARKET_ROOT / "plugins" / MOD_NAME
MOD_DESCRIPTION = "Draws **strong** spans of Claude answers in red."
MOD_FILES = (".claude-plugin/plugin.json", "hooks/hooks.json", "hooks/register.js")
SKILLS = ADAPTER / "skills"
# Stage skills stay in adapters/claude/skills (workers read them by path) but are not
# copied into the plugin, so they never enter the main session's skill list.
HIDDEN = harness_manifest.main_hidden_skill_names(harness_manifest.load(ROOT / "harness-manifest.json"))


def plugin_skill_sources() -> list[Path]:
    return [skill for skill in sorted(SKILLS.glob("*/SKILL.md")) if skill.parent.name not in HIDDEN]
AGENTS = ADAPTER / "agents"
HOOKS_SOURCE = ROOT / "hooks"
UTILITIES_SOURCE = ROOT / "utilities"
UTIL_BUNDLE = ["agent-home.sh", "artifact-root.sh", "artifact_root_selection.py", "artifact_identity.py"]

# The two kept write gates, plus non-blocking spec read observations and sync nudges.
HOOK_ADOPT = [
    "core-write-guard.py",
    "spec-read-marker.sh",
    "spec-sync-nudge.sh",
    "session-tidy-idle.py",
]

# Same-directory helper modules a HOOK_ADOPT script imports/execs at runtime
# (`$SCRIPT_DIR/<helper>`). Copied alongside their owning hook so the plugin
# cache is self-contained, but never registered as their own hooks.json event
# — they have no independent PreToolUse/PostToolUse binding of their own.
HOOK_HELPER_FILES = []

# event/matcher/shell taken verbatim from adapters/claude/settings.json registration.
_HOOK_EVENTS = {
    "core-write-guard.py": "PreToolUse",
    "spec-read-marker.sh": "PostToolUse",
    "spec-sync-nudge.sh": "PostToolUse",
    "session-tidy-idle.py": "Stop",
}
_HOOK_MATCHERS = {
    "core-write-guard.py": "Edit|Write|MultiEdit|NotebookEdit",
    "spec-read-marker.sh": "Read",
    "spec-sync-nudge.sh": "Edit|Write|MultiEdit",
    "session-tidy-idle.py": "*",
}
_HOOK_SHELLS = {
    "core-write-guard.py": "python3",
    "spec-read-marker.sh": "sh",
    "spec-sync-nudge.sh": "bash",
    "session-tidy-idle.py": "python3",
}
def plugin_json() -> dict:
    return {
        "name": PLUGIN_NAME,
        "description": (
            "Portable agent harness (skills/agents/hooks/.mcp.json/bin) projected for "
            "Claude Code — see PRD .agent_reports/spec/harness-installer/prd.md."
        ),
        "author": {
            "name": "hearting",
        },
    }


def marketplace_json() -> dict:
    return {
        "name": "hearting",
        "owner": {
            "name": "hearting",
        },
        "plugins": [
            {
                "name": PLUGIN_NAME,
                "source": f"./plugins/{PLUGIN_NAME}",
                "description": (
                    "Portable agent harness — skills/agents/hooks projection for Claude Code."
                ),
            },
        ],
    }


def mod_marketplace_json() -> dict:
    return {
        "name": MOD_MARKET_NAME,
        "owner": {
            "name": "hearting",
        },
        "plugins": [
            {
                "name": MOD_NAME,
                "source": f"./plugins/{MOD_NAME}",
                "description": MOD_DESCRIPTION,
            },
        ],
    }


def hooks_json() -> dict:
    """hooks/hooks.json — wrapped under a top-level "hooks" key (plugin schema,
    verified against current Claude Code docs: code.claude.com/docs/en/
    plugins-reference — differs from the flat settings.json shape). Each
    adopted hook registers on its settings.json event (PreToolUse/PostToolUse)
    with its settings.json matcher, path rebased to ${CLAUDE_PLUGIN_ROOT}.
    State-writing hooks resolve the installed harness identity through the
    bundled `agent-home.sh`; marker state itself follows the shared state-root
    resolver. The plugin data directory is not an alternate state root.
    Event/hook ordering follows `HOOK_ADOPT` for determinism (dict insertion
    order = output order).
    """
    events: dict[str, list] = {}
    for name in HOOK_ADOPT:
        command = f'{_HOOK_SHELLS[name]} "${{CLAUDE_PLUGIN_ROOT}}/hooks/{name}"'
        events.setdefault(_HOOK_EVENTS[name], []).append(
            {
                "matcher": _HOOK_MATCHERS[name],
                "hooks": [{"type": "command", "command": command}],
            }
        )
    return {"hooks": events}


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as handle:
            temporary = Path(handle.name)
            handle.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(JSON_MODE)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass



def sync_portable_bundle() -> None:
    expected = harness_manifest.portable_bundle_files(ROOT)
    for output_root in (PLUGIN_ROOT / "capabilities", PLUGIN_ROOT / "core", PLUGIN_ROOT / "roles", PLUGIN_ROOT / "adapters"):
        if output_root.exists():
            shutil.rmtree(output_root)
    for source in expected:
        destination = PLUGIN_ROOT / source.relative_to(ROOT)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)


def check_portable_bundle(stale: list[str]) -> None:
    expected = harness_manifest.portable_bundle_files(ROOT)
    expected_targets = {PLUGIN_ROOT / source.relative_to(ROOT) for source in expected}
    for source in expected:
        target = PLUGIN_ROOT / source.relative_to(ROOT)
        if not target.is_file() or target.read_bytes() != source.read_bytes():
            stale.append(str(target.relative_to(ROOT)))
    for section in ("capabilities", "core", "roles", "adapters"):
        tree = PLUGIN_ROOT / section
        if tree.exists():
            for target in tree.rglob("*"):
                if target.is_file() and target not in expected_targets:
                    stale.append(str(target.relative_to(ROOT)))

def _present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _remove(path: Path) -> None:
    """Remove a folder without following links in or to it; a link or a file is just unlinked."""
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path, ignore_errors=True)


def _mod_folders() -> Path:
    """Make the marketplace root, the list's folder and the copies' folder real folders before any
    write, so the generator never writes through a hand-made link into another folder."""
    for folder in (MOD_MARKET_ROOT, MOD_MARKETPLACE.parent, MOD_ROOT.parent):
        if not _present(folder):
            folder.mkdir()
        if folder.is_symlink() or not folder.is_dir():
            raise SystemExit(f"Claude emphasis mod folder is a link or not a folder: {folder}; "
                             "replace it with a plain folder (or remove it) and run the generator again")
    return MOD_ROOT.parent


def _reclaim(plugins: Path) -> None:
    """Take back the `.new.`/`.old.` folders an interrupted run left: when the plugin is missing, the
    old copy goes back in place first, so this run's own failure still leaves a plugin."""
    for entry in sorted(plugins.iterdir()):
        retired = entry.name.startswith(f".{MOD_NAME}.old.")
        if not retired and not entry.name.startswith(f".{MOD_NAME}.new."):
            continue
        kept = entry / MOD_NAME
        if retired and not entry.is_symlink() and not _present(MOD_ROOT) and kept.is_dir() and not kept.is_symlink():
            os.replace(kept, MOD_ROOT)
        _remove(entry)


def sync_mod() -> None:
    """Build the plugin copy beside its final place, swap it in, and list it last, so a failure
    never leaves a half-empty plugin that the marketplace list advertises. The old copy goes only
    once a copy is in place; if it cannot go back, its `.old.` folder stays for the next run."""
    for relative in MOD_FILES:
        source = MOD_SOURCE / relative
        if source.is_symlink() or not source.is_file():
            raise SystemExit(f"Claude emphasis mod file is missing or not a regular file: {source}")
    plugins = _mod_folders()
    _reclaim(plugins)
    staging = Path(tempfile.mkdtemp(prefix=f".{MOD_NAME}.new.", dir=plugins))
    retired: Path | None = None
    try:
        staging.chmod(0o755)  # mkdtemp makes it 0700; the folder a Claude install copies should look like any other
        for relative in MOD_FILES:
            destination = staging / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(MOD_SOURCE / relative, destination)
        if _present(MOD_ROOT):
            retired = Path(tempfile.mkdtemp(prefix=f".{MOD_NAME}.old.", dir=plugins))
            os.replace(MOD_ROOT, retired / MOD_NAME)
        os.replace(staging, MOD_ROOT)
    finally:
        if retired is not None and not _present(MOD_ROOT):
            try:
                os.replace(retired / MOD_NAME, MOD_ROOT)
            except OSError:
                print(f"kept the previous plugin copy in {retired}; the next run puts it back", file=sys.stderr)
        _remove(staging)
        if retired is not None and _present(MOD_ROOT):
            _remove(retired)
    write_json(MOD_MARKETPLACE, mod_marketplace_json())


def check_mod(stale: list[str]) -> None:
    """Three regular files and the list, nothing else: a link or an unexpected file is stale
    (a bytecode cache is not)."""
    expected = {MOD_ROOT / relative for relative in MOD_FILES} | {MOD_MARKETPLACE}
    for relative in MOD_FILES:
        source, target = MOD_SOURCE / relative, MOD_ROOT / relative
        if (source.is_symlink() or not source.is_file() or target.is_symlink() or not target.is_file()
                or target.read_bytes() != source.read_bytes()):
            stale.append(str(target.relative_to(ROOT)))
    check_file(MOD_MARKETPLACE, json.dumps(mod_marketplace_json(), indent=2, ensure_ascii=False) + "\n", stale)
    if MOD_MARKET_ROOT.is_symlink():
        stale.append(str(MOD_MARKET_ROOT.relative_to(ROOT)))
        return
    for directory, subdirectories, files in os.walk(MOD_MARKET_ROOT):
        for name in subdirectories + files:
            target = Path(directory) / name
            if target.is_symlink() or not (target.is_dir() or target.is_file()):  # a link (even `__pycache__`), a FIFO
                stale.append(str(target.relative_to(ROOT)))
            elif target.is_file() and target not in expected and not _bytecode_cache(target):
                stale.append(str(target.relative_to(ROOT)))
        subdirectories[:] = [name for name in subdirectories if name != "__pycache__"]


def sync() -> None:
    if not SKILLS.exists():
        raise SystemExit(f"Claude native skills are missing: {SKILLS}")
    if not AGENTS.exists():
        raise SystemExit(f"Claude native agents are missing: {AGENTS}")
    for name in UTIL_BUNDLE:
        if not (UTILITIES_SOURCE / name).exists():
            raise SystemExit(f"Claude native utility is missing: {UTILITIES_SOURCE / name}")

    write_json(PLUGIN_ROOT / ".claude-plugin" / "plugin.json", plugin_json())
    write_json(MARKETPLACE, marketplace_json())

    plugin_skills = PLUGIN_ROOT / "skills"
    if plugin_skills.exists() or plugin_skills.is_symlink():
        shutil.rmtree(plugin_skills)
    shutil.copytree(SKILLS, plugin_skills, ignore=shutil.ignore_patterns(*sorted(HIDDEN)))

    plugin_agents = PLUGIN_ROOT / "agents"
    if plugin_agents.exists() or plugin_agents.is_symlink():
        shutil.rmtree(plugin_agents)
    shutil.copytree(AGENTS, plugin_agents)

    plugin_hooks = PLUGIN_ROOT / "hooks"
    if plugin_hooks.exists() or plugin_hooks.is_symlink():
        shutil.rmtree(plugin_hooks)
    plugin_hooks.mkdir(parents=True)
    for name in HOOK_ADOPT:
        shutil.copy2(HOOKS_SOURCE / name, plugin_hooks / name)
    for name in HOOK_HELPER_FILES:
        shutil.copy2(HOOKS_SOURCE / name, plugin_hooks / name)
    write_json(plugin_hooks / "hooks.json", hooks_json())

    plugin_utils = PLUGIN_ROOT / "utilities"
    if plugin_utils.exists() or plugin_utils.is_symlink():
        shutil.rmtree(plugin_utils)
    plugin_utils.mkdir(parents=True)
    for name in UTIL_BUNDLE:
        shutil.copy2(UTILITIES_SOURCE / name, plugin_utils / name)
    sync_portable_bundle()
    sync_mod()


def check_file(path: Path, expected: str, stale: list[str]) -> None:
    if path.is_symlink() or not path.is_file() or path.read_text(encoding="utf-8") != expected:
        stale.append(str(path.relative_to(ROOT)))
        return
    # Git preserves the executable bit for regular files, not group/other
    # write bits selected by the checkout umask or filesystem mount.
    if stat.S_IMODE(path.stat().st_mode) & 0o111:
        stale.append(str(path.relative_to(ROOT)) + " (mode)")


def _bytecode_cache(path: Path) -> bool:
    """A `__pycache__` directory or `.pyc`/`.pyo` file that importing the
    projected hooks/utilities (a local test run) leaves behind. Git ignores
    it and a release is `git archive`, so it is never part of the projection
    and never stale (2026-09-10: every suite run failed --check on it)."""

    return path.name == "__pycache__" or path.suffix in {".pyc", ".pyo"}


def check() -> int:
    stale: list[str] = []
    check_portable_bundle(stale)
    check_mod(stale)

    check_file(
        PLUGIN_ROOT / ".claude-plugin" / "plugin.json",
        json.dumps(plugin_json(), indent=2, ensure_ascii=False) + "\n",
        stale,
    )
    check_file(
        MARKETPLACE,
        json.dumps(marketplace_json(), indent=2, ensure_ascii=False) + "\n",
        stale,
    )
    check_file(
        PLUGIN_ROOT / "hooks" / "hooks.json",
        json.dumps(hooks_json(), indent=2, ensure_ascii=False) + "\n",
        stale,
    )

    # skills: per-skill SKILL.md byte-compare + excess-file detection.
    expected_skills = {
        PLUGIN_ROOT / "skills" / skill.relative_to(SKILLS) for skill in plugin_skill_sources()
    }
    for skill in plugin_skill_sources():
        plugin_skill = PLUGIN_ROOT / "skills" / skill.relative_to(SKILLS)
        if not plugin_skill.exists() or plugin_skill.read_bytes() != skill.read_bytes():
            stale.append(str(plugin_skill.relative_to(ROOT)))
    plugin_skills_dir = PLUGIN_ROOT / "skills"
    if plugin_skills_dir.exists():
        for path in sorted(plugin_skills_dir.glob("*/SKILL.md")):
            if path not in expected_skills:
                stale.append(str(path.relative_to(ROOT)))

    # agents: single-level *.md files, byte-compare + excess-file detection.
    expected_agents = {PLUGIN_ROOT / "agents" / p.name for p in AGENTS.glob("*.md")}
    for agent_file in sorted(AGENTS.glob("*.md")):
        plugin_agent = PLUGIN_ROOT / "agents" / agent_file.name
        if not plugin_agent.exists() or plugin_agent.read_bytes() != agent_file.read_bytes():
            stale.append(str(plugin_agent.relative_to(ROOT)))
    plugin_agents_dir = PLUGIN_ROOT / "agents"
    if plugin_agents_dir.exists():
        for path in sorted(plugin_agents_dir.glob("*.md")):
            if path not in expected_agents:
                stale.append(str(path.relative_to(ROOT)))

    # hooks: adopted set + unregistered same-directory helper files (hooks.json
    # checked separately above).
    expected_hooks = {PLUGIN_ROOT / "hooks" / name for name in HOOK_ADOPT + HOOK_HELPER_FILES}
    for name in HOOK_ADOPT + HOOK_HELPER_FILES:
        src_hook = HOOKS_SOURCE / name
        plugin_hook = PLUGIN_ROOT / "hooks" / name
        if not plugin_hook.exists() or plugin_hook.read_bytes() != src_hook.read_bytes():
            stale.append(str(plugin_hook.relative_to(ROOT)))
    plugin_hooks_dir = PLUGIN_ROOT / "hooks"
    if plugin_hooks_dir.exists():
        for path in sorted(plugin_hooks_dir.glob("*")):
            if path.name == "hooks.json" or _bytecode_cache(path):
                continue
            if path not in expected_hooks:
                stale.append(str(path.relative_to(ROOT)))

    # utilities: bundled shared scripts, byte-compare + excess-file detection.
    expected_utils = {PLUGIN_ROOT / "utilities" / name for name in UTIL_BUNDLE}
    for name in UTIL_BUNDLE:
        src_util = UTILITIES_SOURCE / name
        plugin_util = PLUGIN_ROOT / "utilities" / name
        if not plugin_util.exists() or plugin_util.read_bytes() != src_util.read_bytes():
            stale.append(str(plugin_util.relative_to(ROOT)))
    plugin_utils_dir = PLUGIN_ROOT / "utilities"
    if plugin_utils_dir.exists():
        for path in sorted(plugin_utils_dir.glob("*")):
            if _bytecode_cache(path):
                continue
            if path not in expected_utils:
                stale.append(str(path.relative_to(ROOT)))

    if stale:
        print("Claude native plugin projection is stale:", file=sys.stderr)
        for item in stale:
            print(f"  {item}", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="verify generated projection")
    args = parser.parse_args()

    if args.check:
        return check()
    sync()
    print(f"generated Claude native plugin projection at {PLUGIN_ROOT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
