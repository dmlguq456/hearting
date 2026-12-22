"""`hearting connect` / `hearting disconnect`: which agent CLIs Hearting may give work to, and Herdr.

Connected means one thing, the existing `harnesses.enabled` list. Installed and signed in are
readings, not settings: `probe` asks the CLIs, and no login value is read. Runtime activation
asks none, so a first install narrows its new policy file here, after activation (`first`).

Herdr has a line of its own under the table. Connected there means Hearting's previous-conversation
key is in Herdr's settings; connecting also has Herdr start at boot.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unicodedata

import dispatch_settings
import fleet_config
import herdr_integration
import routing_config

RUNTIMES = routing_config.RUNTIMES
LOGIN = {"claude": "claude auth login", "codex": "codex login", "opencode": "opencode auth login"}
# One tint per harness that reads on a dark and on a light terminal; the marks use the terminal's own colors.
TINT = {"claude": "38;5;173", "codex": "38;5;104", "opencode": "38;5;67"}
GOOD, BAD, DIM, BOLD = "32", "31", "2", "1"
COLUMNS = (12, 14, 12)   # both tables, so their columns stand under each other
HERDR_INSTALL = "curl -fsSL https://herdr.dev/install.sh | sh"


def _signed_in(name: str):
    """Dispatch's own login check of one CLI: True, False, or None when it gave no answer."""
    try:
        path = Path(__file__).resolve().parents[2] / "utilities" / "nested-dispatch-eligibility.py"
        spec = importlib.util.spec_from_file_location("hearting_harness_login_check", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        ok, reason = module.auth_check(name, Path.home())
    except Exception:  # noqa: BLE001 -- a check that cannot run never stops an install
        return None
    return True if ok else False if reason == "auth-unavailable" else None


def _version(name: str) -> str:
    try:
        done = subprocess.run([name, "--version"], text=True, capture_output=True, check=False,
                              stdin=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    found = re.search(r"\d+(?:\.\d+)+[\w.+-]*", done.stdout)
    return found.group(0) if found else ""


def probe(names=RUNTIMES) -> dict:
    """Whether each CLI is here and signed in, read side by side; no login value is read."""
    found = [name for name in names if shutil.which(name)]
    with ThreadPoolExecutor(max_workers=max(1, 2 * len(found))) as pool:
        login = {name: pool.submit(_signed_in, name) for name in found}
        version = {name: pool.submit(_version, name) for name in found}
        return {name: {"installed": name in login,
                       "version": version[name].result() if name in login else "",
                       "signed_in": login[name].result() if name in login else None}
                for name in names}


def connected() -> list[str]:
    """The harnesses the next assignment may use: `harnesses.enabled` of the applied policy."""
    module = dispatch_settings._defaults_module()
    return [name for name in RUNTIMES if name in module.current_enabled_harnesses()]


def render(enabled) -> str:
    enabled = [name for name in RUNTIMES if name in enabled]
    if not enabled:
        raise ValueError("routing config requires at least one enabled runtime")
    peers = [name for name in enabled if name != "opencode"]
    opencode = ["opencode"] if "opencode" in enabled else []

    def inline(values):
        return "[" + ", ".join(values) + "]"

    lines = [
        "# User-owned Hearting routing policy. Install/update never overwrites this file.",
        "schema_version: 3",
        "harnesses:",
        f"  enabled: {inline(enabled)}",
        "profiles:",
    ]
    for profile in ("deep", "balanced-deep", "balanced", "light", "mini"):
        light = profile in {"balanced", "light", "mini"}
        if not peers:
            # OpenCode-only: nothing to recommend against, every profile uses it.
            primary, last_resort = opencode, []
        else:
            # Deep work never reaches OpenCode; balanced-deep keeps it only as a
            # last resort; balanced/light/mini treat it as a peer.
            primary = peers + opencode if light else peers
            last_resort = opencode if profile == "balanced-deep" else []
        lines += [
            f"  {profile}:",
            f"    primary: {inline(primary)}",
            f"    relief: {inline([])}",
            f"    last_resort: {inline(last_resort)}",
            f"    promote_relief_below: 0",
        ]
    lines += [
        "allocation:",
        "  strategy: balanced",
        "  window: 30",
        "  usage_gate_used_percent: 85",
        "  depth_affinity:",
        *[f"    {depth}: {harness}" for depth, harness in (("owner", "claude"), ("worker", "codex")) if harness in enabled],
        "  depth_affinity_weight: 0.65",
        "  usage_headroom_exponent: 2",
        # A slow harness gets a smaller share of default placements. Block
        # mapping only: the policy parser does not read inline {a: 1} maps.
        *(["  harness_weights:", "    opencode: 0.3"] if peers and opencode else []),
        # Omitted cells inherit the shipped profiles/dispatch-defaults.yaml
        # capability baseline; a cell written here always wins over it.
        "capabilities:",
        "",
    ]
    return "\n".join(lines)


def translator():
    catalog = Path(__file__).resolve().parents[1] / "i18n"
    if str(catalog) not in sys.path:
        sys.path.insert(0, str(catalog))
    import ui_text

    return ui_text.translator()


def painter(color: bool):
    return (lambda text, code: f"\x1b[{code}m{text}\x1b[0m") if color else (lambda text, _code: text)


def _pad(text: str, width: int) -> str:
    cells = sum(2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text)
    return text + " " * max(1, width - cells)


def rows(seen: dict, enabled, files) -> list[dict]:
    return [{"harness": name, **seen[name], "connected": name in enabled, "files": name in files}
            for name in RUNTIMES]


def obstacle(row):
    """What stands between this CLI and getting work: its ``connect.hint.*`` name, or None."""
    if not row["installed"]:
        return "absent"
    if row["signed_in"] is None:
        return "unknown"
    if not row["signed_in"]:
        return "login"
    if not row["connected"]:
        return "ready"
    return None if row["files"] else "files"


def _hint(row, t):
    """The one line a row needs, or None."""
    name, why = row["harness"], obstacle(row)
    if why is None or why == "absent" and not row["connected"]:
        return None
    if why == "login" and row["connected"]:
        why = "login_connected"
    return t(f"connect.hint.{why}", name=name, login=LOGIN[name])


def _head(keys, t, paint) -> str:
    head = [t(f"connect.head.{key}") for key in keys]
    return paint("  " + "".join(map(_pad, head, COLUMNS)) + t("connect.head.connected"), DIM)


def _line(row, name, mark, t, paint) -> str:
    _name, version, third = COLUMNS
    installed = (paint("✓", GOOD) + paint(_pad(" " + row["version"], version - 1), DIM) if row["installed"]
                 else paint(_pad("— " + t("connect.absent"), version), DIM))
    state = (paint("● " + t("connect.on"), GOOD) if row["connected"]
             else paint("○ " + t("connect.off") if row["installed"] else "—", DIM))
    return "  " + name + installed + mark + " " * (third - 1) + state


def table(items, t, paint) -> list[str]:
    lines = [_head(("harness", "installed", "signed_in"), t, paint)]
    for row in items:
        mark = (paint("—", DIM) if not row["installed"] else
                {True: paint("✓", GOOD), False: paint("✕", BAD)}.get(row["signed_in"], paint("?", DIM)))
        lines.append(_line(row, paint(_pad(row["harness"], COLUMNS[0]), TINT[row["harness"]]), mark, t, paint))
    return lines + [paint("  " + hint, DIM) for hint in (_hint(row, t) for row in items) if hint]


def status(files, *, color=False) -> dict:
    t, paint = translator(), painter(color)
    seen = probe()
    try:
        enabled = connected()
    except Exception as exc:  # noqa: BLE001 -- an unreadable policy is named, not guessed at
        return _result("connect status", None, "failed", 1, [t("connect.unreadable", reason=str(exc))])
    items, herdr = rows(seen, enabled, files), herdr_state()
    lines = [*table(items, t, paint), *herdr_table(herdr, _herdr_hints(herdr, t), t, paint)]
    return {**_result("connect status", None, "ok", 0, lines), "harnesses": items, "herdr": herdr}


def readings(files) -> dict:
    """`status` for the panel's settings window: each CLI's row, its obstacle and the line for it.
    The table has no line for a CLI that is neither here nor connected; `connect` would say one."""
    t, found = translator(), {}
    for row in status(files).get("harnesses", ()):
        name, why = row["harness"], obstacle(row)
        login = LOGIN[name]
        hint = _hint(row, t) or (t("connect.blocked.install", name=name, login=login) if why == "absent" else None)
        found[name] = {**row, "why": why, "hint": hint, "login": login}
    return found


def _result(operation, name, state, code, lines, **more) -> dict:
    return {"operation": operation, "harness": name, "status": state, "exit": code, "lines": lines, **more}


def _default_rows(config, enabled, name) -> dict:
    """The rows a first policy file gives `name`, for a file that places it in no tier.

    A file made while only another CLI was here never mentions this one, so the `enabled` name
    alone would get it no work. A tier still as that first file wrote it becomes what a first
    file with both would hold; in a changed tier the name joins its usual band, after what is
    there. A cell the file already has stays.
    """
    module = dispatch_settings._defaults_module()
    bands = dispatch_settings.PROFILE_BANDS
    tiers = {tier: config["profiles"][tier] for tier in dispatch_settings.PROFILE_NAMES
             if isinstance((config.get("profiles") or {}).get(tier), dict)}
    if any(name in (tier.get(band) or []) for tier in tiers.values() for band in bands):
        return {}
    before, after = (module.parse_yaml_subset(routing_config.render(names))
                     for names in (enabled, [*enabled, name]))
    profiles = {}
    for tier, now in tiers.items():
        new = after["profiles"][tier]
        as_made = all((now.get(band) or []) == before["profiles"][tier][band] for band in bands)
        for band in bands:
            wanted = new[band] if as_made else [*(now.get(band) or []), *[name] * (name in new[band])]
            if wanted != (now.get(band) or []):
                profiles[f"{tier}.{band}"] = wanted
    allocation = {}
    now = config.get("allocation") or {}
    for block in ("depth_affinity", "harness_weights"):
        cells = {**(before["allocation"].get(block) or {}), **(now.get(block) or {})}
        allocation.update({f"{block}.{key}": value
                           for key, value in (after["allocation"].get(block) or {}).items() if key not in cells})
    return {key: value for key, value in (("profiles", profiles), ("allocation", allocation)) if value}


def _with(enabled, name) -> list:
    """`enabled` with `name` in it: at its own place in a list kept in the usual order, else last."""
    usual = [other for other in RUNTIMES if other == name or other in enabled]
    return usual if [other for other in usual if other != name] == enabled else [*enabled, name]


def connect(name: str, files, activate, *, color=False) -> dict:
    """Connect one CLI: it must be here and signed in; Hearting's own files are put in place."""
    t, paint = translator(), painter(color)
    title, login = paint(name, TINT[name]), LOGIN[name]

    def blocked(reason, line):
        return _result("connect", name, "blocked", 3, ["  " + line], reason=reason)

    seen = probe([name])[name]
    if not seen["installed"]:
        return blocked("not-installed", title + "  " + t("connect.blocked.install", name=name, login=login))
    if seen["signed_in"] is False:
        return blocked("not-signed-in", t("connect.hint.login", name=name, login=login))
    if name not in files:
        placed = activate(name)
        if placed["exit"]:
            result = blocked("files", title + "  " + t("connect.blocked.files"))
            result["lines"] += ["  " + line for line in placed.get("lines", [])]
            return result
    seated = []

    def plan(config):
        enabled = list((config.get("harnesses") or {}).get("enabled") or [])
        if name in enabled:
            return {}
        added = _default_rows(config, enabled, name)
        seated[:] = added
        return {"harnesses": {"enabled": _with(enabled, name)}, **added}

    try:
        saved = dispatch_settings.set_sections(plan, label="harnesses")
    except (dispatch_settings.DispatchSettingsError, OSError, RuntimeError) as exc:
        return _result("connect", name, "failed", 1, ["  " + title + "  " + t("connect.failed", reason=str(exc))])
    # (with its files just put in place it is connected now, also where the file already named it)
    if saved["status"] == "unchanged" and name in files:
        return _result("connect", name, "unchanged", 0, ["  " + title + "  " + t("connect.already")], save=saved)
    login_mark = paint("✓", GOOD) if seen["signed_in"] else paint("?", DIM)
    marks = " · ".join(f"{t(key)} {mark}" for key, mark in (
        ("connect.head.installed", paint("✓", GOOD)), ("connect.head.signed_in", login_mark),
        ("connect.files", paint("✓", GOOD))))
    lines = [f"  {title}  {marks}  →  " + paint(t("connect.on"), GOOD), paint("  " + t("connect.done"), DIM)]
    if seated:
        lines.append(paint("  " + t("connect.seated"), DIM))
    if seen["signed_in"] is None:
        lines.append(paint("  " + t("connect.hint.unknown", name=name), DIM))
    return _result("connect", name, "connected", 0, lines, save=saved)


class _LastHarness(Exception):
    pass


def disconnect(name: str, *, color=False) -> dict:
    """Take one CLI off the list. Its tier rows stay for the day it is connected again."""
    t, paint = translator(), painter(color)
    title = paint(name, TINT[name])

    def plan(config):
        enabled = list((config.get("harnesses") or {}).get("enabled") or [])
        if name not in enabled:
            return {}
        if enabled == [name]:
            raise _LastHarness
        return {"harnesses": {"enabled": [other for other in enabled if other != name]}}

    try:
        saved = dispatch_settings.set_sections(plan, label="harnesses")
    except _LastHarness:
        return _result("disconnect", name, "blocked", 3, ["  " + title + "  " + t("disconnect.last")],
                       reason="last-connected")
    except (dispatch_settings.DispatchSettingsError, OSError, RuntimeError) as exc:
        return _result("disconnect", name, "failed", 1, ["  " + title + "  " + t("connect.failed", reason=str(exc))])
    if saved["status"] == "unchanged":
        return _result("disconnect", name, "unchanged", 0, ["  " + title + "  " + t("disconnect.already")], save=saved)
    return _result("disconnect", name, "disconnected", 0,
                   ["  " + title + "  →  " + t("disconnect.done", name=name)], save=saved)


def herdr_state() -> dict:
    """What is here of Herdr, read only: its command, its start at boot (None: this computer cannot
    hold one, or it cannot be read) and Hearting's key in its settings."""
    command = herdr_integration._herdr_command(os.environ)
    boot = herdr_integration.autostart_status()["status"]
    if boot == "disabled" and (command is None or herdr_integration._autostart_unavailable()):
        boot = "unavailable"
    return {"name": "herdr", "installed": command is not None,
            "version": _version(str(command)) if command else "",
            "autostart": {"enabled": True, "disabled": False}.get(boot),
            "connected": herdr_integration.history_key_available()}


def _herdr_hints(row, t) -> list[str]:
    if not row["installed"]:
        return [t("connect.herdr.absent"), t("connect.herdr.install", command=HERDR_INSTALL),
                t("connect.herdr.then")]
    if not row["connected"]:
        return [t("connect.hint.ready", name="herdr")]
    return [t("connect.herdr.boot_off")] if row["autostart"] is False else []


def herdr_table(row, hints, t, paint) -> list[str]:
    mark = {True: paint("✓", GOOD), False: paint("○", DIM)}.get(row["autostart"], paint("—", DIM))
    return ["", _head(("windows", "installed", "autostart"), t, paint),
            _line(row, _pad("herdr", COLUMNS[0]), mark, t, paint), *(paint("  " + hint, DIM) for hint in hints)]


def _herdr_missing(row, key, boot, t) -> list[str]:
    """One line for each part that could not be put in place, with why."""
    lines = []
    if not row["connected"]:
        reason = " ".join(filter(None, (key["status"], key.get("detail"))))
        why = {"skipped-conflict": "taken", "skipped-launcher": "launcher"}.get(reason, "failed")
        path = key.get("path") or Path.home() / ".local/bin/hearting"   # only the launcher case names no file
        lines.append(t(f"connect.herdr.key_{why}", path=path, reason=reason))
    if boot["status"] == "skipped":
        lines.append(t("connect.herdr.no_boot"))
    elif boot["status"] == "preserved-foreign":
        lines.append(t("connect.herdr.boot_taken", path=boot["path"]))
    elif boot["status"] != "enabled":
        lines.append(t("connect.herdr.boot_failed", reason=boot["detail"]))
    return lines


def connect_herdr(hang_key, *, color=False) -> dict:
    """Put Hearting's key in Herdr's settings (``hang_key``) and have Herdr start at boot.

    What cannot be put in place is said and the rest still is. No Herdr is started or stopped.
    """
    t, paint = translator(), painter(color)
    if herdr_integration._herdr_command(os.environ) is None:
        return _result("connect", "herdr", "blocked", 3, [
            "  herdr  " + t("connect.herdr.blocked"),
            paint("  " + t("connect.herdr.install", command=HERDR_INSTALL), DIM)], reason="not-installed")
    try:
        fleet_config.set_herdr_disconnected(False)
    except (OSError, ValueError, RuntimeError) as exc:
        return _result("connect", "herdr", "failed", 1, ["  herdr  " + t("connect.failed", reason=str(exc))])
    key, boot = hang_key(), herdr_integration.set_autostart(True)
    row = herdr_state()
    missing = _herdr_missing(row, key, boot, t)
    marks = " · ".join(f"{t(name)} {mark}" for name, mark in (
        ("connect.head.installed", paint("✓", GOOD)),
        ("connect.herdr.key", paint("✓", GOOD) if row["connected"] else paint("✕", BAD)),
        ("connect.head.autostart", {True: paint("✓", GOOD), False: paint("✕", BAD)}.get(
            row["autostart"], paint("—", DIM)))))
    state = paint(t("connect.on"), GOOD) if row["connected"] else paint(t("connect.off"), DIM)
    lines, status = [f"  herdr  {marks}  →  {state}"], "connected" if row["connected"] else "partial"
    if row["connected"] and not key["changed"] and not boot["changed"]:
        lines, status = ["  herdr  " + t("connect.already")], "unchanged"
    elif not missing:
        missing = [t("connect.herdr.done"), t("connect.herdr.now")]
    if "enable-linger" in boot["detail"]:
        missing.append(t("connect.herdr.linger"))
    return _result("connect", "herdr", status, 0 if row["connected"] else 3,
                   lines + [paint("  " + line, DIM) for line in missing],
                   herdr=row, history_key=key, autostart=boot)


def disconnect_herdr(*, color=False) -> dict:
    """Take back the key and the start at boot, and keep that choice for later installs and updates."""
    t, paint = translator(), painter(color)
    try:
        fleet_config.set_herdr_disconnected(True)
    except (OSError, ValueError, RuntimeError) as exc:
        return _result("disconnect", "herdr", "failed", 1, ["  herdr  " + t("connect.failed", reason=str(exc))])
    key, boot = herdr_integration.restore_history_key(), herdr_integration.set_autostart(False)
    left = []
    try:
        if herdr_integration._HISTORY_BEGIN.encode() in Path(key["path"]).read_bytes():
            left.append(t("disconnect.herdr.key_left", path=key["path"],
                          reason=" ".join(filter(None, (key["status"], key.get("detail"))))))
    except OSError:
        pass
    if boot["status"] in ("skipped", "failed"):
        left.append(t("disconnect.herdr.boot_left", reason=boot["detail"]))
    took = ("both" if key["changed"] and boot["changed"] else
            "key" if key["changed"] else "autostart" if boot["changed"] else "")
    took = took and t(f"disconnect.herdr.took_{took}")
    if left:
        state, lines = "failed", ["  herdr  " + took] * bool(took) + ["  herdr  " + line for line in left]
    elif took:
        state, lines = "disconnected", ["  herdr  →  " + t("disconnect.herdr.done", took=took),
                                        paint("  " + t("disconnect.herdr.kept"), DIM)]
    else:
        state, lines = "unchanged", ["  herdr  " + t("disconnect.already")]
    if boot["changed"] and Path(boot["path"]).exists():   # this very Herdr runs from it (`set_autostart`)
        lines.append(paint("  " + t("disconnect.herdr.file_stays"), DIM))
    return _result("disconnect", "herdr", state, 1 if left else 0, lines,
                   herdr=herdr_state(), history_key=key, autostart=boot)


def _first_herdr(hang_key, t, paint):
    """Herdr's part of a first install: `(its row, its lines, whether it was connected now)`.

    Without ``hang_key`` (Hearting was here before) it is only shown. Nothing here fails an install.
    """
    try:
        row = herdr_state()
        if not row["installed"]:
            return row, herdr_table(row, [], t, paint), False
        if hang_key is None or fleet_config.herdr_disconnected():
            return row, herdr_table(row, _herdr_hints(row, t), t, paint), False
        key, boot = hang_key(), herdr_integration.set_autostart(True)
        row = herdr_state()
        return row, herdr_table(row, _herdr_missing(row, key, boot, t), t, paint), row["connected"]
    except Exception:  # noqa: BLE001
        return None, [], False


def first(targets, files, *, hang_key=None, color=False) -> dict:
    """End a first install: of the runtimes just installed, connect the ones signed in, and Herdr
    when it is here. With no sign-in confirmed the new file stays as it was made, so an install
    never waits on a login."""
    t, paint = translator(), painter(color)
    seen = probe()
    confirmed = [name for name in RUNTIMES if name in targets and seen[name]["signed_in"]]
    if confirmed:
        dispatch_settings.set_sections({"harnesses": {"enabled": confirmed}}, label="harnesses")
    enabled = connected()
    herdr, herdr_lines, herdr_now = _first_herdr(hang_key, t, paint)
    names = [*enabled, *["herdr"] * bool(confirmed and herdr_now)]   # the other sentence is about signing in
    said = t("connect.first.confirmed" if confirmed else "connect.first.unconfirmed", names=", ".join(names))
    items = rows(seen, enabled, files)
    return _result("connect first", None, "ok", 0, [
        *table(items, t, paint), *herdr_lines, "  " + said, paint("  " + t("connect.first.change"), DIM)],
        harnesses=items, herdr=herdr)
