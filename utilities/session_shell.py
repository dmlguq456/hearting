"""Optional native-terminal attachment: exact identity and private local control.

This module does not own messages, questions, roles or delivery receipts.
Attachments are derived entries in the existing Fleet session registry; every
control call checks current process births and the connected peer again.
"""
from __future__ import annotations

import fnmatch
from functools import partial, wraps
import hashlib
import contextlib
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import sys
import time
from typing import Mapping

# The process reader beside this file, also when it is run or loaded by its path alone
# (a backend started through runpy, a test's spec loader). Appended: never shadows a caller's.
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parent))
import process_row  # noqa: E402

HARNESSES = frozenset(("claude", "codex", "opencode"))
SCHEMA = "hearting-session-shell-v1"
MAX_RECORD_BYTES = 8192
MAX_CONTROL_BYTES = 64 * 1024
# A line that carries the native screen: the host's readiness/payload requests to its backend and
# its `screen` answer, the whole frame (host.cjs SCREEN_BYTES is the same number). Past it the host
# answers `screen-large` instead of sending the screen; no screen is ever cut to fit.
MAX_SCREEN_BYTES = 1024 * 1024
SCREEN_REQUESTS = frozenset({"readiness", "payload"})
_SID = re.compile(r"^[A-Za-z0-9._-]{1,256}$")


def policy_path(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    base = Path(env.get("XDG_CONFIG_HOME") or Path(env.get("HOME") or Path.home()) / ".config")
    return base / "hearting" / "session-shell.json"


def _private_json(path: Path, limit: int):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o022 or info.st_size > limit):
        raise ValueError("unsafe private record")
    with path.open("rb") as handle:
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("private record too large")
    return json.loads(raw)


DISPLAY_DEFAULTS = {"layout": "side", "side_width": 40, "side_min_columns": 100,
                    "narrow": "bottom", "auxiliary": "summary", "bottom_rows": 14,
                    "position": "right", "theme": "terminal", "shade": "none", "route_line": "time",
                    "worker_box": "closed", "rule_motion": "rule"}
# Appearance choices. An unknown value falls back to its default on its own and
# never disables the shell, so a hand-edited or newer value cannot cost the panel.
APPEARANCE = {"position": ("right", "left"), "theme": ("terminal", "light", "mono"),
              "shade": ("none", "light", "medium")}
# What a folded route row carries besides its title, harness and context:
# its elapsed time or its model (spec rule 7). How a running session moves (spec E9 rule 47,
# 11-15): a light over the head rule under a lit frame (`rule`, the default), one arc round the
# frame (`border`), a wave round it (`scanners`), or nothing (`off`). Same per-key fallback: the
# `on` saved before 11-15 reads as `rule`, and the file is not rewritten for it.
# 11-18 (the person: "박스 여부는 내가 골라가면서 볼 수 있게 그냥 옵션에 좀 넣어줘"): `worker_box`, how the ROUTE box draws a stage's workers:
# in a `closed` box (the default), an `open` one (its top line and left side), or `none` (the stage row and the `↳` indent).
CHOICES = {**APPEARANCE, "route_line": ("time", "model"), "worker_box": ("closed", "open", "none"),
           "rule_motion": ("rule", "border", "scanners", "off")}


def _appearance(value):
    return {key: value.get(key) if value.get(key) in choices else choices[0]
            for key, choices in CHOICES.items()}


def _validate_configuration(value):
    keys = {"enabled", *DISPLAY_DEFAULTS}
    if not isinstance(value, dict) or not set(value) <= keys or type(value.get("enabled")) is not bool:
        raise ValueError("invalid shell configuration")
    if value.get("layout", "side") not in {"bottom", "side"}:
        raise ValueError("invalid shell layout")
    if value.get("narrow", "bottom") not in {"bottom", "compact"} or value.get("auxiliary", "summary") not in {"summary", "detail"}:
        raise ValueError("invalid shell presentation")
    for key, default, lower, upper in (("side_width", 40, 32, 80), ("side_min_columns", 100, 80, 1000), ("bottom_rows", 14, 8, 20)):
        number = value.get(key, default)
        if type(number) is not int or not lower <= number <= upper:
            raise ValueError("invalid shell geometry")
    return value


def _configuration(environ=None):
    return _validate_configuration(_private_json(policy_path(environ), MAX_RECORD_BYTES))


def policy(environ: Mapping[str, str] | None = None) -> tuple[bool, str]:
    """Absence and invalid configuration both preserve the original CLI."""
    try:
        value = _configuration(environ)
    except FileNotFoundError:
        return False, "disabled"
    except (OSError, ValueError, TypeError):
        return False, "config-unavailable"
    return value["enabled"], "enabled" if value["enabled"] else "disabled"


def _display_values(value):
    return {**{key: value.get(key, default) for key, default in DISPLAY_DEFAULTS.items()}, **_appearance(value)}


def display_policy(environ=None):
    try:
        value = _configuration(environ)
    except (OSError, ValueError, TypeError):
        value = {}
    return _display_values(value)


def save_display_policy(settings, environ=None):
    """Apply the changed fields to the latest policy and back up those exact bytes."""
    if not isinstance(settings, dict) or not settings or not settings.keys() <= DISPLAY_DEFAULTS.keys():
        raise ValueError("invalid shell settings")
    if any(settings[key] not in CHOICES[key] for key in settings.keys() & CHOICES.keys()):
        raise ValueError("invalid shell appearance")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools/install"))
    import safe_fs
    path = policy_path(environ)
    with safe_fs.TargetLock(path):
        return _save_display_locked(path, settings)


def _save_display_locked(path, settings):
    import safe_fs
    before = _private_json(path, MAX_RECORD_BYTES)
    value = _validate_configuration({**before, **settings})
    state = safe_fs.capture_state(path, include_payload=True)
    if json.loads(state.payload) != before:
        raise ValueError("shell settings changed")
    backup = path.with_name(path.name + ".backup-" + hashlib.sha256(state.payload).hexdigest()[:16])
    if not backup.exists():
        authority = safe_fs.authority(backup, owner="session-shell:settings-backup", allowed_paths=(backup,), expected=safe_fs.capture_state(backup))
        safe_fs.atomic_write_bytes(authority, state.payload, state.mode or 0o600)
    elif backup.is_symlink() or backup.read_bytes() != state.payload:
        raise ValueError("shell settings backup changed")
    authority = safe_fs.authority(path, owner="session-shell:settings", allowed_paths=(path,), expected=state)
    safe_fs.atomic_write_bytes(authority, (json.dumps(value, ensure_ascii=False) + "\n").encode(), state.mode or 0o600)
    return _display_values(value)


# Fleet's own settings that also fit the panel ⚙ rows (cycle/step): the allocation
# strategy and its integer bounds, and the steward loop's two integers. They keep
# Fleet's storage (the user dispatch-defaults.yaml) and Fleet's readers; this op is
# only another writer through dispatch_settings, validated by dispatch-defaults.
FLEET_SETTINGS = ("allocation_strategy", "allocation_window", "allocation_gate",
                  "allocation_exponent", "allocation_owner_pref", "allocation_worker_pref",
                  "allocation_pref_weight", "allocation_share_claude", "allocation_share_codex",
                  "allocation_share_opencode", "steward_interval", "steward_max")
_FLEET_DISPATCH_KEYS = {"allocation_strategy": ("allocation", "strategy"),
                        "allocation_window": ("allocation", "window"),
                        "allocation_gate": ("allocation", "usage_gate_used_percent"),
                        "allocation_exponent": ("allocation", "usage_headroom_exponent"),
                        "allocation_owner_pref": ("allocation", "depth_affinity.owner"),
                        "allocation_worker_pref": ("allocation", "depth_affinity.worker"),
                        "allocation_pref_weight": ("allocation", "depth_affinity_weight"),
                        "allocation_share_claude": ("allocation", "harness_weights.claude"),
                        "allocation_share_codex": ("allocation", "harness_weights.codex"),
                        "allocation_share_opencode": ("allocation", "harness_weights.opencode"),
                        "steward_interval": ("steward", "check_interval_seconds"),
                        "steward_max": ("steward", "max_supervisors_per_repo")}
_FLEET_PREF_KEYS = ("allocation_owner_pref", "allocation_worker_pref")
_FLEET_SHARE_KEYS = ("allocation_share_claude", "allocation_share_codex", "allocation_share_opencode")
_TIER_PREFIX = "allocation_tier_"


def _tier_key_parts(key, module):
    """``(grade, dispatch key)`` for a panel tier key, else None.

    Panel keys are ``allocation_tier_<grade>_<band>`` (the band list) and
    ``allocation_tier_<grade>_promote`` (the relief threshold). The grade names
    are dispatch-defaults' MODEL_PROFILES; `top` has no keys of its own.
    """
    if not isinstance(key, str) or not key.startswith(_TIER_PREFIX):
        return None
    rest = key[len(_TIER_PREFIX):]
    for grade in sorted(module.MODEL_PROFILES, key=len, reverse=True):
        if rest.startswith(grade + "_"):
            tail = rest[len(grade) + 1:]
            if tail == "promote":
                return grade, "promote_relief_below"
            if tail in module.QUALITY_BANDS:
                return grade, tail
            return None
    return None


def _fleet_settings_module():
    install = str(Path(__file__).resolve().parents[1] / "tools/install")
    if install not in sys.path:
        sys.path.insert(0, install)
    import dispatch_settings
    return dispatch_settings


def fleet_settings_values(environ=None):
    """The panel names for Fleet's applied allocation/steward values (Fleet's readers)."""
    settings = _fleet_settings_module()
    module = settings._defaults_module()
    policy, _ignored, _warnings = module.load_with_ignored(
        module.default_config_path(environ), module.default_topology_path())
    allocation = module.query_allocation(policy)
    steward = module.query_steward_policy(policy)
    affinity = allocation.get("depth_affinity") or {}
    weights = allocation.get("harness_weights") or {}
    return {"allocation_strategy": allocation.get("strategy"),
            "allocation_window": allocation.get("window"),
            "allocation_gate": allocation.get("usage_gate_used_percent"),
            "allocation_exponent": allocation.get("usage_headroom_exponent"),
            "allocation_owner_pref": affinity.get("owner") or "none",
            "allocation_worker_pref": affinity.get("worker") or "none",
            "allocation_pref_weight": allocation.get("depth_affinity_weight", 0.5),
            "allocation_share_claude": float(weights.get("claude", 1.0)),
            "allocation_share_codex": float(weights.get("codex", 1.0)),
            "allocation_share_opencode": float(weights.get("opencode", 1.0)),
            "steward_interval": steward.get("check_interval_seconds"),
            "steward_max": steward.get("max_supervisors_per_repo")}


def allocation_panel_data(environ=None):
    """The policy text's sentences and read lines, and the preview scenes, for the
    panel's allocation folder. Reading may start the one translation call for a
    new version and returns at once (`allocation_policy.current`); nothing here
    waits for it and nothing here allocates."""
    settings = _fleet_settings_module()
    module = settings._defaults_module()
    path = module.default_config_path(environ)
    data = {"sentences": None, "reason": None, "state": "none", "counts": None,
            "lines": [], "preview": [], "scenes": [], "policyRows": [],
            "profiles": None, "enabled": []}
    config, _ignored, _warnings = module.load_with_ignored(path, module.default_topology_path())
    # The per-tier candidate bands ride this same read (no second read): the panel's
    # 「등급별 후보」 rows edit exactly what `query_profile_policy` reports. A config
    # whose bands cannot be read leaves the rows unavailable instead of failing it.
    try:
        data["enabled"] = list(module.current_enabled_harnesses(config))
        data["profiles"] = {name: module.query_profile_policy(config, name)
                            for name in module.MODEL_PROFILES}
    except Exception:  # noqa: BLE001 -- the folder stands without the tier rows
        data["profiles"] = None
        data["enabled"] = []
    import allocation_policy as policy_text
    section = policy_text.read_section(path)
    scenes = []
    try:
        data["preview"] = module.allocation_preview(config, scenes=scenes)
    except Exception as exc:  # noqa: BLE001 -- the preview never fails the folder's read
        data["preview"] = [f"preview=unavailable:{type(exc).__name__}"]
        scenes = []
    try:
        import work_intent
        from dispatch_allocation import reason_words
        translator = work_intent.ui_translator()
        data["scenes"] = [{"key": scene.get("key"), "label": scene.get("label"),
                           "name": scene.get("name") or scene.get("label"),
                           "pick": scene.get("pick"),
                           "reason": reason_words(scene.get("reason"), translator)}
                          for scene in scenes]
    except Exception:  # noqa: BLE001 -- the preview lines stand without the short rows
        data["scenes"] = []
    if section["found"] is None and section["reason"] is None:
        return data
    try:
        data["lines"] = module.allocation_policy_lines(config, str(path), scenes, environ=environ)
    except Exception as exc:  # noqa: BLE001
        data["lines"] = [f"policy=unavailable:{type(exc).__name__}"]
    if section["reason"] is not None:
        data["reason"] = section["reason"]
        data["state"] = "unreadable"
        return data
    found = section["found"]
    data["sentences"] = found
    counts = {"count": len(found), "changes": 0, "same": 0, "unread": 0}
    try:
        state = policy_text.current(found, full=section["full"], environ=environ)
        data["state"] = state["state"]
        if state["state"] == "translated":
            from dispatch_allocation import with_light_history
            import work_intent
            translator = work_intent.ui_translator()
            allocation = with_light_history(module.query_allocation(config))
            enabled = tuple(module.current_enabled_harnesses(config))
            states = [policy_text.status(row, allocation, enabled) for row in state["table"]["rows"]]
            counts.update(changes=states.count("changes"), same=states.count("same"),
                          unread=states.count("unread"))
            data["policyRows"] = [
                {"n": row["n"], "state": row_state,
                 "text": f"{translator('allocation.policy.status.' + row_state)}: "
                         f"{policy_text.row_words(row, row_state, allocation, translator)}"}
                for row, row_state in zip(state["table"]["rows"], states)]
    except Exception:  # noqa: BLE001 -- the lines already carry what could be read
        data["state"] = "not_translated"
    data["counts"] = counts
    return data


def fleet_settings_apply(updates, environ=None, *, committed=None):
    """Write the panel's Fleet items through dispatch_settings, then read them back."""
    if not isinstance(updates, dict) or not updates:
        raise ValueError("invalid fleet settings")
    settings = _fleet_settings_module()
    module = settings._defaults_module()
    tier_parts = {}
    for key in updates:
        if key in FLEET_SETTINGS:
            continue
        parts = _tier_key_parts(key, module)
        if parts is None:
            raise ValueError("invalid fleet settings")
        tier_parts[key] = parts
    ranges = {"allocation_window": (3, 300), "allocation_gate": (0, 100),
              "allocation_exponent": (1, 4),
              "steward_interval": module.STEWARD_CHECK_INTERVAL_RANGE,
              "steward_max": module.STEWARD_MAX_SUPERVISORS_RANGE}
    by_section = {"allocation": {}, "profiles": {}, "steward": {}}
    for key, value in updates.items():
        if key in tier_parts:
            grade, dispatch_key = tier_parts[key]
            if dispatch_key == "promote_relief_below":
                if type(value) is not int or not 0 <= value <= 100:
                    raise ValueError("invalid fleet settings")
            elif not isinstance(value, list) or any(
                    not isinstance(h, str) or h not in module.DISPATCHABLE_HARNESSES
                    for h in value) or len(set(value)) != len(value):
                raise ValueError("invalid fleet settings")
            by_section["profiles"][f"{grade}.{dispatch_key}"] = value
            continue
        section, dispatch_key = _FLEET_DISPATCH_KEYS[key]
        if key == "allocation_strategy":
            if value not in module.ALLOCATION_STRATEGIES:
                raise ValueError("invalid fleet settings")
        elif key in _FLEET_PREF_KEYS:
            if value not in (None, "none", "claude", "codex", "opencode"):
                raise ValueError("invalid fleet settings")
            value = None if value in (None, "none") else value
        elif key == "allocation_pref_weight":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0.5 <= float(value) <= 1:
                raise ValueError("invalid fleet settings")
            value = float(value)
        elif key in _FLEET_SHARE_KEYS:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < float(value) <= 1:
                raise ValueError("invalid fleet settings")
            value = float(value)
        elif type(value) is not int or not ranges[key][0] <= value <= ranges[key][1]:
            raise ValueError("invalid fleet settings")
        by_section[section][dispatch_key] = value
    path = settings.config_path(environ)
    # Validate both sections' candidates before writing either: a file with no
    # steward block must fail here, not after allocation already landed.
    for section, section_updates in by_section.items():
        if section_updates:
            settings.set_allocation(section_updates, config=path, section=section, dry_run=True)
    for section, section_updates in by_section.items():
        if section_updates:
            settings.set_allocation(section_updates, config=path, section=section)
            if committed is not None:
                for k, v in updates.items():
                    if ("profiles" if k in tier_parts else _FLEET_DISPATCH_KEYS[k][0]) == section:
                        committed[k] = v
    return fleet_settings_values(environ)


def panel_harness_settings(updates=None):
    """The settings window's connections, through `hearting connect`'s own functions: a read asks the CLIs
    once, a save connects or disconnects by name. What may be connected, and the words for what may not,
    are theirs."""
    _fleet_settings_module()      # puts tools/install on the path
    import harness_connect
    import installer
    if updates is None:
        found = harness_connect.readings(installer.installed_runtimes("global"))
        return {"ok": bool(found), "harnesses": found}
    if (not isinstance(updates, dict) or not updates or set(updates) - set(harness_connect.RUNTIMES)
            or any(type(on) is not bool for on in updates.values())):
        raise ValueError("invalid harness settings")
    saved, said = [], {}
    # Connections first: the last one connected may go once another is in.
    for name in sorted(updates, key=lambda name: not updates[name]):
        try:
            result = installer.connect_harness(name) if updates[name] else harness_connect.disconnect(name)
        except Exception as exc:  # noqa: BLE001 -- one harness that failed never hides what the others came to
            result = {"exit": 1, "lines": [name, harness_connect.translator()("connect.failed", reason=str(exc))]}
        if result["exit"]:
            line = " ".join(" ".join(result["lines"]).split())
            # The command sets the name in a column of its own; the window reads as one sentence.
            said[name] = (harness_connect.translator()("fleet.session_panel.gear_connect_refused", name=name, line=line[len(name) + 1:])
                          if line.startswith(name + " ") else line)
        else:
            saved.append(name)
    answer = {"ok": not said, "saved": saved, "said": said}
    try:      # the list as it is now, and the places a connection brought
        answer.update(fleet=fleet_settings_values(), policy=allocation_panel_data())
    except Exception:  # noqa: BLE001 -- what was saved stands without them
        pass
    return answer


def _model_controls(data):
    """Only Fleet's selectable model values cross the shell backend pipe."""
    from fleet.explorer import follow, models
    if not data:
        return {}
    following = follow.Follow.read(data, None)
    controls = {}
    for harness, profiles in data["profile_map"].items():
        cells, newest = {}, {}
        aliases = ((data.get("catalog_sources") or {}).get(harness) or {}).get("aliases") or {}
        for profile in data["profiles"]:
            named = (profiles.get(profile) or ("",))[0]
            if named in aliases:       # a name for the newest of its family: nothing to follow or keep
                newest[profile] = aliases[named]
                continue
            cell = following.settable(harness, profile) if following else None
            if cell:
                cells.setdefault(cell["target"], {"profile": profile, "profiles": [], "state": cell["state"],
                                                  "undo": follow.undo_request(cell)})["profiles"].append(profile)
        names = data["model_choices"].get(harness, ())
        controls[harness] = {
            "profiles": {key: profiles.get(key) for key in data["profiles"]},
            "choices": [[name, models.model_efforts(data, harness, name)] for name in names],
            "clearable": data.get("opencode_clearable_profiles", ()) if harness == "opencode" else (),
            "context": data["context"].get(harness),
            "windows": [data["token_units"][k] for k in models.CONTEXT_CHOICES if k in data["token_units"]],
            "follow": cells,
            "newest": newest,
            "aliases": {name: model for name, model in aliases.items() if name in names},
        }
    return controls


def panel_model_settings(updates=None):
    """Re-read on save. The host supplies choices, never a catalog or a command."""
    registry_root()
    from fleet.explorer import focus
    from fleet.explorer.runtime import ExplorerRuntime
    data = focus.read_model_config()
    controls = _model_controls(data)
    if updates is None:
        return {"ok": bool(controls), "models": controls}
    if not isinstance(updates, list) or not updates:
        raise ValueError("invalid model settings")
    runtime = ExplorerRuntime()
    saved = []
    # Each follow row names both the displayed profile and the line it read.
    # Resolve the pair before any writes can change the profile-to-tier mapping.
    profiles = set()
    marks = {}
    for index, change in enumerate(updates):
        if not isinstance(change, list) or len(change) not in (3, 4, 5):
            raise ValueError("invalid model setting")
        harness, kind, name, *values = change
        if not isinstance(harness, str) or not isinstance(name, (str, int)):
            raise ValueError("invalid model target")
        if kind == "follow":
            cell = controls.get(harness, {}).get("follow", {}).get(name, {})
            profile = values[1] if len(values) == 2 else cell.get("profile")
            if not values or not isinstance(profile, str):
                continue
            marks[harness, profile] = (index, name, values[0])
        elif kind in ("profile", "profile-off"):
            profiles.add((harness, name))

    paired = {marks[key][0] for key in profiles & marks.keys()}
    for index, change in enumerate(updates):
        if index in paired:
            continue
        harness, kind, name, *values = change
        view = controls.get(harness)
        if not view:
            continue
        indices = [index]
        profile_mark = None
        if kind == "context-window" and name not in view["windows"]:
            continue
        if kind == "follow":
            cell = view["follow"].get(name)
            if not cell or (harness, cell["profile"]) in profiles:
                continue
            if len(values) == 2 and values[1] != cell["profile"]:
                continue
            change = change[:4]
        if kind in ("profile", "profile-off") and (harness, name) in marks:
            mark_index, source, preference = marks[harness, name]
            if (kind != "profile" or preference not in ("keep", "follow")
                    or name not in view["follow"].get(source, {}).get("profiles", ())):
                continue
            profile_mark = (source, preference)
            indices.append(mark_index)
        if kind == "profile" and (len(values) != 2 or not any(
                model == values[0] and values[1] in efforts for model, efforts in view["choices"])):
            continue
        result = runtime.apply_model_choice(("models.apply", *change, False), data, profile_mark=profile_mark)
        if result["status"] in ("changed", "unchanged"):
            saved.extend(indices)
        if result.get("models"):
            data = result["models"]
            controls = _model_controls(data)
    # A panel or allocation failure can keep the popup open even after
    # model writes succeeded. Show the new follow targets in that case too.
    result = {"ok": len(saved) == len(updates), "saved": sorted(saved)}
    if profiles or not result["ok"]:
        result["models"] = controls
    return result


def process(pid: int) -> dict | None:
    """Fresh identity (Linux /proc, macOS libproc); unknown is never a live attachment."""
    if type(pid) is not int or pid <= 1:
        return None
    row = process_row.row(pid)
    if row is None or row["state"] in ("Z", "X") or row["uid"] != os.getuid():
        return None
    return {"pid": pid, "start": row["start"], "parent": row["parent"], "uid": row["uid"]}


def _descends(pid: int, ancestor: int) -> bool:
    seen = set()
    for _ in range(32):
        if pid == ancestor:
            return True
        if pid in seen:
            return False
        seen.add(pid)
        row = process(pid)
        if row is None:
            return False
        pid = row["parent"]
    return False


def registry_root() -> Path:
    tools = str(Path(__file__).resolve().parents[1] / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    from fleet.session_registry import state_root
    return Path(state_root())


def binding_path(harness: str, host_pid: int) -> Path:
    if harness not in HARNESSES or type(host_pid) is not int or host_pid <= 1:
        raise ValueError("invalid shell attachment identity")
    # Claude's vendor-native sessions directory remains read-only.
    return registry_root() / harness / f"session-shell-{host_pid}.json"


def valid_binding(value: dict, *, harness: str | None = None, sid: str | None = None) -> bool:
    if (not isinstance(value, dict) or value.get("schema") != SCHEMA
            or value.get("harness") not in HARNESSES
            or not isinstance(value.get("sid"), str) or not _SID.fullmatch(value["sid"])
            or harness is not None and value["harness"] != harness
            or sid is not None and value["sid"] != sid
            or not isinstance(value.get("incarnation"), str)
            or not re.fullmatch(r"[0-9a-f]{32,64}", value["incarnation"])
            or not isinstance(value.get("socket"), str) or not os.path.isabs(value["socket"])
            or "\0" in value["socket"] or len(os.fsencode(value["socket"])) >= 104):
        return False
    host, native = process(value.get("host_pid")), process(value.get("native_pid"))
    if not (host and native and host["start"] == value.get("host_start")
            and native["start"] == value.get("native_start") and host["pid"] != native["pid"]):
        return False
    if "broker_pid" in value or "broker_start" in value:
        owner = process(value.get("broker_pid"))
        return bool(owner and owner["start"] == value.get("broker_start")
                    and host["parent"] == owner["pid"] and native["pid"] != owner["pid"]
                    and _descends(native["pid"], owner["pid"]))
    return _descends(native["pid"], host["pid"])



def _unread(error: OSError) -> bool:
    tools = str(Path(__file__).resolve().parents[1] / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    from fleet.session_registry import unread_error
    return unread_error(error)


def read_binding(path: Path, *, harness: str | None = None, sid: str | None = None,
                 raise_unread: bool = False) -> dict | None:
    try:
        value = _private_json(path, MAX_RECORD_BYTES)
        if not valid_binding(value, harness=harness, sid=sid):
            return None
        if path != binding_path(value["harness"], value["host_pid"]):
            return None
        return value
    except OSError as error:
        if raise_unread and _unread(error):
            raise
        return None
    except (ValueError, TypeError):
        return None


def bindings(*, harness: str | None = None, sid: str | None = None,
             raise_unread: bool = False) -> list[dict]:
    """Valid attachments. With ``raise_unread`` an attachment directory or
    record that exists but was not read raises OSError instead of vanishing."""
    if harness is not None and harness not in HARNESSES:
        return []
    rows = []
    for name in sorted((harness,) if harness else HARNESSES):
        directory = registry_root() / name
        if raise_unread:
            # Path.glob() hides a directory it could not list.
            try:
                paths = [directory / entry for entry in os.listdir(directory)
                         if fnmatch.fnmatchcase(entry, "session-shell-*.json")]
            except OSError as error:
                if _unread(error):
                    raise
                paths = []
        else:
            paths = directory.glob("session-shell-*.json")
        for path in paths:
            row = read_binding(path, harness=name, sid=sid, raise_unread=raise_unread)
            if row is not None:
                rows.append(row)
    return rows


def exact_binding(harness: str, sid: str) -> tuple[dict | None, str]:
    rows = bindings(harness=harness, sid=sid)
    return (rows[0], "") if len(rows) == 1 else (None, "attachment-ambiguous" if rows else "attachment-unavailable")


def release_behind(binding: dict) -> bool | None:
    """Whether this window's display runs an older release than its launch path names now.

    The host's own rule for its ``New release waiting`` line (host.cjs ``detectRelease``): the
    release it runs is not the one its launch path (``HEARTING_SHELL_HOST_PATH``) resolves to
    today. The release it runs is read from the backend it started from its own directory,
    the launch path from its environment; None when either cannot be read.
    """
    if not valid_binding(binding):
        return None
    environment = process_row.environ(binding["host_pid"])
    children = process_row.children(binding["host_pid"])
    if environment is None or children is None:
        return None
    launch = next((entry.split(b"=", 1)[1] for entry in environment
                   if entry.startswith(b"HEARTING_SHELL_HOST_PATH=")), b"")
    if not launch:
        return None
    for child in sorted(children, key=str):
        argv = process_row.argv(child)
        if argv is None:
            continue
        if len(argv) >= 3 and argv[1].endswith(b"/session_shell.py") and argv[2] == b"backend":
            running = Path(os.fsdecode(argv[1])).resolve().parent
            return running != Path(os.fsdecode(launch)).resolve().parent.parent
    return None


UPGRADE_REASONS = frozenset({
    "checking", "channel-unavailable", "composer-unconfirmed", "delivery-in-flight",
    "handover", "host-busy", "host-transition", "input-unsettled", "native-busy",
    "paste-mode", "popup-open", "previous-refusal", "state-unconfirmed",
})


def upgrade_wait_reason(binding: dict) -> str | None:
    """Read the host's birth-bound display observation, without a control call."""
    if not valid_binding(binding):
        return None
    try:
        registry_root()
        from fleet.native_refresh import _feed
        identity = (binding["harness"], binding["sid"], str(binding["native_pid"]),
                    binding["native_start"])
        reason = (_feed(binding, identity) or {}).get("upgrade_reason")
        return reason if reason in UPGRADE_REASONS else None
    except (OSError, ValueError, TypeError, KeyError, ImportError):
        return None


# Why an answer the person sent still waits on them (rule 5): a resting session takes it only at
# a prompt typed in that window. An older shell's host may not take a newer answer (11-16: a
# v4.29.3 host refused every v4.40.0 answer), and a Claude session outside the shell has no
# idle wake. Codex takes it from its own queue; OpenCode's plugin takes it when idle. A session
# still working takes it when its turn ends, so it waits on no one; nor is a reason given for a
# session whose state is not known.
ANSWER_WAIT_OLD_SHELL = "old-shell"
ANSWER_WAIT_NO_SHELL = "no-shell"
# A window whose screen is too large to read (``screen-large``), and the same for an older host than
# this release (``old-shell-large``): it refuses its own screen request past 64 KiB before reading it,
# so it says only ``unobserved``; made smaller once (or reopened), it reads and moves to this release.
HOLD_SCREEN_LARGE = "screen-large"
HOLD_OLD_SHELL_LARGE = "old-shell-large"
# The request an older host builds of its screen, and the most it sends.
_OLD_HOST_REQUEST_BYTES = 65536
# Fleet's session states (``fleet.model.classify_session``) of a session that rests: idle, never
# used, or silent past the session window with its process alive.
RESTING_STATES = frozenset({"idle", "unused", "stale"})


def answer_delivery_wait(harness: str, sid: str, state: str | None = None) -> str:
    """``old-shell`` | ``no-shell`` | a `held` word | ``""``: what a sent answer to this session waits for.

    ``state`` is the session's Fleet state; only a resting one waits on the person."""
    if (state not in RESTING_STATES or harness not in ("claude", "opencode")
            or not isinstance(sid, str) or not _SID.fullmatch(sid)):
        return ""
    binding, reason = exact_binding(harness, sid)
    if binding is None:
        return ANSWER_WAIT_NO_SHELL if harness == "claude" and reason == "attachment-unavailable" else ""
    # The courier's last reading of this window, kept on its waiting messages (``held``): a size the
    # window cannot read is the cause, whatever release it runs. An older host's `draft` may be no text
    # at all (12-23), so there the release is named.
    held = _held_word(harness, sid)
    if held in (HOLD_SCREEN_LARGE, HOLD_OLD_SHELL_LARGE):
        return held
    return ANSWER_WAIT_OLD_SHELL if release_behind(binding) else held


def _held_word(harness, sid):
    """What only the person ends, that a message still waiting for this session was last held on, else ``""``."""
    try:
        rows = _peer_message()._pending_rows(recipient={"harness": harness, "session_id": sid})
        for row in rows:
            held = str(((row or {}).get("held") or {}).get("reason") or "")
            if (row or {}).get("state") == "pending" and held in (HOLD_SCREEN_LARGE, HOLD_OLD_SHELL_LARGE,
                                                                  "draft", "input-unknown"):
                return held
    except Exception:  # noqa: BLE001 - an unreadable store names no cause
        pass
    return ""


def mark_answer_waits(items, states=None):
    """Mark each sent message answer of the shared board with what it waits for (``answer_wait``).

    Read live by a surface (Fleet's collector), never stored: a window's shell and release are
    not part of the answer record. ``states`` maps ``(harness, session_id)`` to the session's
    Fleet state; a session missing from it is not known and gets no reason. A wait with no
    session to take it says that instead.
    """
    states = states or {}
    for item in items or ():
        if (isinstance(item, dict) and item.get("answer") == "sent" and item.get("kind") == "message"
                and item.get("owner_state") not in ("none", "successor")):
            owner = item.get("owner") if isinstance(item.get("owner"), dict) else {}
            harness = item.get("harness") or owner.get("harness")
            sid = item.get("session_id") or owner.get("session_id")
            wait = answer_delivery_wait(harness, sid, states.get((harness, sid)))
            if wait:
                item["answer_wait"] = wait
            else:
                item.pop("answer_wait", None)
    return items


def pane_seat(info, harness: str | None = None, *, rows=None, birth=None) -> dict | None:
    """The one attachment whose PTY owner is this pane's foreground: the pane's seat.

    A shell-wrapped pane's foreground is the retained PTY owner (broker), not the
    native TUI on its inner PTY. When that owner's exact birth leads the pane's
    foreground group and its attachment is valid (births, parentage and descent
    re-read by ``valid_binding``), the attachment's native session is the pane's
    seat. Callers use this one fact instead of re-proving it per step.
    """
    if not isinstance(info, dict):
        return None
    group = info.get("foreground_process_group_id")
    pids = {row.get("pid") for row in info.get("foreground_processes") or () if isinstance(row, dict)}
    if type(group) is not int or group <= 1 or group not in pids:
        return None
    if birth is None:
        def birth(pid):
            row = process(pid)
            return row["start"] if row else None
    joined = []
    for binding in bindings(harness=harness) if rows is None else rows:
        owner = "broker" if "broker_pid" in binding else "host"
        if binding.get(owner + "_pid") == group and birth(group) == binding.get(owner + "_start"):
            joined.append(binding)
    return joined[0] if len(joined) == 1 else None


def reservation_pane_seat(harness, sid, pid=None, *, binding=None, native_pid=None, native_start=None):
    """Resolve a reservation using a shell attachment and its terminal owner.

    The panel and Fleet already know the attachment. A statusline or the
    steward's lineage reader starts from a process in that terminal instead.
    In both cases the foreground group must still belong to the same window.
    """
    if harness not in HARNESSES or not sid:
        return None
    tools = str(Path(__file__).resolve().parents[1] / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    try:
        from fleet.collectors import procscan
        import session_tidy

        if binding is not None:
            if not valid_binding(binding, harness=harness, sid=sid):
                return None
            pid = binding["host_pid"]
        if not pid:
            return None
        current = process_row.row(int(pid))
        if current is None:
            return None
        if native_pid == pid and native_start is None:
            native_start = current["start"]

        # Look up the terminal server's child, whose environment identifies
        # the pane. An inherited pane hint further down the tree is not proof.
        for _ in range(32):
            parent = process_row.row(current["parent"]) if current["parent"] > 1 else None
            if parent is None:
                return None
            server = str(procscan._comm_of(parent["pid"]) or "").lower()
            if "herdr" in server or "tmux" in server:
                break
            current = parent
        else:
            return None
        group = current["tpgid"]
        if not current["tty"] or group <= 1:
            return None
        candidates = [binding] if binding is not None else bindings(harness=harness, sid=sid)
        owner = pane_seat({"foreground_process_group_id": group, "foreground_processes": [{"pid": group}]},
                          harness, rows=candidates)
        if not owner or owner.get("sid") != sid or owner.get("harness") != harness:
            return None
        if native_pid is not None and owner.get("native_pid") != native_pid:
            return None
        if native_start is not None and owner.get("native_start") != native_start:
            return None
        env = procscan.read_environ(current["pid"])
        if "tmux" in server:
            pane = session_tidy.terminal_tmux_pane(env)
            return session_tidy._pane_seat_of(pane, endpoint="") if pane else None
        pane = str(env.get("HERDR_PANE_ID") or "").strip()
        if pane:
            return session_tidy._pane_seat_of(pane, endpoint=session_tidy._env_endpoint_scope(env))
    except (ImportError, OSError, ValueError, TypeError, KeyError):
        return None
    return None


PASSTHROUGH = "passthrough"


# Why a shell seat's screen could not be read; tidy names the cause in its one notice line.
SCREEN_HOST_OUTDATED = "shell-host-outdated"   # a host started before it learned `screen`
SCREEN_EDITOR_OPEN = "shell-editor-open"       # settings, the Fleet explorer or a question holds the keys
SCREEN_NO_ANSWER = "shell-no-answer"           # no or no usable answer
SCREEN_LARGE = "shell-screen-large"            # too large a screen for one answer: its input box is not read


def screen_lines(screen):
    """``(lines, "")`` for a screen the host sent, as ``(char, faint)`` cell rows, else ``(None, why)``.

    The host sends every native row, each up to its last non-blank cell; the judgments read it whole.
    A run the host drew in reverse video (a TUI's cursor block) is ``[text, dim, true]`` and its
    cells ``(char, faint, True)``; an older host sends ``[text, dim]`` only, with no such evidence."""
    if not isinstance(screen, list):
        return None, "screen-unavailable"
    rows = []
    for runs in screen:
        if not isinstance(runs, list):
            return None, "screen-unavailable"
        line = []
        for run in runs:
            if (not isinstance(run, list) or len(run) not in (2, 3) or not isinstance(run[0], str)
                    or type(run[1]) is not bool or run[2:] not in ([], [True])):
                return None, "screen-unavailable"
            line.extend(((char, run[1], True) if run[2:] else (char, run[1])) for char in run[0])
        rows.append(line)
    return rows, ""


def native_screen(binding: dict):
    """The screen a key typed into this seat's pane reaches, as ``(char, faint)`` cell lines.

    A wrapped pane shows the shell's panel and frame around the native screen;
    draft, form and footer judgments read the native cells the host parses.
    While a shell editor (settings, the Fleet explorer, a question) holds the
    outer keys the host says so (``focused``); typed input would land there, not
    in the native box these cells show, so that is None like no answer.
    ``PASSTHROUGH`` only when the host relays the pane raw: the pane is then the
    native screen and its keys go straight to native.
    """
    return native_screen_reason(binding)[0]


def native_screen_reason(binding: dict, *, seen: dict | None = None):
    """``(lines | None | PASSTHROUGH, reason)``: :func:`native_screen` and, for None, why.

    ``seen``, when given, receives the answering screen's ``epoch`` (the host's count of the
    input it took, which moves with every key): a later ``status`` with the same epoch has
    taken no key since these cells."""
    result = control(binding, "screen")
    if seen is not None and isinstance(result, dict) and result.get("ok"):
        seen["epoch"] = result.get("epoch")
    if isinstance(result, dict) and result.get("ok") is False:
        if result.get("reason") == "display-unavailable":
            return PASSTHROUGH, ""
        if result.get("reason") == "unsupported-operation":
            return None, SCREEN_HOST_OUTDATED
        if result.get("reason") == "screen-large":
            return None, SCREEN_LARGE
    if isinstance(result, dict) and result.get("ok") and result.get("focused") is True:
        return None, SCREEN_EDITOR_OPEN
    screen = (result.get("screen") if isinstance(result, dict) and result.get("ok")
              and result.get("focused") is False else None)
    lines, _why = screen_lines(screen)
    return (lines, "") if lines is not None else (None, SCREEN_NO_ANSWER)


def open_panel(harness: str, sid: str) -> dict:
    """A display request keeps the caller's exact native address throughout."""
    binding, reason = exact_binding(harness, sid)
    return control(binding, "panel", expanded=True) if binding else {"ok": False, "reason": reason}


def input_latency(harness: str, sid: str) -> dict | None:
    """Read the exact attachment's aggregate timings in milliseconds."""
    binding, _ = exact_binding(harness, sid)
    result = control(binding, "input-latency") if binding else {}
    metrics = result.get("input_latency") if result.get("ok") else None
    return metrics if isinstance(metrics, dict) else None


def _peer(stream: socket.socket) -> tuple[int, int]:
    """(pid, uid) of a connected unix socket's other end.

    Linux: SO_PEERCRED. macOS: LOCAL_PEERPID and LOCAL_PEERCRED at SOL_LOCAL (0); Python
    exports neither number there under these names. Elsewhere OSError, never a guess.
    """
    peercred = getattr(socket, "SO_PEERCRED", None)
    if peercred is not None:
        pid, uid, _gid = struct.unpack("3i", stream.getsockopt(socket.SOL_SOCKET, peercred, 12))
        return pid, uid
    if sys.platform == "darwin":
        (pid,) = struct.unpack("i", stream.getsockopt(0, 2, 4))
        _version, uid = struct.unpack_from("II", stream.getsockopt(0, 1, 76))
        return pid, uid
    raise OSError("unix socket peer credentials unavailable")


def control(binding: dict, operation: str, **fields) -> dict:
    """One bounded request to the same live attachment, never a different fallback."""
    if not valid_binding(binding):
        return {"ok": False, "reason": "attachment-changed", "not_started": True}
    identity = {key: binding[key] for key in
                ("harness", "sid", "incarnation", "host_pid", "host_start", "native_pid", "native_start")}
    if "broker_pid" in binding:
        identity.update(broker_pid=binding["broker_pid"], broker_start=binding["broker_start"])
    request = {**fields, "op": operation, **identity}
    if operation == "retire-keys":
        # The caller can hold the source card lock while waiting for this RPC.
        # A host delayed beyond the transport budget must leave the keys alone.
        request["deadline_ms"] = time.monotonic_ns() // 1_000_000 + 2000
    raw = (json.dumps(request, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    if len(raw) > MAX_CONTROL_BYTES:
        return {"ok": False, "reason": "control-too-large", "not_started": True}
    started = False
    try:
        info = Path(binding["socket"]).lstat()
        if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise ValueError("unsafe socket")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
            stream.settimeout(2)
            stream.connect(binding["socket"])
            peer_pid, uid = _peer(stream)
            if peer_pid != binding["host_pid"] or uid != os.getuid() or not valid_binding(binding):
                raise ValueError("attachment peer changed")
            started = True
            stream.sendall(raw)
            response = bytearray()
            limit = MAX_SCREEN_BYTES if operation == "screen" else MAX_CONTROL_BYTES
            while b"\n" not in response:
                chunk = stream.recv(min(65536, limit + 1 - len(response)))
                if not chunk:
                    raise ValueError("incomplete control response")
                response.extend(chunk)
                if len(response) > limit:
                    raise ValueError("control response too large")
            result = json.loads(response.partition(b"\n")[0])
            if (not isinstance(result, dict) or any(result.get(key) != val for key, val in identity.items())):
                raise ValueError("control response identity changed")
            return result
    except (OSError, ValueError, TypeError, struct.error):
        return {"ok": False, "reason": "control-unavailable", "not_started": not started}



def resolve_target(target: str) -> tuple[dict | None, str]:
    """Pin a full native address or a unique confirmed Fleet display tag."""
    if not isinstance(target, str):
        return None, "target-not-found"
    if ":" in target:
        harness, sid = target.split(":", 1)
        if harness not in HARNESSES or not _SID.fullmatch(sid):
            return None, "target-not-found"
        return exact_binding(harness, sid)
    tag = target[1:-1] if re.fullmatch(r"\[[0-9a-fA-F]{2}\]", target) else target
    if not re.fullmatch(r"[0-9a-fA-F]{2}", tag):
        return None, "target-not-found"
    registry_root()
    from fleet import session_tags
    try:
        identities = [key for key, row in session_tags._read(session_tags._path()).items()
                      if row["tag"] == tag.lower() or tag.lower() in session_tags._held(row)]
    except (OSError, ValueError, TypeError):
        return None, "fleet-tag-unavailable"
    if len(identities) != 1:
        return None, "fleet-tag-ambiguous" if identities else "fleet-tag-not-found"
    return exact_binding(*identities[0])

def display_panel(harness: str, sid: str, *, expanded: bool = True) -> dict:
    binding, reason = exact_binding(harness, sid)
    if binding is None:
        return {"ok": False, "reason": reason}
    return control(binding, "panel", expanded=bool(expanded))


def _peer_message(file="peer-message.py"):
    """`peer-message` (or, named, another utility such as `peer-steward`), loaded once in this backend."""
    import importlib.util
    name = "hearting_shell_" + file[:-3].replace("-", "_")
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(file))
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


def _hold(binding, status):
    """Why the window keeps a message, in the receiving host's own word (``status().hold``).

    A host from before that word names only its state; an older release than the one installed
    takes the message once its window is reopened or typed in (``old-shell``)."""
    hold = status.get("hold") if status.get("ok") else ""
    if hold == "unobserved" and release_behind(binding) and _old_host_screen_large(binding):
        return HOLD_OLD_SHELL_LARGE
    if isinstance(hold, str) and hold:
        return hold
    if status.get("state") == "blocked":
        return "form"
    if status.get("state") in ("working", "submitting"):
        return "busy"
    return ANSWER_WAIT_OLD_SHELL if status.get("ok") and "hold" not in status and release_behind(binding) else "unobserved"


def _old_host_screen_large(binding):
    """True when an older host's own screen request is past what it sends (64 KiB), measured on its
    ``screen`` answer: the request it builds carries the same rows with its binding."""
    result = control(binding, "screen")
    if not result.get("ok") or not isinstance(result.get("screen"), list):
        return False
    request = {"id": 1, "op": "readiness", "binding": binding, "screen": result["screen"], "state": "idle"}
    return len(json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode()) + 1 > _OLD_HOST_REQUEST_BYTES


def _held_detail(step, answer):
    """What a refusal of this window read (``held`` beside its hold word): the step that refused
    (``status`` or ``inject``), the host's ``state`` and ``empty``, what its reading of the input box
    had beside the text (``saw``), and an inject's own refusal."""
    detail = {"step": step}
    if isinstance(answer.get("saw"), str) and 0 < len(answer["saw"]) <= 32:
        detail["saw"] = answer["saw"]
    if isinstance(answer.get("state"), str) and len(answer["state"]) <= 16:
        detail["state"] = answer["state"]
    if isinstance(answer.get("empty"), bool):
        detail["empty"] = answer["empty"]
    if isinstance(answer.get("refused"), str) and 0 < len(answer["refused"]) <= 32:
        detail["refused"] = answer["refused"]
    if not answer.get("ok", True) and isinstance(answer.get("reason"), str) and step == "status":
        detail["refused"] = answer["reason"][:32]
    return detail


def _wake_courier(harness, sid):
    """Wake the existing runner for this session's waiting message (a host's ``courier-wake``).

    Only a message still ``pending`` for this exact session wakes it, and only a live runner
    (the one its duty keeps) is woken: nothing is sent or started here."""
    try:
        rows = _peer_message().pending_messages({"harness": harness, "session_id": sid})
        if not any((row or {}).get("state") == "pending" for row in rows):
            return False
        import peer_obligations
        import shared_readiness
        return bool(shared_readiness.wake_runner(peer_obligations.ObligationStore().root))
    except Exception:  # noqa: BLE001 - a wake is an acceleration; the courier still retries
        return False


def peer_text_row(row) -> bool:
    """A peer's own text (no runtime producer): the only row an OpenCode plugin callback takes over
    from the screen. A courier-sent row (answer, notice) carries a ``producer_binding``."""
    return not (isinstance(row, dict) and row.get("producer_binding") is not None)


FIRST_INPUT_WAIT = "awaiting-first-input-receipt"
FIRST_INPUT_CLOSED = "first-input-round-ended"


def _first_input_closed_reason(harness, session_id, *, by_window=False):
    """What a sender is told about a window row its home round ended without."""
    if by_window:
        return ("그 창의 다른 첫 입력이 이미 세션을 만든 뒤에 봉인되어 첫 입력이 되지 못함 · "
                "그 창의 지금 세션 주소 %s:%s로 다시 보내면 됨" % (harness, session_id))
    if session_id:
        return ("사람이 먼저 입력해 세션을 만들었음(또는 골랐음) · 그 창의 지금 세션 주소 %s:%s로 다시 보내면 됨"
                % (harness, session_id))
    return "사람이 먼저 입력해 세션을 만들었음 · 그 창은 지금 다음 홈 회차라 그 창 주소로 다시 보내면 됨"


def _tell_first_input_closed(peer, row):
    """Tell a closed window row's sender, once, and record how it went (its outcome word).

    A request is cancelled with the reason and its record keeps its own notice (``request``); a plain
    message's sender gets one notice from the window's address (``sent``, or ``send-failed``, which the
    runner tries again while the row's delay notice stays open)."""
    import peer_request
    closed = row.get("first_input_closed") or {}
    reason = closed.get("reason") or ""
    requests = [item["id"] for item in peer_request.delivery_ref_refs(row) if item["role"] == "request"]
    if requests:
        for request_id in requests:
            peer_request.close_unreceived(request_id, reason)
        notice = next((ref for ref in (((peer_request.load(request_id) or {}).get("cancel") or {}).get("notice_ref")
                                       for request_id in requests) if ref), None)
        peer.note_window_close_notice(row["ref"], "request", notice)
        return "request"
    sender = row.get("from") or {}
    if not peer._valid_transfer_endpoint(sender):
        peer.note_window_close_notice(row["ref"], "no-sender")
        return "no-sender"
    window = row["to"].get("name") or row["to"]["pane_id"]
    body = "[알림] 창 %s에 보낸 글(ref %s)은 들어가지 않고 닫혔습니다: %s." % (window, row["ref"], reason)
    try:
        notice = peer_request.send_notice(body, {"harness": row["to"]["harness"], "session_id": None, "name": window},
                                          sender, refs=["first-input-closed:" + row["ref"], row["ref"]])
    except (OSError, ValueError):
        notice = ""
    outcome = "sent" if notice else "send-failed"
    peer.note_window_close_notice(row["ref"], outcome, notice or None)
    return outcome


def tell_first_input_closed(row):
    """The runner's retry of a closed window row's notice that did not go (``send-failed``)."""
    return _tell_first_input_closed(_peer_message(), row)


def first_input_close_outcome(row):
    """How a closed window row's notice went (``note_window_close_notice``), None while untold."""
    closed = (row or {}).get("first_input_closed")
    return closed.get("notice") if isinstance(closed, dict) else None


def _close_first_input(peer, ref, harness, session_id, *, by_window=False):
    """Close a window row its home round ended without and tell its sender once.

    Only the pass that closes the row tells. When another pass holds the row (it reserved or bound
    it first), nothing is closed and its own outcome stands."""
    reason = _first_input_closed_reason(harness, session_id, by_window=by_window)
    closed = peer.close_window_row(ref, reason, session_id)
    if closed is None:
        if (peer._read_pending(ref) or {}).get("first_input_closed"):
            return {"ok": False, "reason": FIRST_INPUT_CLOSED, "not_started": True}
        return {"ok": False, "reason": "peer-delivery-already-claimed", "not_started": True}
    _tell_first_input_closed(peer, closed)
    return {"ok": False, "reason": FIRST_INPUT_CLOSED, "not_started": True}


def _opened_for(row) -> bool:
    """Whether Hearting opened the row's window for it: a typed handoff, or `start`'s first text."""
    return isinstance(row.get("handoff"), dict) or row.get("start_input") is True


def _deliver_first_input(peer, ref: str, harness: str, row) -> dict:
    """A row bound to a window with no session yet: its first input.

    Only the native process that held the window when the row was sealed takes it (the row's
    ``first_input_process``: same pid and birth). Codex admits only a typed handoff, or the first
    text of the `start` that opened the window, in its untouched startup seat.
    On OpenCode it also takes only the home round it was sealed in (the
    seat's ``round``). While that native's seat is in that round its host submits one row through
    the ordinary ``inject`` (idle, empty composer, no other first input of the round in flight): the
    earliest sealed of the round's waiting rows, so a request sent first is the first input. The
    submission makes the session, and the native's own receipt binds the row to it (``peer-message``
    receive). Once the same native holds that session, the rows of its round sealed before its first
    input was received are bound to it (``bind_window_rows``) and leave as any row of that session
    does (OpenCode: its plugin callback). A draft, a form or a turn holds it; so does a person's click
    or typed key since the last submitted turn (``unsettled``: OpenCode's focus may have left its
    empty composer). A row whose round ended without it (the person opened a session there first,
    typed or picked, or the window is in a later home round) is closed and its sender told once
    (``_close_first_input``): it never enters a session the person opened for their own work.
    Another process in the window never takes a row. A row with no trailer can never be bound, so it
    is never submitted here."""
    proof = peer.pending_first_input_process(row) if row else None
    if (proof is None or proof["harness"] != harness
            or harness != "opencode" and not (harness == "codex" and _opened_for(row))):
        return {"ok": False, "reason": "target-session-unresolved", "not_started": True}
    if row.get("first_input_closed"):
        return {"ok": False, "reason": FIRST_INPUT_CLOSED, "not_started": True}
    if row.get("no_trailer"):
        return {"ok": False, "reason": "awaiting-native-receiver", "not_started": True}
    seats = [binding for binding in bindings(harness=harness)
             if (binding["native_pid"], binding["native_start"]) == (proof["pid"], proof["start"])]
    if len(seats) != 1:
        return {"ok": False, "reason": "target-process-changed", "not_started": True}
    seat = seats[0]
    rows = peer.window_first_input_rows(proof)
    home_round = peer.window_home_round(row)
    mates = [other for other in rows
             if not other.get("first_input_closed") and peer.same_home_round(other, home_round)]
    in_flight = any(other["ref"] != ref and peer.pending_delivery_recipient(other) is None
                    and (other.get("rpc_claim") or other.get("state") in ("unverified", "queued"))
                    for other in mates)
    if seat["sid"] != "-":
        if harness == "codex":
            # The typed handoff courier uses the native queue if the SID was
            # observed before submission. An input already sent waits for ACK. A `start`'s
            # first text is bound to that session here and leaves by the same queue.
            if row.get("start_input") and peer._first_input_process_is_current(proof, seat["sid"]):
                peer.bind_pending_recipient(ref, {"harness": harness, "session_id": seat["sid"],
                    "pane_id": proof["pane_id"]}, process_proof=proof, unsubmitted=True)
            return {"ok": False, "reason": FIRST_INPUT_WAIT, "not_started": True}
        peer.bind_window_rows(proof, {"harness": harness, "session_id": seat["sid"]}, rows)
        current = peer._read_pending(ref)
        bound = peer.pending_delivery_recipient(current)
        if bound is not None and (current or {}).get("state") == "pending":
            return deliver_pending(ref, harness, bound["session_id"])
        if (current or {}).get("state") != "pending" or in_flight:
            # Submitted, or its round's first input is: that input's receipt binds the session it made.
            return {"ok": False, "reason": FIRST_INPUT_WAIT, "hold": FIRST_INPUT_WAIT, "not_started": True}
        target = {"harness": harness, "session_id": seat["sid"], "pane_id": proof["pane_id"]}
        maker = peer._window_session_maker(rows, target)
        return _close_first_input(peer, ref, harness, seat["sid"],
                                  by_window=maker is not None and peer.same_home_round(maker, home_round))
    seat_round = seat.get("round") if type(seat.get("round")) is int else None
    if home_round is not None and seat_round is not None and seat_round != home_round:
        return _close_first_input(peer, ref, harness, None)
    waiting = [other for other in mates if other.get("state") == "pending" and not other.get("no_trailer")
               and not peer._request_withdrawn(other)]
    first = min(waiting, key=lambda other: (other.get("created", 0), other["ref"]), default=None)
    if row.get("state") != "pending" or (first is not None and first["ref"] != ref) or in_flight:
        # One first input per round, the earliest sealed: the rest wait for the session it makes.
        return {"ok": False, "reason": FIRST_INPUT_WAIT, "hold": FIRST_INPUT_WAIT, "not_started": True}
    before = control(seat, "status", courier=True)
    if not before.get("ok") or before.get("state") != "idle" or not before.get("empty"):
        return {"ok": False, "reason": "not-idle-empty", "hold": _hold(seat, before), "not_started": True,
                "held": _held_detail("status", before)}
    reserved = peer.reserve_pending_first_input(ref, {"harness": harness, "pane_id": proof["pane_id"]}, proof)
    if reserved is None:
        return {"ok": False, "reason": "peer-delivery-already-claimed", "not_started": True}
    result = control(seat, "inject", ref=ref, claim=reserved["rpc_claim"], epoch=before.get("epoch"))
    if result.get("not_started") is True and result.get("reason") in ("not-idle-empty", "input-changed"):
        result = {**result, "hold": str(result.get("hold") or "unobserved"),
                  "held": _held_detail("inject", result)}
    if result.get("not_started") is True:
        if not peer.release_unstarted_pending_write(reserved, receipt="session-shell-not-started"):
            peer.release_pending_herdr_claim(reserved, receipt="session-shell-not-started")
    elif result.get("ok"):
        peer.mark_pending_prompt_queued(ref, reserved["rpc_claim"], receipt="native-first-input-submitted")
    return result


def deliver_pending(ref: str, harness: str, sid: str | None) -> dict:
    """Use the existing peer claim once; socket acceptance is not a receipt.

    ``sid`` None is a row bound to a window with no session yet (``_deliver_first_input``)."""
    if harness not in ("claude", "opencode") and not (harness == "codex" and sid is None):
        return {"ok": False, "reason": "native-queue-required", "not_started": True}
    # A request revision superseded or cancelled before delivery is not sent (peer_request).
    peer = _peer_message()
    try:
        row = peer._read_pending(ref)
    except Exception:
        row = None
    if row and peer._request_withdrawn(row):
        return {"ok": False, "reason": "request-withdrawn", "not_started": True}
    if sid is None:
        bound = peer.pending_delivery_recipient(row) if row else None
        if bound is None:
            try:
                return _deliver_first_input(peer, ref, harness, row)
            except (OSError, ValueError):
                return {"ok": False, "reason": "peer-pending-unavailable", "not_started": True}
        sid = bound["session_id"]
    if harness == "codex":
        return {"ok": False, "reason": "native-queue-required", "not_started": True}
    if harness == "opencode" and peer_text_row(row):
        # OpenCode peer rows reach the session through its plugin callback
        # (`pendingPeerDelivery`: promptAsync plus exact-history ACK), not by
        # typing into its screen: a paste there is cancelled by selection and
        # callback changes, leaving only the text in the composer while the row
        # sits queued until the next submission. Leave the row pending for the
        # plugin path; Claude keeps the screen inject below. A runtime row (a
        # question's answer, a notice: it carries a `producer_binding`) stays on
        # the courier's own path below, with its bundle, order, bytes and receipt.
        return {"ok": False, "reason": "awaiting-native-callback", "hold": "awaiting-native-callback",
                "not_started": True}
    binding, reason = exact_binding(harness, sid)
    if binding is None:
        return {"ok": False, "reason": reason, "not_started": True}
    # `courier`: this reading is a delivery's; a host that turns it away wakes the courier
    # again once the window is free (an older host ignores the word).
    before = control(binding, "status", courier=True)
    if not before.get("ok") or before.get("state") != "idle" or not before.get("empty"):
        return {"ok": False, "reason": "not-idle-empty", "hold": _hold(binding, before), "not_started": True,
                "held": _held_detail("status", before)}
    recipient = {"harness": harness, "session_id": sid}
    # The exact Claude shell and receive hook use the same ordering policy.
    prior = peer.prior_peer_delivery(row, recipient) if row and row["state"] == "pending" else None
    delivery_ref = ref
    waiting = None
    if prior is not None:
        waiting = {"ok": False, "reason": "awaiting-prior-peer-message",
                   "hold": "awaiting-prior-peer-message", "not_started": True}
        if prior["state"] != "pending":
            return waiting
        delivery_ref = prior["ref"]
    try:
        reserved = peer.reserve_pending_herdr(delivery_ref, recipient, receipt="session-shell-inflight")
    except BlockingIOError:
        reserved = None
    if reserved is None:
        return waiting or {"ok": False, "reason": "peer-delivery-already-claimed", "not_started": True}
    result = control(binding, "inject", ref=delivery_ref, claim=reserved["rpc_claim"], epoch=before.get("epoch"))
    if result.get("not_started") is True and result.get("reason") in ("not-idle-empty", "input-changed"):
        # The host's own inject check turned it away after a free reading: say so, with its word
        # (an older host names none), so this refusal is told apart from the reading's.
        result = {**result, "hold": str(result.get("hold") or "unobserved"),
                  "held": _held_detail("inject", result)}
    if result.get("not_started") is True:
        if not peer.release_unstarted_pending_write(reserved, receipt="session-shell-not-started"):
            peer.release_pending_herdr_claim(reserved, receipt="session-shell-not-started")
    elif result.get("ok"):
        peer.mark_pending_prompt_queued(delivery_ref, reserved["rpc_claim"])
    # This call still reports the requested ref's outcome when it moved an older one.
    return waiting or result


def _codex_native_frame(binding):
    """One well-formed reading of the native footer rows of this window, else None."""
    first = control(binding, "native-selection")
    frame = first.get("native_frame") if first.get("ok") else None
    if (not isinstance(frame, dict) or type(frame.get("revision")) is not int
            or frame["revision"] < 0 or type(frame.get("epoch")) is not int or frame["epoch"] < 0
            or not isinstance(frame.get("lines"), list)
            or len(frame["lines"]) > 8 or any(not isinstance(s, str) for s in frame["lines"])
            or sum(len(s) for s in frame["lines"]) > 16384):
        return None
    return frame


def _codex_selected_root(binding):
    """Join stable raw native footer selection to this TUI's fresh root ownership."""
    from pane_ownership import _codex_current_footer, _process, _registered_worker, _runtime
    from fleet.collectors import codex, procscan

    def same_owner():
        return (valid_binding(binding)
            and read_binding(binding_path("codex", binding["host_pid"])) == binding
            and _runtime(binding["native_pid"]) == ("codex", False)
            and not _registered_worker(binding["native_pid"]))

    if (binding.get("harness") != "codex" or not valid_binding(binding)
            or read_binding(binding_path("codex", binding["host_pid"])) != binding):
        return {"selected_sid": None}
    frame = _codex_native_frame(binding)
    if frame is None:
        return None
    if not same_owner():
        return {"selected_sid": None}
    if frame.get("invalid") is True:
        return {"selected_sid": None}
    record = _process(binding["native_pid"])
    if (not record or str(record[5]) != binding["native_start"]
            or not record[3] or record[2] != record[4]):
        return {"selected_sid": None}
    state, selected = _codex_current_footer(frame["lines"])
    if state != "current":
        return {"selected_sid": None} if state == "invalid" else None
    pid, birth = binding["native_pid"], binding["native_start"]
    native_sid = codex.session_id_of_process(pid, fresh=True)
    if native_sid and native_sid != selected:
        return {"selected_sid": None}
    # Membership corroborates the native viewport; alone it never selects one
    # of several roots retained by a shared daemon after /resume. A TUI with no
    # daemon (--no-daemon) has no membership; there the exact process-native
    # proof of the same thread corroborates it instead.
    env = procscan.read_environ(pid)
    member = codex.process_for_thread(selected, environ=env, fresh=True)
    # A window reopened while its thread's turn ran has neither: Codex keeps naming the window
    # before it. There the command that reopened this window corroborates its footer.
    reopened = (member is None and not native_sid
                and codex_reopened_owner(selected, env) == (pid, birth))
    if member != (pid, birth) and not (member is None and native_sid == selected) and not reopened:
        return {"selected_sid": None}
    latest_native = codex.session_id_of_process(pid, fresh=True)
    if latest_native and latest_native != selected:
        return {"selected_sid": None}
    second = control(binding, "native-selection")
    later = second.get("native_frame") if second.get("ok") else None
    if not isinstance(later, dict) or _process(pid) != record or not same_owner():
        return {"selected_sid": None}
    if later != frame:
        # Only a repaint (a working turn's spinner) between the reads: the same
        # selection and no input. That is no stable observation, so the
        # independent native proof decides, as when no frame is available. A
        # reopened window has no such proof and its first event comes in a working
        # turn: there the same rows read twice, in the same input epoch, stand.
        repaint = (type(later.get("revision")) is int and later["revision"] > frame["revision"]
                   and {**later, "revision": frame["revision"]} == frame)
        if not repaint:
            return {"selected_sid": None}
        if not reopened:
            return None
    return {"selected_sid": selected, "native_revision": frame["revision"], "native_epoch": frame["epoch"]}


def _codex_current_root(pid, birth, sid):
    """Current native proof, or the same attachment's stable native selection.

    True is proved current, False proved a different (or no longer the same) root,
    and None means no root could be observed this once: the native lookup saw
    nothing and no stable selection proved one either. Callers that only need
    permission treat None exactly as False; only a caller deciding refuse-or-defer
    tells them apart."""
    from fleet.collectors import codex
    before = process(pid)
    if before is None or before["start"] != str(birth):
        return False
    current = codex.session_id_of_process(pid, fresh=True)
    if current and current != sid:
        return False
    attached = [row for row in bindings(harness="codex")
                if row["native_pid"] == pid and row["native_start"] == str(birth)]
    if len(attached) > 1:
        return False
    proved = False
    if attached:
        selected = _codex_selected_root(attached[0])
        # An unselected seat ('-', a new Codex before its first message) names no root: only a
        # footer that names one decides for it. One it could not read or refused leaves the
        # answer to the native's own proof, as with no seat, so an unreadable frame at the first
        # start hook cannot keep the seat '-' until a later start or selection.
        if selected is not None and (selected.get("selected_sid") or attached[0]["sid"] != "-"):
            proved = True
            current = selected.get("selected_sid")
    after = process(pid)
    if not after or after["start"] != before["start"]:
        return False
    if current == sid:
        return True
    return False if proved or current is not None else None


def codex_launch_thread(binding) -> str:
    """The thread this Codex window's command reopened (`codex resume <id>`), else ""."""
    if not valid_binding(binding, harness="codex"):
        return ""
    from pane_ownership import _THREAD_ID_RE
    from session_route_resume import resume_command
    words = [os.fsdecode(part) for part in process_row.argv(binding["native_pid"]) or () if part]
    reopening, sid = resume_command("codex", words[1:])
    return sid if reopening and _THREAD_ID_RE.fullmatch(sid or "") else ""


def codex_reopened_thread(binding) -> str:
    """The thread an unspoken Codex window was reopened with, else "".

    Codex runs its start hook at the first turn, so until then the seat stays '-'. The
    command is only the number to ask about: `codex_reopened_shown` has Codex confirm it."""
    return codex_launch_thread(binding) if (binding or {}).get("sid") == "-" else ""


def codex_reopened_owner(sid, env, *, expected_service=None):
    """``(pid, birth)`` of the one window reopened with ``sid`` that Codex names no window for, else None.

    A thread whose turn runs when its window is reopened keeps the origin of the window before it
    (``codex.thread_unclaimed``), so the new one has no membership. Its command alone is no proof,
    as it may have moved on: the caller joins it to the footer."""
    from fleet.collectors import codex
    rows = [row for row in bindings(harness="codex")
            if row["sid"] == sid or row["sid"] == "-" and codex_launch_thread(row) == sid]
    if len(rows) != 1 or codex_launch_thread(rows[0]) != sid:
        return None
    pid, birth = rows[0]["native_pid"], rows[0]["native_start"]
    return ((pid, birth) if codex.thread_unclaimed(sid, pid, env, expected_service=expected_service)
            else None)


def codex_reopened_shown(binding, sid) -> bool:
    """Whether that window still shows ``sid``, by Codex's own answer; every doubt is False.

    A window that moved on before its first turn (/new, /fork, /resume) keeps its command
    line. Its app-server then names the other thread beside or instead of ``sid``, and the
    footer, when it can be read, must name ``sid`` too. A TUI without that app-server keeps
    the old conversation file open after /new, so there only the footer can confirm it. The
    footer also confirms a window its app-server names no thread for (`codex_reopened_owner`)."""
    from fleet.collectors import codex, procscan
    if not sid or codex_reopened_thread(binding) != sid:
        return False
    pid, birth = binding["native_pid"], binding["native_start"]
    env = procscan.read_environ(pid)
    home = env.get("CODEX_HOME") or os.path.join(env.get("HOME") or os.path.expanduser("~"), ".codex")
    if not codex.rollout_exists_for_session_id(sid, homes=[home]):
        return False
    native = codex.session_id_of_process(pid, fresh=True)
    if native != sid and (native or codex_reopened_owner(sid, env) != (pid, birth)):
        return False
    selected = _codex_selected_root(binding)
    if (selected.get("selected_sid") != sid if selected is not None
            else codex.process_for_thread(sid, environ=env, fresh=True) != (pid, birth)):
        return False
    return read_binding(binding_path("codex", binding["host_pid"])) == binding


def codex_reopened_moved(binding, sid, origins) -> bool:
    """Whether Codex itself names another thread for the window reopened with ``sid``.

    ``origins`` is one reading of its app-server, None when that did not answer. Only evidence of a move counts: the app-server or the footer naming another thread, alone or
    beside ``sid``. An app-server that does not answer, and a footer hidden by a draft or a menu,
    say nothing, so a number once confirmed is not lost while the server is busy."""
    from fleet.collectors import codex
    from pane_ownership import _codex_current_footer
    if codex.threads_of_process(binding["native_pid"], origins) - {sid}:
        return True
    state, named = _codex_current_footer((_codex_native_frame(binding) or {}).get("lines"))
    return state == "current" and named != sid


def codex_windows_left() -> list[dict]:
    """The unspoken windows that moved on from the thread they were reopened with, by pane.

    The windows of one app-server share one reading of it, so a save does not wait for a
    server that does not answer once per window."""
    from fleet.collectors import codex, procscan
    left, answers = [], {}
    for row in bindings(harness="codex", sid="-"):
        sid = codex_reopened_thread(row)
        if not sid:
            continue
        env = procscan.read_environ(row["native_pid"])
        home = env.get("CODEX_HOME") or env.get("HOME")
        if home not in answers:
            answers[home] = codex._daemon_thread_origins(env, fresh=True)
        if codex_reopened_moved(row, sid, answers[home]):
            left.append({"sid": sid, "pane": env.get("HERDR_PANE_ID") or "",
                         "socket_path": env.get("HERDR_SOCKET_PATH") or ""})
    return left


def answer_attachment_shape(value):
    """Static private-claim validation; historical receipts need no live process."""
    keys = {"schema", "harness", "sid", "incarnation", "host_pid", "host_start",
            "native_pid", "native_start", "socket"}
    if not isinstance(value, dict) or set(value) not in (keys, keys | {"broker_pid", "broker_start"}):
        return False
    return bool(value.get("schema") == SCHEMA and value.get("harness") == "codex"
        and isinstance(value.get("sid"), str) and _SID.fullmatch(value["sid"])
        and isinstance(value.get("incarnation"), str) and re.fullmatch(r"[0-9a-f]{32,64}", value["incarnation"])
        and isinstance(value.get("socket"), str) and os.path.isabs(value["socket"])
        and "\0" not in value["socket"] and len(os.fsencode(value["socket"])) < 104
        and all(type(value.get(key + "_pid")) is int and value[key + "_pid"] > 1
                and isinstance(value.get(key + "_start"), str) and value[key + "_start"].isdigit()
                for key in (("host", "native", "broker") if "broker_pid" in value else ("host", "native"))))


def answer_attachment_current(value):
    """The same attachment and current root immediately before an answer effect.

    Three values: True (proved current), False (proved changed or different), and
    None (could not be read this once: a lookup raised, or the published attachment
    itself could not be read). Permission callers treat None as not current, as
    before; refusing a delivery is reserved for the proved False."""
    try:
        if not answer_attachment_shape(value) or not valid_binding(value):
            return False
        try:
            published = read_binding(binding_path("codex", value["host_pid"]), raise_unread=True)
        except OSError:
            return None
        if published != value:
            return False
        return _codex_current_root(value["native_pid"], value["native_start"], value["sid"])
    except Exception:
        return None


def _lifecycle_owner(harness: str, sid: str, env: dict):
    """The actual native TUI, including a callback run by its shared daemon."""
    import session_tidy
    from pane_ownership import _caller_runtime, _registered_worker
    owner, service = _caller_runtime(os.getpid(), harness)
    if owner is None:
        return None
    if service:
        if harness != "codex":
            return None
        from fleet.collectors import codex, procscan
        daemon = (owner[0], str(owner[5]))
        selected = (codex.process_for_thread(sid, environ=env, expected_service=daemon)
                    or codex_reopened_owner(sid, env, expected_service=daemon))
        if selected is None:
            return None
        pid, birth = selected
        me = process(pid)
        if me is None or me["start"] != str(birth) or _registered_worker(pid):
            return None
        # The daemon retains its first client's environment. Only this proved
        # TUI's initial environment can name its own private PTY attachment.
        env = procscan.read_environ(pid)
        if session_tidy.is_worker(env) or not _codex_current_root(pid, birth, sid):
            return None
    else:
        if session_tidy.is_worker(env):
            return None
        me = process(owner[0])
        birth = str(owner[5])
    current = process(me["pid"]) if me is not None else None
    if current is None or current["start"] != str(birth):
        return None
    return current, env


def lifecycle(harness: str, event: str, sid: str, *, env=None, source: str = "",
              seq: int | None = None) -> None:
    """Silent native hook report, separate from all prompt classification.

    A start carries the native's own start reason (``clear`` keeps the process and its
    model, spec E9 rule 34 (f)). A caller can capture ``seq`` in monotonic
    microseconds before a read that could outlast a later event."""
    env = os.environ if env is None else env
    native_model = env.get("HEARTING_SHELL_NATIVE_MODEL")
    if harness not in HARNESSES or not _SID.fullmatch(sid or ""):
        return
    if harness != "codex" and not env.get("HEARTING_SHELL_SOCKET"):
        return
    # The official callback is the SID source. A native registry can appear
    # after SessionStart, so requiring its prior SID would lose that first
    # report forever. The host separately checks this owner's exact PTY.
    try:
        selected = _lifecycle_owner(harness, sid, env)
    except Exception:
        return  # An unavailable native observation never blocks the hook.
    if selected is None:
        return
    me, env = selected
    endpoint, token = env.get("HEARTING_SHELL_SOCKET"), env.get("HEARTING_SHELL_TOKEN")
    if not endpoint or not token:
        return
    if seq is None:
        import time
        seq = time.monotonic_ns() // 1000
    req = {"op": "event", "harness": harness, "sid": sid, "event": event,
           "token": token, "pid": me["pid"], "start": me["start"], "seq": seq}
    if isinstance(native_model, str) and 0 < len(native_model) <= 128 and all(ord(c) >= 32 and ord(c) != 127 for c in native_model):
        req["native_model"] = native_model
    if event == "start" and source in {"startup", "resume", "clear", "compact"}:
        req["source"] = source
    if (_report(endpoint, req).get("reason") != "selection-changed" or harness != "codex"
            or not any(row["native_pid"] == me["pid"] and row["native_start"] == me["start"]
                       for row in bindings(harness="codex", sid="-"))):
        return
    # The seat still names no thread: Codex runs no start hook for a window reopened while its
    # thread's turn ran, and a start may have come while the footer could not be read. This
    # event's thread was proved the window's current one above, so it is selected first.
    _report(endpoint, {**req, "event": "select"})
    _report(endpoint, {**req, "seq": seq + 1})


def _report(endpoint, req) -> dict:
    """The host's answer to one lifecycle event; ``{}`` when there is none."""
    try:
        with socket.socket(socket.AF_UNIX) as stream:
            stream.settimeout(0.5)
            stream.connect(endpoint)
            stream.sendall((json.dumps(req) + "\n").encode())
            answer = json.loads(stream.recv(MAX_RECORD_BYTES))
    except (OSError, ValueError):
        return {}
    return answer if isinstance(answer, dict) else {}


def publish_binding(value: dict) -> bool:
    """Derived, birth-bound attachment in Fleet's existing registry."""
    if not valid_binding(value):
        return False
    import tempfile
    path = binding_path(value["harness"], value["host_pid"])
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".session-shell-", delete=False) as output:
        temp = Path(output.name)
        try:
            os.chmod(temp, 0o600)
            json.dump(value, output, ensure_ascii=False)
            output.flush()
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
    if value["sid"] != "-":  # an unselected seat has no session to tag
        from fleet.session_tags import assign_observed
        assign_observed(value["harness"], value["sid"], pid=value["native_pid"], proc_start=value["native_start"])
    return True


def _plain(value, limit=256):
    if not isinstance(value, str):
        return ""
    return " ".join("".join(c if ord(c) >= 32 and ord(c) != 127 else " " for c in value).split())[:limit]


_NOTICE_TAG = re.compile(r"^\[[^\]]{1,16}\]\s*")
_NOTICE_BATCH = re.compile(r"^(?:묶음|batch)\s+[A-Za-z0-9][A-Za-z0-9._-]{0,63}:\s*")
_NOTICE_RANGE = re.compile(r"(?:,\s*)?\b(?:byte|rowid)\s+[\d,]+–[\d,]+\s*/\s*\S+\s+[\d,]+")


def quiet_notice_line(text):
    """The panel's line for a tidy result that ended well (11-16): the words a person reads, without
    the machine's own (the `[tidy]` tag, the batch id, the undo command and a byte or rowid range), under
    the one lead word `session_shell.tidy_done`. The notice itself (what the session receives) is unchanged."""
    line = " ".join(str(text or "").split())
    at = line.rfind("mem tidy-undo")
    cut = line.rfind(" — ", 0, at) if at >= 0 else -1
    if cut >= 0:
        line = line[:cut]
    line = _NOTICE_BATCH.sub("", _NOTICE_TAG.sub("", line))
    line = re.sub(r"\(\s*\)", "", _NOTICE_RANGE.sub("", line))
    line = " ".join(line.split()).strip(" ·")
    from fleet.config import ui_text
    return ui_text("session_shell.tidy_done", text=line) if line else ""


def _codex_footer_plan(values, sid, pid, status_rows, painted_rows, *, padding="", panel_lines=None, detail_lines=None):
    """Conceal Codex's thread-id field, and known native fields the common area painted.

    The panel names a session by its number and title, so the shell owns the
    managed footer's thread-id field outright: the value stays on the inner
    screen, where shell-wrapped identification reads it. Every other field still
    yields only to the same value the common area actually painted (``common``).
    """
    from fleet.collectors import procscan
    from fleet.render_cells import _half_up
    import codex_tui_config
    env = procscan.read_environ(pid)
    home = env.get("CODEX_HOME")
    if not home and env.get("HOME"):
        home = str(Path(env["HOME"]) / ".codex")
    if not home:
        return None, None
    observed = codex_tui_config.managed_status_line_observation(home, argv=procscan._read_argv(pid))
    path = str(Path(home) / "config.toml")
    if not observed or not sid:
        return None, path
    model, effort, percent = values.get("model"), values.get("effort"), values.get("ctx_pct")
    common = bool(status_rows and (panel_lines is not None or painted_rows[:len(status_rows)] == status_rows)
                  and model and type(percent) in (int, float) and 0 <= percent <= 100)
    painted = ("\n".join(detail_lines) if detail_lines is not None
               else "\n".join("".join(text for text, _key in row) for row in status_rows or ()))
    title = _plain(values.get("title"), 512)
    # Long names may be clipped even in expanded mode. Preserve the native row
    # whenever it carries a full name which the common area did not paint.
    titles = [sid, *([title] if title and title in painted else [])]
    branch = values.get("branch")
    if branch and branch != "no-git" and branch not in painted:
        common = False
    fields = {
        "thread-id": [sid], "thread-title": list(dict.fromkeys(titles)),
        "git-branch": [branch.removesuffix("*")] if branch and branch != "no-git" else None,
        "context-used": ["Context " + str(_half_up(percent)) + "% used"] if common else None,
        "model-with-reasoning": [_plain(model) + (" " + _plain(effort) if effort else "")] if common else None,
    }
    quotas = {label: used for label, used, _reset in values.get("quota_windows") or ()}
    for item, label, labels in (("five-hour-limit", "5h", ("5h",)),
                               ("weekly-limit", "7d", ("7d", "Weekly"))):
        used = quotas.get(label)
        options = []
        if type(used) in (int, float) and 0 <= used <= 100:
            used = _half_up(used)
            for name in labels:
                options.extend((f"{name}: {100-used}% left", f"{name} {100-used}% left",
                                f"{name} {100-used}% remaining", f"{name} {used}% used"))
        fields[item] = options or None
    plan = {"sid": sid, "config": observed, "common": common,
            "fields": [fields.get(item) if item == "thread-id" or common else None for item in observed["items"]],
            "lines": [padding + "".join(text for text, _key in row) for row in status_rows or ()]}
    if panel_lines is not None and detail_lines:
        plan.update(presentation="session-panel", lines=panel_lines, detail_lines=detail_lines)
    return plan, path


_RECEIPT_STATES = frozenset({"submitted", "received", "applied"})


def session_questions(harness, sid, *, view=None, retained=(), elsewhere=None, display_reads=None):
    """The exact session's canonical board; retained IDs read receipts only.

    Only what the person can answer here now is a question in this panel (11-14): the
    answerable ones first, then the person's own answers still showing their receipt. A wait
    not answerable here (its existing ``answerable``/``reason``) is no question in the block;
    ``elsewhere`` (a list, when given) receives it, for the one guidance line. An answer the
    person sent and that still travels (``answer: sent``) is out of the session's wait index
    and in no count, yet comes here as its receipt: the panel's one dim line (rule 5).
    A question already shown has left the session's waits only when a complete observation
    leaves it out (11-22): with none (missing, past its display time, the producer's failure
    record) and none that lists it at all, it stands as its own request says.

    After its own, a window has every question of a closed one that nobody took on (12-29,
    ``human_wait_state.open_to_every_window``), each with ``asker``: who asked, by session and number. Once a
    window answers one, its receipt is that window's alone. ``left`` is a question that is another window's now:
    the editor keeps it only while the person reads it, and it says so.
    """
    import time
    import human_wait_state
    import questions
    describe = questions.describe
    if display_reads is not None:
        describe = partial(describe, read_selected=partial(human_wait_state.read_selected_request,
                                                           display_reads=display_reads))
    view = view if isinstance(view, dict) else human_wait_state.cached_view(request=False) or {}
    observed, me, now = view.get("complete") is True, {"harness": harness, "session_id": sid}, time.time()
    ids = set(view.get("by_session", {}).get((harness, sid), ()))
    answerable, shared, receipts, current = [], [], [], set()
    for item in view.get("items", ()):
        owner, taker = item.get("owner") or {}, item.get("taker")
        if taker or item.get("answer") != "sent" and owner != me and human_wait_state.open_to_every_window(item, now):
            described = (_closed_window_question(item, item.get("registered_owner") or owner, describe)
                         if taker in (None, me) else {})
            listed_as = (shared if described.get("answerable") is True else receipts
                         if taker == me and described.get("request_state") in _RECEIPT_STATES else None)
            if listed_as is not None:
                current.add(item["id"])
                listed_as.append(described)
            elif elsewhere is not None and described.get("taker") == me:
                current.add(item["id"])         # whether its answer went is not known: the window that gave it says so
                elsewhere.append(described)
        elif ((item.get("id") in ids or item.get("answer") == "sent" and item.get("source") != "S3") and not item.get("stale")
                and owner.get("harness") == harness and owner.get("session_id") == sid):
            current.add(item.get("id"))
            described = describe(item, now=time.time())
            if described.get("answerable") is True:
                answerable.append(described)
            elif described.get("request_state") in _RECEIPT_STATES:
                receipts.append(described)
            elif elsewhere is not None:
                elsewhere.append(described)
    # Every question by its full id: the count and the popup's `i/N` and Tab reach the last one.
    result = answerable + shared + receipts
    # A current wait left out above stays out: a retained display reference keeps only a
    # question that has left this session's waits (its receipt), never one judged here.
    known = {item["id"] for item in result} | current
    listed = {item.get("id"): item for item in view.get("items", ())}
    for old in list(retained or ()):
        if not isinstance(old, dict) or old.get("id") in known:
            continue
        if not isinstance(old.get("id"), str) or not re.fullmatch(r"S[1-4]:[A-Za-z0-9:_-]{1,256}", old["id"]):
            continue
        asker = _asker(old.get("asker"))
        item = {"id": old["id"], "source": old["id"][:2], "owner": dict(me)}
        described = _closed_window_question(item, asker, describe) if asker else describe(item, now=time.time())
        if described.get("revision") == old.get("revision"):
            if asker and described.get("taker") != me and not _left_this_panel(described, listed.get(old["id"]), observed):
                continue
            if (described.get("answerable") is True and not observed and old["id"] not in listed
                    and (described.get("request_state") or "open") == "open"):
                # No observation says it left, and none lists it (as `stale`, say): it stands as its own request says (11-22).
                result.insert(sum(1 for row in result if row.get("answerable") is True), described)
                known.add(described["id"])
                continue
            # No active input comes from a retained display reference; it has left this
            # session's waits, so an open one reads as closed (spec E9 rule 54 (e)).
            if described.get("answerable"):
                described["reason"] = "retained-display-no-longer-current"
            described["answerable"] = False
            result.append(described)
            known.add(described["id"])
    return result


def _asker(value):
    """The closed window a displayed question names (``asker``), as the panel's host gives it back, or None."""
    if (not isinstance(value, dict) or value.get("harness") not in HARNESSES
            or not isinstance(value.get("session_id"), str) or not _SID.fullmatch(value["session_id"])):
        return None
    number = value.get("window")
    return {"harness": value["harness"], "session_id": value["session_id"],
            **({"window": number} if isinstance(number, str) and re.fullmatch(r"[0-9a-f]{2}", number) else {})}


def _closed_window_question(item, asker, describe):
    """One question of a closed window as this window's panel shows it: read where it was asked, with who asked."""
    import time
    owner = {key: asker.get(key) for key in ("harness", "session_id")}
    described = describe({**item, "owner": owner}, now=time.time())
    number = item.get("window") or asker.get("window")
    return {**described, "asker": {**owner, **({"window": number} if number else {})}}


def _left_this_panel(described, row, observed):
    """Mark (``left``) a closed window's question this panel showed and that is not one to answer here any more: answered
    elsewhere, or its window's again. False when nothing is to be said of it: it is as old as any wait that folds.
    ``row``: what the shared view lists of it. While nothing observes the waits, an open one stays as it stood."""
    if described.get("request_state") in _RECEIPT_STATES:
        described.update(answerable=False, reason="answered-elsewhere")
        described.pop("request_state")
    elif described.get("answerable") is True:
        if row is None and not observed:
            return True
        if row is not None and row.get("fold"):
            return False
        if row is not None:
            described.update(answerable=False, reason="asking-window-open")
    described["left"] = True
    return True


def _footer_path(cwd):
    """The working folder as the last line writes it: the home folder as ``~`` (spec E9 rule 60)."""
    text = _plain(cwd, 1024) if isinstance(cwd, str) else ""
    home = os.path.expanduser("~").rstrip("/")
    if text and home and (text == home or text.startswith(home + "/")):
        text = "~" + text[len(home):]
    return text


def _panel_common_rows(panel, columns):
    """The rows the panel paints for the values Codex's footer repeats, as painted.

    The host yields duplicate footer paint only while every one of these rows is
    on screen exactly; a wrapped or joined row simply keeps the footer visible.
    """
    from fleet.explorer.grid import cell_width
    text = lambda name: "".join(part["text"] for part in panel.get(name) or ()).strip()
    head, selected, context, quota = text("head"), text("selected"), text("context"), text("quota")
    git = text("git")  # Its own row below the repo row (spec rule 15).
    if columns >= 64:
        first = " │ ".join(part for part in (head, selected, context) if part)
        rows = [first, git] if cell_width(first) <= columns - 4 else [" │ ".join(p for p in (head, selected) if p), context, git]
    else:
        # Beside the native area the Git row is painted without the worktree count (spec E9
        # rule 37 (a)): the row compared is the row painted.
        side_git = text("git_side") if panel.get("git_side") is not None else git
        rows = [head, side_git, selected, context]
    return [row for row in rows + [quota] if row]


def messages_since_input(messages, display):
    """Spec E9 rule 49 (c): the folded strip's `MESSAGES ←N`, the kept messages received since
    the person's last input in this session (every kept one before any input). Display only."""
    human_at = ((display or {}).get("human") or {}).get("at")
    human_at = human_at if type(human_at) in (int, float) else 0
    return sum(1 for row in messages or () if isinstance(row, dict) and row.get("way") == "←"
               and type(row.get("at")) in (int, float) and row["at"] > human_at)


def memory_since_input(items, display):
    """12-14: the records tab's new-memory dot count — shown memory records saved since
    the person's last input in this session (every shown one before any input), the
    same basis as ``messages_since_input``. Display only; unreadable times never count."""
    human_at = ((display or {}).get("human") or {}).get("at")
    human_at = human_at if type(human_at) in (int, float) else 0
    return sum(1 for row in items or () if isinstance(row, dict)
               and type(row.get("at")) in (int, float) and row["at"] > human_at)


_SENT_CACHE: dict = {}
_REQUEST_BODIES: dict = {}  # a sealed body never changes, so its text is kept by transfer ref
_REQUEST_BODY_BYTES = 16 * 1024
_REQUEST_VIEWS = 24
PAST_SECONDS = 7 * 86400      # how long a closed request stays one this window can read again


def _pending_row(peer, ref):
    """``(the pending row of ref, its path)``: the panel's shared reading of it, where this ledger reader has one."""
    drawn = getattr(peer, "drawn_pending", None)
    return drawn(ref) if drawn is not None else (peer._read_pending(ref), str(peer._pending_path(ref)))


def _request_deliveries(peer, record, watched, *more):
    """The pending rows of a request's own messages (its revisions, its answers, the cancel notice and ``more`` refs), by ref."""
    refs = [revision["transfer_ref"] for revision in record["revisions"]]
    refs += [r.get("transfer_ref") for r in [*record["reports"], *(record.get("said") or ())]]
    refs.append((record.get("cancel") or {}).get("notice_ref"))
    refs += [ref for ref in more if ref not in refs]
    rows = {}
    for ref in refs:
        if not isinstance(ref, str) or not ref:
            continue
        try:
            rows[ref], path = _pending_row(peer, ref)
            watched[path] = None
        except Exception:
            rows[ref] = None
    return rows


def _current_revision(record):
    return next((r for r in reversed(record["revisions"]) if r.get("state") == "current"),
                record["revisions"][-1] if record["revisions"] else {})


def _request_body(peer, ref):
    """The sealed body of one request revision, at most 16 KiB (a read page, not a transfer)."""
    held = _REQUEST_BODIES.get(ref)
    if held is not None:
        return held
    try:
        payload = peer.read_peer_payload(ref) or {}
        raw = str(payload.get("body") or "").encode("utf-8")[:_REQUEST_BODY_BYTES]
        text = raw.decode("utf-8", "ignore")
    except Exception:
        return ""
    if len(_REQUEST_BODIES) > 64:
        _REQUEST_BODIES.clear()
    _REQUEST_BODIES[ref] = text
    return text


def _add_discussion_groups(peer_request, views, watched, now):
    """Read each visible pair once, supplementing the session's own record snapshots."""
    from fleet.model import DONE_AFTERGLOW_MIN
    from fleet.session_panel import discussion_afterglow_expired, discussion_anchor

    groups = {}
    for view in views:
        record = view["record"]
        anchor = peer_request.discussion_parent(record)
        if anchor and discussion_anchor(record):
            groups.setdefault(anchor, []).append(view)
    for anchor, group in groups.items():
        known = {view["record"]["id"]: view["record"] for view in group}
        root = known.get(anchor)
        record = root or group[0]["record"]
        pair = record.get("discussion_pair")
        pair = pair if isinstance(pair, dict) else {}
        other_id = pair.get("id") if root else anchor
        other_path = None
        if isinstance(other_id, str) and other_id not in known:
            with contextlib.suppress(ValueError, OSError):
                other_path = peer_request._record_path(other_id)
                watched[str(other_path)] = None

        try:
            closed_at = max(float(r.get("updated") or 0) for r in known.values())
            if not isinstance(pair.get("summary"), (str, dict)):
                # Without the synthesis the pair can still be active until the deadline.
                closed_at = max(closed_at, record["discussion_deadline"])
            expired = (all(r["state"] in peer_request._CLOSED_STATES for r in known.values())
                       and discussion_afterglow_expired(group, now, closed_at))
        except Exception:  # noqa: BLE001 -- a display read never stops the panel: an odd record is read as before
            expired = False
        if expired and other_path is not None:
            # A participant may have closed its own record well before a later synthesis.
            # A fresh write on the other file needs a read. Keep watching it either way.
            try:
                expired = now - other_path.stat().st_mtime >= DONE_AFTERGLOW_MIN * 60
            except FileNotFoundError:
                pass
            except OSError:
                expired = False
        if expired:
            for view in group:
                view["discussion_expired"] = True
            continue

        with contextlib.suppress(Exception):
            records = peer_request.discussion_records(record, known=known)
            for view in group:
                view["group"] = records
            for item in records:
                watched[peer_request.record_path_shown(item["id"])] = None


def _topic_rounds(views, discussions):
    """What this session's request records tell of a topic's rounds (``discussion_rounds.live``), None where it has none (12-22)."""
    if not any(view.get("side") == "out" and view["record"].get("topic") for view in views or ()):
        return None
    import discussion_rounds
    return discussion_rounds.live(views, discussions)


def _request_views(harness, sid, now, errors=None, *, read_context=None):
    """``(views, watched)``: what this session sent and received as requests, read from the
    request records (the index only narrows which; never the recent-message tail), with the
    delivery rows of their messages. The files read are watched so a change repaints the panel.

    A read that fails shows no request lines, and says why: its reason is appended to
    ``errors`` (the panel keeps it beside its content, never on screen)."""
    try:
        import peer_request
        listing = peer_request.session_requests(harness, sid, read_context=read_context, closed_within=PAST_SECONDS)
    except Exception as exc:  # noqa: BLE001 - a display read never stops the panel
        if errors is not None:
            errors.append("%s: %s" % (type(exc).__name__, str(exc)[:96]))
        return [], []
    views, watched = [], {}
    with contextlib.suppress(Exception):
        watched[str(peer_request.index_path())] = None  # a new request repaints the panel
    if not listing["out"] and not listing["in"]:
        return [], list(watched)
    peer = _peer_message()
    obligations = None
    for side in ("in", "out"):
        # Open work is never cut for its count; only closed requests are, and only
        # the first views read a body (the panel opens one at a time).
        closed_views = 0
        for index, record in enumerate(listing[side]):
            closed = record["state"] in peer_request._CLOSED_STATES
            if closed and now - float(record.get("updated") or 0) > PAST_SECONDS:
                continue
            if closed:
                closed_views += 1
                if closed_views > _REQUEST_VIEWS:
                    continue
            current = _current_revision(record)
            # A discussion's box reads its follow-up once one is sent: that message's delivery, and whether its session ended.
            sent = current.get("transfer_ref")
            if not closed and peer_request.discussion_revision(record, current.get("n")) and current.get("followups"):
                sent = current["followups"][-1]
            rows = _request_deliveries(peer, record, watched, sent)
            with contextlib.suppress(Exception):
                watched[peer_request.record_path_shown(record["id"])] = None
            gone = False
            if side == "out" and not closed and sent:
                try:
                    if obligations is None:
                        from peer_obligations import ObligationStore
                        obligations = ObligationStore(peer.peer_state_root())
                    duty = obligations.get("message-" + sent) or {}
                    gone = (duty.get("state") == "cancelled"
                            and (duty.get("observation") or {}).get("reason") == "recipient-session-ended")
                except Exception:
                    gone = False
            body = ""
            if not closed and current.get("transfer_ref") and index < _REQUEST_VIEWS:
                body = _request_body(peer, current["transfer_ref"])
            views.append({"record": record, "side": side, "rows": rows, "gone": gone, "body": body})
    _add_discussion_groups(peer_request, views, watched, now)
    return views, list(watched)


def _past_sign(views, requests, discussions):
    """Whether something this session closed in the last seven days is not on the panel any more, as a short mark that changes when
    that does ("" for none): from the views the panel read for itself (12-22). What there is is read when the MESSAGES popup opens."""
    import peer_request
    shown = {row["id"] for row in [*requests, *discussions]}
    closed = [view["record"] for view in views if view["record"]["state"] in peer_request._CLOSED_STATES]
    gone = [record for record in closed if not shown & {record["id"], record.get("discussion_parent")}]
    # (past the most the panel reads of them there may be more, whatever it still shows)
    if not gone and len(closed) < _REQUEST_VIEWS:
        return ""
    return "%d:%s" % (len(gone), max(record.get("updated") or 0 for record in closed))


_SEALED_TRANSFERS: dict = {}


def _without_request_transfers(received, sent):
    """The recent messages without the transfers of a request (the request itself, a follow-up,
    a report, a cancel notice, a late answer): the route box's request line and its opened
    detail show that work once, so the message lists do not repeat it. A transfer is a request's
    when it carries the sealed ``request`` field (a received one through its transfer record, a
    sent one through the request ref its ledger record names). Display only."""
    import peer_request
    peer = _peer_message()

    def sealed(ref):
        # A transfer record never changes once written, so a read one is remembered.
        if ref in _SEALED_TRANSFERS:
            return _SEALED_TRANSFERS[ref]
        try:
            record = peer._read_transfer_record(ref)
            found = bool(record) and peer_request.valid_seal(record.get("request"))
        except Exception:  # noqa: BLE001 - an unreadable record stays an ordinary message
            return False
        if record:
            _SEALED_TRANSFERS[ref] = found
            if len(_SEALED_TRANSFERS) > 256:
                _SEALED_TRANSFERS.pop(next(iter(_SEALED_TRANSFERS)))
        return found

    # Only a peer message is looked up: a runtime notice never reaches the message list.
    kept_received = [row for row in received or ()
                     if not (isinstance(row, dict) and row.get("source") == "peer"
                             and isinstance(row.get("ref"), str) and sealed(row["ref"]))]
    kept_sent = [row for row in sent or ()
                 if not peer_request.delivery_ref_refs({"refs": row.get("refs")})]
    return kept_received, kept_sent


def _sent_peer_messages(sid, limit=8):
    """This session's own sent peer records (``to``, ``summary``, ``kind`` and the
    delivery ``status``; a later record of the same message updates its status), newest last.

    One bounded tail read of the existing ledger shard this session writes,
    reparsed only when the file changes; nothing else is opened. The record
    keeps a 200-character summary, not the whole body.
    """
    try:
        peer = _peer_message()
        shard = peer._ledger_path(sid)
        info = shard.stat()
    except Exception:
        return [], []
    key = (str(shard), info.st_ino, info.st_size, info.st_mtime_ns)
    held = _SENT_CACHE.get(sid)
    if held and held[0] == key:
        return held[1], [str(shard)]
    rows = []
    try:
        with shard.open("rb") as stream:
            stream.seek(max(0, info.st_size - 32768))
            raw = stream.read(32768).decode("utf-8", "replace").splitlines()
        for line in raw[1:] if info.st_size > 32768 else raw:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            source = record.get("from") if isinstance(record, dict) else None
            if (not isinstance(source, dict) or source.get("session_id") != sid
                    or not isinstance(record.get("summary"), str) or not isinstance(record.get("ts"), str)):
                continue
            try:
                from datetime import datetime
                at = datetime.fromisoformat(record["ts"].replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            delivery = record.get("delivery") if isinstance(record.get("delivery"), dict) else {}
            status = delivery.get("status") if isinstance(delivery.get("status"), str) else None
            message_id = record.get("message_id") if isinstance(record.get("message_id"), str) else None
            earlier = next((row for row in rows if message_id and row.get("message_id") == message_id), None)
            if earlier is not None:
                earlier["status"] = status or earlier.get("status")
                continue
            rows.append({"to": record.get("to") if isinstance(record.get("to"), dict) else {},
                         "summary": record["summary"][:400], "at": at, "message_id": message_id,
                         "kind": record.get("kind") if isinstance(record.get("kind"), str) else None,
                         "status": status,
                         "refs": [ref for ref in (record.get("refs") or ())[:8] if isinstance(ref, str)]
                         if isinstance(record.get("refs"), list) else []})
    except OSError:
        return [], [str(shard)]
    rows = rows[-limit:]
    _SENT_CACHE.clear()
    _SENT_CACHE[sid] = (key, rows)
    return rows, [str(shard)]


# This backend's last observation of its one exact live native session. A source
# that was not read keeps these cells (Fleet's native-reader rule); the next
# projection reads it again. Another SID, PID or start never borrows them.
_LAST_OBSERVED: dict = {}


def _observe_session(observe, harness, sid, pid, start):
    key = (harness, sid, pid, start)
    values, watched = observe(harness, pid, start, sid, previous=_LAST_OBSERVED.get(key, {}), wake_quota=True)
    _LAST_OBSERVED.clear()
    if values:
        _LAST_OBSERVED[key] = dict(values)
    return values, watched


# The shared style keys the panel paints by name (state glyphs and frame, harness names,
# the steward mark's two beats); the rest arrive already styled.
PANEL_STYLE_KEYS = ("dim", "loc_repo", "g_idle", "g_work", "g_dead", "g_blocked", "lvl_g", "lvl_y", "lvl_r",
                    "g_spin", "g_work_off", "tag_steward", "tag_steward_dim",
                    "zone_direct", "zone_dispatch", "zone_request",
                    # 11-27: a zone rule's line, the zone's hue dimmed.
                    "zoned_direct", "zoned_dispatch", "zoned_request",
                    # 11-18: the five fields' hues for a route's kind word (`kind_`) and its bracket (dim, plain, bold).
                    *("kind%s_%s" % (weight, field) for field in ("code", "lab", "design", "docs", "research")
                      for weight in ("", "q", "s", "b")),
                    "hb_claude", "hb_codex", "hb_opencode", "hb_other",
                    # Fleet's stage colors (`render_stages.route_stage_key`): a running stage lit, the others dimmed.
                    *("stg%d_%s" % (i, on) for i in range(5) for on in ("on", "off")))


def _panel_read_target(harness, sid, native_pid, native_start):
    """The session this panel READS: ``(sid, pid, start, parked)``.

    A Claude window whose conversation was sent to the background (``/bg``, or the left arrow
    on an empty prompt) stays the shell's viewer of the old session id, while the conversation
    goes on as another session in another process (``session_registry.parked_successor``, read
    live each time; it never stores the link). The panel then draws that session's route
    chain, context, NOW, peers and requests. Input, delivery and questions keep the host's own
    ids: only what the panel reads changes. No link, or any doubt, reads the host's own."""
    if harness == "claude" and native_pid:
        try:
            from fleet import session_registry
            found = session_registry.parked_successor(
                harness, sid, viewer_pid=int(native_pid), viewer_start=native_start)
        except Exception:
            found = None
        if found:
            return found["session_id"], found["pid"], found["proc_start"], found
    return sid, native_pid, native_start, None


def styled_parts(parts, *, colors=256, no_color=False) -> list:
    """``(text, key)`` parts as the panel paints them: the text and its key's look, plus a role where
    the panel reads one."""
    from fleet.palette import style_components
    from fleet.session_line import fresh_part
    # Spec E9 rule 50 (d): Git's `↑N`/`↓N` are marked so the panel can read them as the
    # rest of the Git words where it shows no hue (mono, eight colors).
    return [{"text": text, **style_components(key, colors=colors, no_color=no_color),
             **({"role": "git-fresh"} if fresh_part(text, key) else {})} for text, key in parts]


def block_labels(editor: int) -> dict:
    """The question block's words for a popup of ``editor`` cells (the editor and the tests read the same)."""
    from fleet.config import ui_text
    # Spec E9 rule 54: the five `answer_*` words say where a wait not answerable here is answered.
    states = ("open", "submitted", "received", "applied", "expired", "cancelled", "unknown",
              "answer_below", "answer_there", "answer_parent", "answer_sending", "answer_closed", "answer_elsewhere")
    labels = {key: ui_text("fleet.session_block." + key) for key in (
        *states, "choose", "choose_write", "writing", "writing_choices", "secret_writing_choices", "send", "navigate", "navigate_write",
        "text", "changed", "complete", "busy", "action_pending", "empty", "full", "more", "more_choose", "more_down",
        "more_page", "more_choices", "sent", "questions", "paste_stalled", "pasting",
        # 12-11: a question where several may be chosen (`{count}`: how many are on, filled by the editor).
        "multi_choose", "multi_choose_on")}
    # Why this window has not taken a sent answer yet, by its host's last reading (`lastHold`).
    for hold in ("screen_large", "draft", "input_unknown"):
        labels["hold_" + hold] = ui_text("peer.delivery.hold_" + hold)
    # 11-28: each waiting question's row leads with the folded strip's word (`◑답 대기`, `◑ to answer`).
    from fleet.session_line import answer_wait_word
    labels["waiting"] = answer_wait_word()
    if editor < 64:
        # 11-26: a narrow popup keeps `Enter send` and the line-break key while an answer is written: its
        # closing key's word is short enough that the key packing leaves out `Tab next` (then `↑ choices`)
        # first, so the three keys fit one row of a 50-cell popup (46 cells inside).
        for key in (*states, "navigate_write"):
            labels[key] = ui_text("fleet.session_block.compact_" + key)
    if editor < 50:
        # Review 1861: narrower still (46-48 cells, 42-44 inside) the closing key names Esc alone, so the line-break
        # key stays too.
        labels["navigate_write"] = ui_text("fleet.session_block.narrow_navigate_write")
    return labels


_PANEL_READS = None     # what this backend's one window read and shows (``runtime_observation.KeptReads``)


def _one_draw(projection):
    """One look at what every read of a projection shares, and each reading of the last one kept while the files
    it came from are the same (12-30: all windows are woken together by files they share, mostly with nothing new
    of their own)."""
    @wraps(projection)
    def draw(*args, **options):
        global _PANEL_READS
        registry_root()
        from runtime_observation import KeptReads
        if _PANEL_READS is None:
            _PANEL_READS = KeptReads()
        with _PANEL_READS.draw():
            return projection(*args, **options)
    return draw


def _display_reads():
    """The question reads of one draw, over the one lineage observation its other readers share."""
    import human_wait_state
    from peer_read_context import PeerReadContext
    from runtime_observation import current_draw
    lineage = PeerReadContext(compact_lineage=True, one_lineage_look=True)
    draw = current_draw()
    if draw is not None:
        draw.lineage = lineage
    with contextlib.suppress(Exception):    # (a reader that needs it looks again and says so itself)
        import dispatch_seat_handover
        dispatch_seat_handover._pass_lineage_graph(lineage, reuse_compact=True)
    return human_wait_state.PanelQuestionReads(lineage)


@_one_draw
def panel_projection(harness: str, sid: str, *, native_pid=None, native_start=None,
                     columns=100, rows=30, state="unknown", expanded=True, native_context=None,
                     native_badges=None, retained_questions=(), pane_binding=None, answer_busy=False,
                     upgrade_note="", upgrade_reason="", native_model=None, popup_columns=None, table_columns=None, side=False) -> dict:
    """No collection pass: read the same exact native display and question APIs. ``side``: the panel stands beside the native area
    and open, so it draws RESOURCES (the shared producer takes the host sample only for such a panel)."""
    import time
    registry_root()
    import human_wait_state
    import session_tidy
    from fleet.prompt_line import last_input
    from fleet.session_tags import assigned_tag
    from fleet.session_line import line_segments
    from fleet.session_line import status_lines
    from fleet.session_block import block_lines, block_sections, question_presentations
    from fleet.palette import style_components
    from fleet.config import ui_text
    from fleet.session_view import observe
    from fleet.session_work import observe as observe_work, open_count, recent_memory, shown_records
    from fleet.session_panel import MEMORY_ITEMS, discussion_rows, presentation, request_rows, resource_rows, resource_summary, usage_rows
    from fleet.session_line import peer_message_rows
    read_sid, read_pid, read_start, parked = _panel_read_target(harness, sid, native_pid, native_start)
    display_reads = _display_reads()
    elsewhere, request_errors = [], []
    with display_reads.lineage.pinned_lineage():
        counts, route = human_wait_state.cached_statusline(harness, read_sid, display_reads=display_reads)
        # 12-01: a live producer only late keeps the last route rows (no question fields).
        view = (human_wait_state.cached_view(request=False, display_reads=display_reads)
                or human_wait_state.late_route_view(display_reads=display_reads) or {})
        board = session_questions(harness, sid, view=view, retained=retained_questions, elsewhere=elsewhere,
                                  display_reads=display_reads)
        with _seat_lineage(display_reads.lineage) as relations:
            request_views, request_paths = _request_views(harness, read_sid, time.time(), request_errors, read_context=relations)
            seats = _seats_moved(relations)
    if side and expanded:
        human_wait_state.note_resources_wanted()
    try:
        seat = session_tidy.resolve_seat(harness, env={}, sid=sid)
    except session_tidy.FolderUnnamed:
        seat = None  # 12-11: no folder to name, no project seat; its received and tidy lines are none
    reservation_seat = None
    if pane_binding is not None:
        try:
            reservation_seat = reservation_pane_seat(
                harness, sid, binding=pane_binding,
                native_pid=native_pid, native_start=native_start)
        except Exception:
            reservation_seat = None
    display = session_tidy.prompt_display(seat, harness, sid) if seat is not None else {}
    received = display.get("received") or []
    peers = ["⇄ " + _plain(row.get("sender") or row.get("sender_harness") or "peer")
             + " · " + _plain(row.get("text"), 160) for row in received[-2:]]
    tag = assigned_tag(harness, read_sid)
    tag = f"[{tag}]" if tag and not str(tag).startswith("[") else str(tag or "[?]")
    values, watched = _observe_session(observe, harness, read_sid, read_pid, read_start) if native_pid else ({}, [])
    if parked:
        # The window's own record ends the link when it changes: watch it for the next projection.
        from fleet import session_registry
        watched.append(os.fspath(Path(session_registry.registry_path("claude", parked["viewer_pid"]))))
    # The native OpenCode sidebar already owns this display value. It does not
    # establish an effective policy, process liveness or input readiness.
    if (harness == "opencode" or harness == "codex" and values.get("ctx_pct") is None) and type(native_context) in (int, float) and 0 <= native_context <= 100:
        values["ctx_pct"] = native_context
    mcp = native_badges.get("mcp") if harness == "opencode" and isinstance(native_badges, dict) else None
    if (isinstance(mcp, dict) and set(mcp) == {"total", "connected", "failed"}
            and all(type(mcp[key]) is int and 0 <= mcp[key] <= 999 for key in mcp)):
        values["mcp"] = mcp
    if harness == "claude" and isinstance(native_badges,dict):
        values.update(native_route=native_badges.get('native_route'),native_wait=native_badges.get('native_wait'))
    # Fleet's steward mark, from the same role evidence Fleet's collector reads (markers and
    # relations); no collection pass. A failed read shows no mark. It is read for the session
    # the panel shows (``read_sid``): beside another session's number it would be that one's mark.
    try:
        from fleet.collectors import steward as steward_role
        values["steward"] = bool(steward_role.role_flag(harness, read_sid, cwd=values.get("cwd")))
    except Exception:
        values["steward"] = False
    # The answer wait this panel counts is every wait of this session a person must answer
    # (11-14), wherever it is answered: the questions its block answers, and the ones answered
    # in another place (a Claude native request, a marker question), which stand as one line
    # saying where (``wait_guide``). A finished one (closed, expired, an answer on its way)
    # waits for no one; a blocked owner is its parent agent's.
    answerable = sum(1 for item in board if item.get("answerable") is True
                     and (item.get("request_state") or "open") == "open")
    from fleet.session_block import unanswerable_state
    def place(item):
        state = item.get("request_state")
        return (state if state in {"expired", "cancelled"} or state == "unknown" and not item.get("reason")
                else unanswerable_state(item.get("reason"), own=True))
    elsewhere = [item for item in elsewhere if human_wait_state.person_wait(item)
                 and place(item) not in {"expired", "cancelled", "answer_closed", "answer_sending"}]
    waiting = answerable + len(elsewhere)
    values.update(harness=harness, tag=tag, native_sid=sid if harness == "codex" else None,
                  state=state, route_label=_plain(route),
                  answer_wait=(None if not counts else waiting if waiting
                               else None if counts[0] < 0 and counts[1] > 0 else 0))
    if elsewhere:
        word = ui_text("fleet.session_block." + ("compact_" if columns < 64 else "") + place(elsewhere[0]))
        values["wait_place"] = word
        values["wait_guide"] = str(len(elsewhere)) + " " + ui_text("fleet.session_block.questions") + " · " + word
    no_color = "NO_COLOR" in os.environ
    colors = 256 if "256color" in os.environ.get("TERM", "") or os.environ.get("COLORTERM") else 8
    # A terminal that says it takes 24-bit color (the COLORTERM it already reads): the moving
    # rule's breath may use it (spec E9 rule 47); every other color stays a 256-color index.
    if os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit"):
        colors = 1 << 24
    def styled(parts):
        return styled_parts(parts, colors=colors, no_color=no_color)
    segments = styled(line_segments(values, columns))
    # Spec E9 rules 37 (b), 46 (c): the repo's newest saved memory records, five at most (11-16; the
    # journal Fleet reads, read again only when it changed); their headlines ride the open-work
    # query below.
    memory_rows, memory_paths = recent_memory(values.get("cwd"), MEMORY_ITEMS)
    work, work_paths = observe_work(values.get("cwd"),
                                    tuple(row["headline_id"] for row in memory_rows if row.get("headline_id")))
    if memory_rows:
        values["memory_recent"] = shown_records(memory_rows, work)
        values["memory_latest"] = values["memory_recent"][0]
    watched.extend(work_paths)
    watched.extend(memory_paths)
    human_line = last_input(display, time.time())
    lines = block_lines(values, columns=columns, rows=rows, questions=board, here=tag, route=_plain(route),
                        received=peers, human=human_line,
                        work=(str(open_count(work)) + " open · " + _plain(work[0].get("headline"))) if work else "")
    prefix, tail = block_sections(values, columns=columns, route=_plain(route), received=peers,
                                 human=human_line,
                                 work=(str(open_count(work)) + " open · " + _plain(work[0].get("headline"))) if work else "")
    # 11-15: a question reads whole in the popup at its own width; the panel draws each
    # question's summary at the panel's width inside its frame.
    editor = popup_columns or max(20, columns - 4)
    question_presentations(board, editor, native_wait=values.get("native_wait"), brief_columns=columns - 4, here=tag)
    for item in board:
        for question in item.get("questions") or ():
            question["display"] = {key: ([styled(line) for line in value]
                                         if key not in ("head", "brief_line", "brief_word") else styled(value))
                                   for key, value in question["display"].items()}
    labels = block_labels(editor)
    if pane_binding:
        try:
            from fleet import herdr_projection
            projector = getattr(herdr_projection, "project_panel", None)
            if projector is not None:
                # Mirror the local single action slot for optional metadata;
                # this restrictive display hint never grants input authority.
                available = [dict(item, answerable=False, reason="action-pending")
                             if answer_busy and item.get("answerable") else item for item in board]
                available += elsewhere  # counted with the rest, answered in their own place
                projector(pane_binding, values, available)
        except Exception:
            pass  # Optional metadata cannot interrupt this terminal's display.
    native_footer = None
    native_owned = (native_badges or {}).get("owned", ()) if isinstance(native_badges, dict) else ()
    panel = presentation(values, view, harness, read_sid, columns, native_owned=native_owned,
                         display=display, now=time.time())
    # 11-18: when the producer last read this session's routes (epoch seconds, down to the minute so the
    # projection changes at most once a minute for it): the route popup's first screen says as of when it stands.
    observed = view.get("observed_at")
    panel["route_read_at"] = (int(observed) // 60 * 60
                              if isinstance(observed, (int, float)) and not isinstance(observed, bool) and 0 < observed < 1e11 else 0)
    # A result line (a continue that was not sent) otherwise waits for the next hook,
    # which in a cleared window is the person's next input. Display only. Its own
    # field: Claude's `notice` below is the native status row's segments.
    # A predecessor may only be linked in the physical pane ledger. Check
    # its result on the same seat whose in-progress reservation we display.
    notice_seat = reservation_seat or seat
    notice, notice_paths, notice_level = (
        session_tidy.waiting_notice_display(notice_seat, harness, sid, with_level=True)
        if notice_seat is not None else ("", [], ""))
    # 11-16 (the person: "알림이 알림이 아니라 경고 같아서"): a line the writer marked as work that ended well
    # (`done`) shows quietly (`tidy_quiet`: dim, no `⚠`), its inner words left out of the panel's line; the line
    # the session receives stays whole. What leaves the person something to do keeps the caution look.
    # 12-14: while no result waits, the same line carries the tidy stage in progress
    # (카드 저장됨 — /compact 예약 … → 압축 확인됨 — 이어서해 전송 대기), read from the
    # existing reservation record; the finished result line above still wins.
    stage = ""
    if not notice and notice_seat is not None:
        try:
            stage, stage_paths = session_tidy.stage_notice_display(notice_seat, harness, sid)
        except Exception:
            stage, stage_paths = "", []
        # The reservation file is watched even before any stage shows, so the
        # booking's first appearance wakes the panel on its own.
        notice_paths = [*notice_paths, *stage_paths]
    quiet = bool(notice) and notice_level == "done"
    panel["tidy_notice"] = _plain(stage if stage else (quiet_notice_line(notice) if quiet else notice), 400)
    panel["tidy_quiet"] = bool(panel["tidy_notice"]) and (quiet or bool(stage))
    # A newer installed release this window has not switched to yet, or a switch that could
    # not carry the scrollback: the lowest-priority line, never over another notice (quiet too).
    panel["tidy_upgrade"] = False
    # 11-16 (spec E9 rule 60): the same words also stand at the right end of the window's last line, in the
    # place of `hearting v<version>` (the line the shell writes over the native one, in every harness).
    upgrade_line = ui_text("session_shell.upgrade_" + upgrade_note) if upgrade_note in ("pending", "scrollback") else ""
    if upgrade_note == "pending" and isinstance(upgrade_reason, str) and upgrade_reason in UPGRADE_REASONS:
        upgrade_line += ": " + ui_text("session_shell.upgrade_reason_" + upgrade_reason.replace("-", "_"))
    panel["footer_notice"] = upgrade_line
    panel["footer_path"] = _footer_path(values.get("cwd"))
    if upgrade_note in ("pending", "scrollback") and not panel["tidy_notice"]:
        panel["tidy_notice"] = upgrade_line
        panel["tidy_upgrade"] = upgrade_note == "pending"
        panel["tidy_quiet"] = True
    watched.extend(notice_paths)
    panel["model"] = styled(panel["model"])
    panel["status"] = [styled(line) for line in panel["status"]]
    panel["summary"] = [styled(line) for line in panel["summary"]]
    panel["session"] = [styled(line) for line in panel["session"]]
    panel["brief"] = [styled(line) for line in panel["brief"]]
    quota_raw = panel["quota"]
    for name in ("head", "repo", "repo_side", "git", "git_side", "worktrees", "memory", "selected", "context", "context_side", "quota", "jobs", "mcp", "cost"):
        panel[name] = styled(panel[name])
    panel["context_gauges"] = [styled(parts) for parts in panel["context_gauges"]]
    # Spec E9 rule 59 (11-16): the USAGE section, the three harnesses' usage rows (the records Fleet keeps).
    panel["usage"] = [{"harness": row["harness"], "parts": styled(row["parts"]), "columns": row["columns"]} for row in usage_rows(harness, values)]
    # 11-16 (review of #1662): a reading at Fleet's red level carries `level: red`, so the folded strip can keep it
    # (the strip lets the other windows go first) in the place the old notice row gave it.
    panel["quota"] = [{**part, "level": "red"} if key == "lvl_r" else part
                      for part, (_text_, key) in zip(panel["quota"], quota_raw)]
    def route_paint(row):
        paint = {}
        for name, key in (("glyph", "glyph_key"), ("harness", "harness_key"), ("model_text", "model_key"),
                          ("effort", "effort_key"), ("ctx", "ctx_key")):
            if row.get(name):
                paint[name] = styled([(row[name], row.get(key) or "dim")])[0]
        for name in ("gauge", "gauge5", "gauge_row"):
            if row.get(name):
                paint[name] = styled([tuple(part) for part in row[name]])
        if isinstance(row.get("now"), str) and row["now"]:
            paint["now"] = row["now"]
        return paint
    def called_paint(rows):
        for item in rows or ():
            item["paint"] = route_paint(item)
            called_paint(item.get("called"))
    for row in panel["routes"]:
        row["paint"] = route_paint(row)
        # Spec E9 rule 43: the owner apart from a worker that leads the row, and each live worker.
        if isinstance(row.get("owner_paint"), dict):
            row["owner_paint"] = route_paint(row["owner_paint"])
        for worker in row.get("workers_live") or ():
            worker["paint"] = route_paint(worker)
            called_paint(worker.get("called"))
        called_paint(row.get("called"))
    # The repo's open work, as the earlier panel's tail row read it.
    # (`◌` is Fleet's stale route alone: the open work's line has no glyph, popup design F 10.)
    panel["work"] = styled([(str(open_count(work)) + " open · " + _plain(work[0].get("headline")), "loc_repo")]) if work else []
    sent, sent_paths = _sent_peer_messages(sid)
    watched.extend(sent_paths)
    received_plain, sent_plain = _without_request_transfers(received, sent)
    # A message to this session itself (a tidy notice to its own seat) is no message between two sessions.
    # 11-17: a sent message whose pending row has not gone in reads `awaiting delivery` and why, as
    # `peer-steward show` words it; the visible rows' pending rows are read once, and watched.
    def pending_of(ref):
        peer = _peer_message()
        watched.append(str(peer._pending_path(ref)))
        return _pending_row(peer, ref)[0]
    panel["messages"] = peer_message_rows(received_plain, sent_plain, assigned_tag, limit=8, own=(harness, sid),
                                          pending_of=pending_of)
    panel["messages_new"] = messages_since_input(panel["messages"], display)
    panel["memory_new"] = memory_since_input(panel["memory_items"], display)
    # Requests sent and received: the open work, read from the request records (not from the
    # recent-message tail, so a request does not leave when newer messages push it out).
    watched.extend(request_paths)
    # 11-16: the other session's model and effort as far as the values Fleet's shared producer already read
    # for the session displays (``session_doers`` in the cache this projection reads above) know them.
    doers = view.get("session_doers") if isinstance(view.get("session_doers"), dict) else {}

    def doer_of(other_harness, other_sid):
        found = doers.get(str(other_harness) + "\0" + str(other_sid))
        return found if isinstance(found, dict) else None
    own_known = doer_of(harness, read_sid) or {}
    panel["requests"] = request_rows(request_views, time.time(), assigned_tag, doer_of, own_repo=own_known.get("repo")) if request_views else []
    # 12-16: the discussions between sessions, one box each at the top of the requests tab (their request rows name the box).
    panel["discussions"] = discussion_rows(request_views, time.time(), assigned_tag, own=(harness, read_sid)) if request_views else []
    if past := _past_sign(request_views, panel["requests"], panel["discussions"]):
        panel["requests_past"] = past
    # 12-22: this session's discussion with the person, a box among the work tab's direction checks, and the record its press opens.
    # (a discussion that is a round of it stands in that box alone: `topic` on its request row, and no box of its own in the requests tab)
    from fleet.discussion_record import box as talk_box, with_talk
    talk, talk_paths = talk_box(harness, read_sid, time.time(), _topic_rounds(request_views, panel["discussions"]), seats)
    watched[:0] = talk_paths
    if talk and talk.get("rounds"):
        panel["discussions"] = [row for row in panel["discussions"] if row["id"] not in talk["rounds"]]
        panel["requests"] = [{**row, "topic": True} if row.get("discussion") in talk["rounds"] else row for row in panel["requests"]]
    if talk:
        panel["directions"] = with_talk(panel["directions"], talk)
        panel["directions_open"] += not talk["done"]
    if goals := _panel_goals(harness, read_sid, panel, view, values.get("cwd"), seats):
        panel["goals"] = goals
    # 12-27 (the person: what I said last is hard to find among what other sessions send): their last words here, under NOW.
    said, said_paths = _last_said(harness, read_sid, lambda *key: display_reads.read(
        human_wait_state._read_questions_file, human_wait_state._questions_path(*key)))
    watched[:0] = said_paths
    if said:
        panel["said"] = said
    # The PEERS line: who supervises whom (the steward records the shared producer already read, `session_peers` in the
    # cache read above; no read of its own), this window's own group first when it is supervised, then the one it leads.
    panel["peers"] = peer_groups((view.get("session_peers") or {}).get(harness + "\0" + read_sid), tag, harness)
    # 11-18: the RESOURCES section (the compute hosts' CPU, memory and GPU use and the numbers of the sessions that hold a GPU): the
    # sample the shared producer already took, in the cache read above (no read of its own).
    # (12-11: a host whose GPU values were not read carries its one word why, `note`; `resources_summary` is the one row the section keeps
    # where the panel has no room for its hosts.)
    # 12-11: the sample's age is counted at the producer's pass that carried it (the projection's `observed_at`), not at this read: a
    # projection is only shown while it is fresh (`cached_view`, or a late producer's `late_route_view`), so RESOURCES no longer goes
    # before the rest of it while the producer is slow to write the next one.
    observed = view.get("observed_at")
    sampled_now = observed if isinstance(observed, (int, float)) and not isinstance(observed, bool) else time.time()
    panel["resources"] = [{"host": styled(row["host"]), "stats": [styled(item) for item in row["stats"]],
                           "gpus": [{name: styled(parts) for name, parts in gpu.items()} for gpu in row["gpus"]],
                           "brief": [styled(item) for item in row["brief"]], **({"note": styled(row["note"])} if row.get("note") else {})}
                          for row in resource_rows(view.get("resources"), sampled_now)]
    panel["resources_summary"] = styled(resource_summary(view.get("resources"), sampled_now)) if panel["resources"] else []
    for request in panel["requests"]:
        # Painted as a route's doer is: the same harness, model and effort keys.
        request["paint"] = route_paint(request)
    # 11-15: a request body's markdown tables read aligned in the MESSAGES popup (12-22: its rows six cells in, behind the
    # opened request's bar, at the popup's width); its other lines stay the strings the popup wraps as before.
    for request in panel["requests"]:
        _request_tables(request, table_columns or popup_columns or columns, colors, no_color)
    if request_errors:
        panel["request_error"] = request_errors[0]
    if harness == "claude":
        from fleet.session_panel import notice_line
        # Only what the person must do now (2026-11-14); a waiting release stays in the tidy slot above.
        panel["notice"] = styled(notice_line(values, panel["routes"], board))
    panel["styles"] = {key: style_components(key, colors=colors, no_color=no_color)
                       for key in PANEL_STYLE_KEYS}
    # A popup that could not be read says so in Fleet's own word (`fleet.output.unreadable`).
    panel.setdefault("labels", {})["popup_unread"] = ui_text("fleet.output.unreadable")
    panel["labels"]["popup_loading"] = ui_text("fleet.loading")   # (12-22: the MEM popup's, until its list comes)
    panel["labels"]["popup_copied"] = ui_text("fleet.popup_copied")
    # The route popup's first screen (read before this one, a reading under way): its as-of words.
    panel["labels"]["requests_past_more"] = ui_text("fleet.board.more")
    panel["labels"]["popup_shown_at"] = ui_text("fleet.session_panel.popup_shown_at")
    panel["labels"]["popup_shown_failed"] = ui_text("fleet.session_panel.popup_shown_failed")
    panel.update(colors=colors, no_color=no_color)  # The panel's theme and shade map these.
    # The model name the host reads off the native's own screen, painted by the rule route rows
    # use (its family's color, else this harness's: ``_model_key(model, harness=...)``), so the
    # panel keeps no family table of its own. Display only.
    if isinstance(native_model, str) and 0 < len(native_model) <= 128 and native_model.isprintable():
        from fleet.session_line import _model_key
        panel["native_model_part"] = styled([(native_model, _model_key(native_model, harness=harness))])[0]
    if harness == "codex" and native_pid:
        native_footer, config_path = _codex_footer_plan(values, sid, native_pid,
                                                       status_lines(values, columns - 4, wrap_long=columns < 64), lines, padding="  ",
                                                       panel_lines=_panel_common_rows(panel, columns),
                                                       detail_lines=["".join(p["text"] for p in row) for row in panel["status"]])
        if config_path:
            watched.append(config_path)
    watched.append(str(human_wait_state._cache_path()))
    if seat is not None:
        watched.append(str(session_tidy._prompt_seq_path(session_tidy.session_seat(seat, harness, sid))))
    # Spec rule 26 and the 11-12 rule 6: the runtime's own turn record, read with the
    # session above (its files are watched), for the host's own display of this session's
    # state. Display only: it never stands for input readiness.
    turn = values.get("native_turn")
    turn_record = None
    if harness == "claude" and native_pid:
        # The record the host reads itself the moment its watched file changes.
        from fleet.collectors import claude as claude_collector
        turn_record = os.fspath(Path(claude_collector._home()) / "sessions" / f"{int(native_pid)}.json")
    return {"footer": "".join(row["text"] for row in segments), "segments": segments,
            **({"native_turn": turn} if turn in ("idle", "working", "blocked") else {}),
            **({"turn_record": turn_record} if turn_record else {}),
            "watch": watched, "lines": [styled(line) for line in lines],
            "questions": board, "context": values.get("ctx_pct"), "native_footer": native_footer,
            "block": {"prefix": [styled(line) for line in prefix], "tail": [styled(line) for line in tail],
                      "labels": labels, "styles": {**{key: style_components(key, colors=colors, no_color=no_color)
                      for key in ("dim", "loc_repo", "g_blocked", "lvl_g", "lvl_y", "lvl_r")},
                      # The chosen choice's `▶` takes this session's harness color (spec E9 rule 53).
                      "harness": style_components("hb_" + str(harness), colors=colors, no_color=no_color)}},
            "native_display": {"model": values.get("model"), "effort": values.get("effort"),
                               "context_percent": values.get("ctx_pct"),
                               **({"codex_turn_model_at": values["codex_turn_model_at"]}
                                  if "codex_turn_model_at" in values else {})},
            "panel": panel, "help": ui_text("fleet.session_block.editor_help")}


@contextlib.contextmanager
def _seat_lineage(context):
    """The one lineage observation the request views and the seats that went on are read from: ``context``'s where it has one, else the
    published relation rows, as the request views alone read them."""
    try:
        from peer_request import _request_lineage
    except Exception:  # noqa: BLE001 -- a display read never stops the panel
        yield context
        return
    with _request_lineage(context) as relations:
        yield relations


def _seats_moved(context):
    """Whose seat went on to whom (``dispatch_seat_handover.seats_moved``); {} where it cannot be read."""
    try:
        from dispatch_seat_handover import seats_moved
        return seats_moved(context)
    except Exception:  # noqa: BLE001 -- the window is then drawn as one that took no seat on
        return {}


def _panel_goals(harness, sid, panel, view, cwd, seats=None):
    """The work tab's headings (``goal_line.panel_goals``) from what this projection read, or None."""
    try:
        import goal_line
        from fleet.session_tags import tag_holders
        root = goal_line.folder_root(cwd) if cwd else ""
        if root is None:
            return None
        holders = tag_holders()
        tags = {holder[:2]: tag for tag, holder in holders.items()}
        return goal_line.panel_goals(
            harness, sid, root, panel, tag_of=lambda *session: tags.get(session), seats=seats, holders=holders,
            sessions=[tuple(key.split("\0", 1)) for key in view.get("session_doers") or () if "\0" in key])
    except Exception:  # noqa: BLE001 -- the headings are an aid: what the tab lists stands without them
        return None


def _last_said(harness, sid, questions_of=None):
    """``({"at", "text", "asked"?} or None, watched paths)``: the newest of what the person said in this session, on one line."""
    try:
        from fleet.explorer import timeline
        newest = next(iter(timeline.said(harness, sid, most=1, questions_of=questions_of)), None)
        paths = timeline.said_paths(harness, sid)
    except Exception:  # noqa: BLE001 -- an aid: the head stands without it
        return None, []
    if newest is None:
        return None, paths
    day, clock = time.strftime("%m-%d %H:%M", time.localtime(newest["at"])).split(" ")
    return {"at": clock if day == time.strftime("%m-%d", time.localtime(time.time())) else day + " " + clock, "text": newest["text"],
            **({"asked": newest["asked"]} if newest.get("asked") else {})}, paths


def peer_groups(entry, own, harness):
    """``{"me", "groups": [{"steward", "members"}]}`` for the PEERS line: each supervisor with this window (it as one
    of the supervised), then this window with the sessions it supervises. Each session is its Fleet number and the
    style key of its harness. None where this window has no supervision relation."""
    if not isinstance(entry, dict):
        return None

    def end(pair):
        harness = pair[1] if pair[1] in ("claude", "codex", "opencode") else "other"
        return {"tag": str(pair[0]), "key": "hb_" + harness}
    me = {"tag": str(own).strip("[]"), "key": end([own, harness])["key"]}
    groups = [{"steward": end(pair), "members": [{**me, "me": True}]} for pair in entry.get("supervisors") or ()]
    if entry.get("targets"):
        groups.append({"steward": {**me, "me": True}, "members": [end(pair) for pair in entry["targets"]]})
    return {"me": me["tag"], "groups": groups} if groups else None


def _request_tables(request, columns, colors, no_color):
    """A request's body with its markdown tables drawn for the MESSAGES popup's inside (``body_parts``, only where it has one)."""
    from fleet.explorer.transcript import table_parts
    parts = table_parts(request.get("body") or (), max(8, columns - 6))
    if any(isinstance(item, list) for item in parts):
        # One item a row: a line the popup wraps (``str``), or a drawn table row (painted parts).
        request["body_parts"] = [row for item in parts for row in
                                 ([item] if isinstance(item, str) else [_runs(row, colors, no_color) for row in item])]


def _runs(row, colors, no_color):
    """A Fleet row of ``(text, key)`` segments as painted parts (a segment with no key: the terminal's own look)."""
    from fleet.palette import style_components
    out = []
    for text, key in row:
        try:
            look = style_components(key, colors=colors, no_color=no_color) if key else {}
        except Exception:  # noqa: BLE001 -- an unknown key draws in the terminal's own look
            look = {}
        out.append({"text": str(text), **look})
    return out


def _block_action(binding, request):
    """Only existing, read-only person entry points; never model/terminal input."""
    registry_root()
    key = request.get("action")
    if key == "r":
        from peer_steward_status import _peer_status_rows, _peer_status_line
        rows, omitted = _peer_status_rows(binding["sid"], binding["harness"])
        return {"ok": True, "lines": [_peer_status_line(row) for row in rows[:32]] or ["✉ ·"]}
    if key == "w":
        from fleet.session_view import observe
        from fleet.session_work import observe as work
        value, _ = observe(binding["harness"], binding["native_pid"], binding["native_start"], binding["sid"])
        rows, _ = work(value.get("cwd"))
        return {"ok": True, "lines": [_plain(row.get("headline")) for row in rows[:32]] or ["·"]}
    return {"ok": False, "reason": "unknown-action"}


def _panel_steward(binding, request):
    """The steward popup (12-07, panel supervision piece D): its list, or SAVE / TURN OFF through the existing steward
    commands alone, acting for this window's confirmed session: `steward on` (`cmd_steward`) before a first target, `watch`
    for a new check, `release_steward_target` for a check taken off (and, for TURN OFF, for every target before `steward
    off`, so no open watch brings one back; a target not let go stops it). Each row sent is told from the relation read again
    afterwards, never from a command's exit code: a watch can arm while its grant is refused (and a refused `steward on` arms none)."""
    import contextlib
    import io
    from argparse import Namespace
    registry_root()
    from fleet.session_panel import steward_choices
    harness, sid, step = binding["harness"], binding["sid"], request.get("step")
    if step == "read":
        return {"ok": True, **_steward_waiting(harness, sid, steward_choices(harness, sid))}
    changes = request.get("changes") if step == "save" else []
    if step not in ("save", "off") or not isinstance(changes, list) or len(changes) > 64 or not all(
            isinstance(change, dict) and change.get("harness") in HARNESSES and isinstance(change.get("sid"), str)
            and _SID.fullmatch(change["sid"]) and type(change.get("want")) is bool for change in changes):
        return {"ok": False, "reason": "invalid-steward-request"}
    # This window and the targets once more, just before anything changes (Codex: the thread it shows now).
    if harness == "codex" and not answer_attachment_current(binding):
        return {"ok": False, "reason": "current-session-unverified"}
    screen = []  # the screen's rows the list reads: a takeover reads them again
    before = steward_choices(harness, sid, screen)
    known = {(row["harness"], row["sid"]): row for row in before["rows"]}
    if step == "off":
        changes = [{"harness": h, "sid": s, "want": False} for (h, s), row in known.items() if row["held"]]
    # Each failure is one short reason the panel words (`limited`, `target-gone`, `not-on`, `not-watched`, `not-released`,
    # `not-off`); a refused grant says `steward=limited`. A release that failed is a ✕ whatever the relation shows.
    # (12-09: what the commands answered beside, for the panel's lines: each release's reason, the takeover's stewards, the
    # stewards a refused role was counted against, and the session a /clear handed the role to.)
    reasons, failed, released, seen, on = {}, set(), {}, {}, Namespace(state="on")
    refused = lambda text, other: "limited" if "steward=limited" in text else other
    with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out):
        steward = _peer_message("peer-steward.py")
        # The caller is the session this window shows (as the Codex turn carrier binds its hook's), never this process's.
        steward._current_session_identity = lambda: (sid, harness)
        # The role comes on for a first target, or for SAVE with nothing changed (a steward of no target yet); a check taken
        # off alone (a target left in another repository's folder) never turns it on. Refused, no watch is armed for a new
        # check (the panel could not take one back: its check would read as the list did).
        if step == "save" and not before["steward"] and (not changes or any(change["want"] for change in changes)):
            if steward.cmd_steward(on):
                reasons["on"] = refused(out.getvalue(), "not-on")
        screens = {}  # the screen's rows each release reads, once per harness for this SAVE or OFF
        for change in changes:
            key = (change["harness"], change["sid"])
            if change["want"] and key not in known:
                reasons[key] = "target-gone"
            elif change["want"] and "on" in reasons:
                reasons[key] = reasons["on"]
            elif change["want"]:
                start = len(out.getvalue())
                # The steward's seat is this window's: the pane proof runs as its confirmed native TUI.
                watch = steward.build_parser().parse_args(["watch", "%s:%s" % key])
                watch.steward_caller = binding.get("native_pid")
                watch.again = True   # notices twice: the first is often the target reading the notice below
                steward.cmd_watch(watch)
                reasons[key] = refused(out.getvalue()[start:], "not-watched")
            else:
                reasons[key] = "not-released"
                answer = steward.release_steward_target(harness, sid, *key, screens=screens)
                if answer.get("status") == "failed":
                    failed.add(key)
                released[key] = str(answer.get("reason") or "")
        # Scene 4 (12-08): with this SAVE's watches standing, each target it newly checks is this steward's own.
        chosen = [(change["harness"], change["sid"]) for change in changes if change["want"] and step == "save"]
        taken_over = _take_over(steward, harness, sid, screens, chosen, screen, seen) if chosen else []
        # TURN OFF stops when a target was not let go: its open watch would bring the role back.
        start = len(out.getvalue())
        if step == "off" and (failed or steward.cmd_steward(Namespace(state="off"))):
            reasons["off"] = "not-off"
        # (the role's holder after a /clear: a release's `handed-over holder=`, or `steward off`'s for a role of no target)
        handed = re.search(r"handed-over holder=(\w+):(\S+)", " ".join([*released.values(), out.getvalue()[start:]]))
    from fleet.session_tags import assigned_tag
    numbered = lambda h, s: {"harness": h, "sid": s, "tag": assigned_tag(h, s)}  # noqa: E731
    after = steward_choices(harness, sid)
    held = {(row["harness"], row["sid"]) for row in after["rows"] if row["held"]}
    results, moved = [], {True: [], False: []}
    for h, s, want in ((c["harness"], c["sid"], c["want"]) for c in changes):
        # 12-09 (F1): a target its earlier steward chose again while this SAVE ran stays that steward's (`newer`): a ✕.
        took, kept = (seen.get((h, s)) or {}).get("took-over"), (seen.get((h, s)) or {}).get("newer")
        ok = ((h, s) in held) == want and (h, s) not in failed and not kept
        results.append({"harness": h, "sid": s, "tag": (known.get((h, s)) or {}).get("tag"), "want": want, "ok": ok,
                        "reason": "" if ok else "newer" if kept else reasons.get((h, s), "")})
        if kept or ok and took:   # from whom it was taken over, or who keeps it
            results[-1].update({"why": "newer" if kept else "took-over", "from": [numbered(*shown) for shown in kept or took]})
        elif not ok and released.get((h, s), "").split(" ")[0] in ("clear-pending", "handed-over", "rewatched"):
            results[-1]["why"] = released[(h, s)].split(" ")[0]
        if ok and bool((known.get((h, s)) or {}).get("held")) != want:   # a ✓ that the relation read before did not show
            moved[want].append((h, s, results[-1]["tag"]))
    # Piece E: the steward and each target taken or let go are told what changed; a notice not registered changes no relation.
    role = "" if before["steward"] == after["steward"] else "on" if after["steward"] else "off"
    lost = _steward_notices(steward, harness, sid, moved[True], moved[False], role,
                            held=[(row["harness"], row["sid"], row.get("tag")) for row in after["rows"] if row["held"]],
                            steward_on=bool(after["steward"]))
    # Each earlier steward's notice is written here, just before it is told (`_takeover_notice`): one waiting for it then is
    # one this notice stands for (12-11, rv-2310 a2).
    lost = _tell_runtime([_takeover_notice(*moved_away) for moved_away in taken_over]) or lost
    note = reasons.get("off", "") if step == "off" else "" if after["steward"] else reasons.get("on", "")
    # 12-09: a release the role's state refused is said once (the role is a newer session's; its /clear is not confirmed yet),
    # and a notice not registered on its own (``lost``), never in place of another reason.
    note = "handed-over" if handed else "clear-pending" if "clear-pending" in released.values() else note
    more = {"holder": numbered(*handed.groups())} if handed else {}
    counted = [holder for holder in getattr(on, "holders", None) or () if isinstance(holder, dict)]
    if note == "limited" and counted:
        more["limit"] = {"count": len(counted), "holders": [numbered(row.get("harness"), row.get("session_id")) for row in counted]}
    return {"ok": True, **_steward_waiting(harness, sid, after), "results": results, "note": note, "role": role, "lost": lost, **more}


def _take_over(steward, harness, sid, screens, chosen, screen, seen=None):
    """Scene 4 (12-08): a panel SAVE (never a CLI `watch`) takes over each target it newly checks (``chosen``), on the list's own
    screen rows (``screen``): another same-repository steward's claim there no newer than this one's (Fleet's claim table: no worker's
    wait for its launcher) is let go ``before=`` it, judged under the grant lock while this one's claim (``taker=``) still stands
    there. ``[(steward shown, [targets], me, the screen's rows)]``: one per steward shown, its notice written at the save's end
    (`_takeover_notice`). ``seen`` (12-09, the panel's lines), filled when given:
    ``{target: {"took-over" | "newer": {steward shown: None}}}``, each release that let that steward go or that it kept, chosen
    again since (``newer``: an entry of its since; ``rewatched``: a watch it armed since). A claim an entry makes under an
    old ID of a target's row (a person's /clear, before its first prompt or since its lineage left that window) is on that
    row (`join_old_ids`, 12-11)."""
    from fleet.collectors import steward as fleet
    table, me, told, joined = {}, (harness, sid), {}, screen
    markers, relations = fleet.read_markers(), fleet.read_relations()  # one read for the join and the claims
    with contextlib.suppress(Exception):  # unread, the screen's own join (as before)
        joined = fleet.join_old_ids(screen, markers, relations)
    fleet.role_targets(harness, sid, markers=markers, sessions=joined, include_native=True, _relations=relations,
                       _claims=table)
    for target in chosen:
        claims = table.get(target, ())
        mine = max((claim for claim in claims if claim[1] == me), key=lambda claim: claim[0], default=None)
        # Let go by its marker or holder key, told to the steward the screen shows (an old ID's marker joins its row).
        for key, shown in dict.fromkeys((c[2], c[1]) for c in claims if mine and c[1] != me and c[0] <= mine[0]):
            answer = steward.release_steward_target(*key, *target, screens=screens, before=mine[3], taker=mine[2])
            if answer.get("marker") == "removed":
                told.setdefault(shown, {})[target] = None
            if seen is not None and (answer.get("marker") == "removed" or answer.get("reason") in ("newer", "rewatched")):
                seen.setdefault(target, {}).setdefault("took-over" if answer.get("marker") == "removed" else "newer", {})[shown] = None
    return [(shown, list(targets), me, joined) for shown, targets in told.items()]


def _takeover_notice(shown, targets, me, joined):
    """The Hearting notice to a steward a takeover let go (``shown``): the person moved ``targets`` to ``me``. One of its panel
    notices still waiting as this is written, this one stands for it and says where it stands now: its role and the sessions
    it supervises (Fleet's own reads, after the releases)."""
    from fleet.collectors import steward as fleet
    from fleet.config import ui_text
    held = on = None
    if _panel_waiting(*shown):
        with contextlib.suppress(Exception):   # (unread: told as a plain takeover)
            held = [(str(row.get("harness") or "").lower(), row["session_id"]) for row in fleet.role_targets(
                *shown, sessions=joined, include_native=True) if row.get("session_id")]
            on = bool(fleet.role_flag(*shown, sessions=joined))
    return _panel_notice(*shown, ui_text, lambda names, name: ui_text(
        "peer.steward_panel.taken_over", steward=name(*me), targets=names(targets)), held=held, on=on)


def _notice_name(harness, sid, title=True, tag=None):
    """A session as a panel notice names it: Fleet's number (``tag``: the one the popup's list showed, else Fleet's now), its
    harness and session id (the address to act on), and, when ``title``, the short summary its pane header shows
    (`herdr_projection.session_title`), clipped: ``[bf] claude:<id> "summary"``."""
    from fleet.session_tags import assigned_tag
    tag, summary = tag or assigned_tag(harness, sid), ""
    if title:
        with contextlib.suppress(Exception):   # (no summary read: the number and address alone)
            from fleet.herdr_projection import session_title
            from fleet.session_handle import clip_cells
            summary = clip_cells(" ".join(str(session_title(harness, sid) or "").replace('"', "'").split()), 24).strip()
    return ("[%s] " % tag if tag else "") + "%s:%s" % (harness, sid) + (' "%s"' % summary if summary else "")


def _notice_self(harness, sid):
    """The session told, naming itself: its number alone, or its address when it has none."""
    from fleet.session_tags import assigned_tag
    tag = assigned_tag(harness, sid)
    return "[%s]" % tag if tag else "%s:%s" % (harness, sid)


def _notice_names(rows, ui_text, shown=6, title=True, name=None):
    """``rows`` (``(harness, sid[, tag])``) named in one line: the first ``shown``, then how many more; none shown, how many.
    ``name(harness, sid, title, tag)``: a session's name (a caller fitting one notice names each session once)."""
    if not shown:
        return ui_text("peer.steward_panel.count", count=len(rows))
    name = name or (lambda h, s, t, tag=None: _notice_name(h, s, t, tag=tag))
    names = [name(row[0], row[1], title, row[2] if len(row) > 2 else None) for row in rows[:shown]]
    rest = len(rows) - len(names)
    return ui_text("peer.steward_panel.more", shown=", ".join(names), count=rest) if rest > 0 else ", ".join(names)


def _panel_waiting(harness, sid):
    """Whether a panel notice to this steward still waits for it (12-11): the next one then stands for it."""
    import dispatch_pending_delivery as pending
    import session_notice
    try:
        return any(record.get("state") in pending.OPEN_STATES for _order, record in session_notice.panel_notices(harness, sid))
    except Exception:  # noqa: BLE001 -- unread: told as before (the carriers still show only the newest)
        return False


def _panel_notice(harness, sid, ui_text, build, *, taken=False, held=None, on=None):
    """One Hearting notice to a steward, ``(harness, sid, subject, text, required_action)``. ``build(names, name)`` gives its
    words, naming lists with ``names(rows)`` and one session with ``name(harness, sid)``; ``taken``: whether it took any.
    ``held`` (the sessions it supervises now) and ``on`` (its role) are given when a panel notice of its still waits, which
    this one stands for (`session_notice.notice_is_current`): the text then says them too, ``on`` unless the words said the
    role already. Its next step, when it supervises any (or took some), is its last sentence and rides as `run-steward-check`.
    The text is the first that the notice's receipt takes whole (`session_notice.validate`: six names a list with their
    summaries, then fewer, then without summaries, then a count), so it is never cut and its next step always stays. Each
    session is named once (its number and summary are read once), however many tries the fitting takes."""
    import session_notice
    subject, key = ui_text("peer.steward_panel.subject"), session_notice.panel_key(harness, sid, 10 ** 19, 99)
    known = {}

    def name(h, s, title, tag=None):
        if (h, s, title, tag) not in known:
            known[(h, s, title, tag)] = _notice_name(h, s, title, tag=tag)
        return known[(h, s, title, tag)]
    action = "run-steward-check" if taken or held else "read-notice"
    text = ""
    for title, counts in ((True, range(6, 0, -1)), (False, range(6, -1, -1))):
        for count in counts:
            names = lambda rows: _notice_names(rows, ui_text, count, title, name)  # noqa: E731
            parts = [build(names, lambda h, s: name(h, s, title))]
            if held is not None:
                if on is not None:
                    parts.append(ui_text("peer.steward_panel." + ("on" if on else "off")))
                parts.append(ui_text("peer.steward_panel.held", targets=names(held)) if held
                             else ui_text("peer.steward_panel.held_none"))
            if action == "run-steward-check":
                parts.append(ui_text("peer.steward_panel.next"))
            text = " ".join(" ".join(parts).split())
            try:
                session_notice.validate({"schema_version": 1, "kind": session_notice.KIND, "subject": subject, "text": text,
                                         "required_action": action, "key": key})
                return harness, sid, subject, text, action
            except ValueError:
                continue
    return harness, sid, subject, text, action


def _steward_notices(steward, harness, sid, taken, released, role, held=(), steward_on=None):
    """Piece E (12-07): what a SAVE or TURN OFF changed (``taken``/``released``: ``(harness, sid, tag)``; ``role``: ``on``, ``off``
    or ``""``; ``held``: the targets it supervises now; ``steward_on``: its role now), told once to each target and once to the
    steward. 12-11: the person did it, so each sentence names the person as its subject and this session or the target as its
    object, never a bare `took [bf]` a steward can read as [bf] taking it. Each target is told first, by its steward through
    `peer-steward prompt`'s own path (`_tell`): sealed and recorded, its pending row handed to the delivery duty, held while a
    person types there, an identical pending notice reused, its reply address the steward. The steward is told then, as a
    Hearting notice (`_panel_notice`, `_tell_runtime`: sent by Hearting's runtime, not by this window's own session, with the
    check to run next when it was given targets), written just before it is told: one of its panel notices waiting then
    (another panel's takeover included), this one stands for it and says where it stands now. True when one was not
    registered."""
    from fleet.config import ui_text
    me = _notice_name(harness, sid)   # (named once for every target's notice)
    notices = [(h, s, ui_text("peer.steward_panel.target_" + key, steward=me))
               for key, rows in (("took", taken), ("let_go", released)) for h, s, _tag in rows]
    # The targets first: this save hands each its notice itself (into an idle, empty window at once), before the steward's
    # notice wakes the courier, which would otherwise race this save for the same window.
    lost = _tell(steward, notices, "steward-panel")
    told = []
    if role or taken or released:
        waiting = _panel_waiting(harness, sid)   # (read here, after the targets' seconds: rv-2310 a2)

        def build(names, _name):
            parts = [ui_text("peer.steward_panel." + role)] if role else []
            parts += [ui_text("peer.steward_panel." + key, targets=names(rows))
                      for key, rows in (("took", taken), ("let_go", released)) if rows]
            return ui_text("peer.steward_panel.steward", me=_notice_self(harness, sid), changes=" ".join(parts))
        told.append(_panel_notice(harness, sid, ui_text, build, taken=bool(taken), held=list(held) if waiting else None,
                                  on=None if role else steward_on))
    return _tell_runtime(told) or lost


def _tell_runtime(notices):
    """Each ``(harness, sid, subject, text, required_action)`` told once as a Hearting notice (`session_notice.notify`, the path
    a person's answer and the periodic steward check take): its sender is Hearting's runtime (`runtime-from: … Hearting
    runtime`), never the session whose panel was used, so a steward told of its own window's change does not read it as its
    own echo; its ``required_action`` rides beside the text. Each is one of its steward's panel family
    (`session_notice.panel_key`): the newest stands for any older one not delivered yet. True when one was not registered: a
    notice whose record was kept before a later step failed still reaches its session (recovery rebuilds its duty)."""
    import time
    import session_notice
    lost, stamp = False, time.time_ns()
    for index, (h, s, subject, text, action) in enumerate(notices):
        key = session_notice.panel_key(h, s, stamp, index)
        try:
            record = session_notice.notify(h, s, key=key, subject=subject, text=text, required_action=action)
        except Exception:  # noqa: BLE001 -- whatever fails here, what was saved stands; the panel says a notice is missing
            try:
                record = next((found for _order, found in session_notice.panel_notices(h, s)
                               if (found.get("receipt") or {}).get("key") == key), None)
            except Exception:  # noqa: BLE001
                record = None
        lost = lost or not record
    return lost


def _tell(steward, notices, ref):
    """Each ``(harness, sid, body)`` told once through `peer-steward prompt`'s own path (sealed, recorded, handed to the delivery
    duty, held while a person types there); True when one was not registered for that very session (`_registered`)."""
    import contextlib
    import io
    lost = False
    for h, s, body in notices:
        # (Whatever fails here, what was saved stands; the panel says a notice is missing.)
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()), contextlib.suppress(Exception, SystemExit):
            steward.cmd_prompt(steward.build_parser().parse_args(["prompt", "%s:%s" % (h, s), body, "--ref", ref]),
                               resolved_recipient={"harness": h, "session_id": s})
        lost = not _registered(steward, out.getvalue(), h, s) or lost
    return lost


def _registered(steward, out, harness, sid):
    """Whether `prompt`'s line ``out`` kept the notice for this very session until it takes it: `prompted=true` (taken) or
    `queued` (its row pending for it), or `unverified` with its row still addressed to it (a carrier's unclear answer, which its
    courier tries again). 12-11: a target whose window now shows another session (`target-identity-changed`) or whose session
    two windows claim (`attachment-ambiguous`) gets a retained refusal sealed to no session, which never reaches it: not kept."""
    found = re.search(r"\bprompted=(\w+)\b[^\n]*\bref=(\S+)", out)
    if not found or found[1] not in ("true", "queued", "unverified"):
        return False
    if found[1] != "unverified":
        return True
    try:
        peer = steward.peer_message
        row = peer._read_pending(found[2])
        return bool(row) and peer._same_transfer_session(row.get("bound_to") or row.get("to"), {"harness": harness, "session_id": sid})
    except Exception:  # noqa: BLE001 -- a row unread is not one kept for it
        return False


def _panel_board(binding, request):
    """The panel's `e` on the memo board (12-08): ``open`` answers the board as it stands (made from the template the first time)
    and the person's copy of it beside the board; ``save`` writes the copy's text only over the board it was read from (``sign``),
    else answers ``changed`` and writes nothing (the copy stays). A save tells each steward of the project once, by the steward
    popup's path, the changed lines alone (``stewards``: how many, in every save's answer; ``changed``: how many lines). An agent's
    own edit is a file edit and tells no one. 12-10 (sian SIAN-PANEL-BOARD-SKIM-1209 §3.6, part 3): ``line`` is the popup's `a`, `c`,
    `x` and `u` on one line (``session_board.line_edit``: the command's own line edits), each write told to each steward once, that
    one line (what was done, its part and words); ``note`` is the one line the popup says over its list."""
    import contextlib
    import io
    import time
    named = _status_request({"cwd": request.get("cwd"), "routes": []})
    step = request.get("step")
    if named is None or step not in ("open", "save", "line"):
        return {"ok": False, "reason": "invalid-board"}
    registry_root()
    from fleet import session_board, session_panel, session_status
    root = session_status._root(named[0], time.time())
    if not root:
        return {"ok": False, "reason": "no-status"}
    if step == "open":
        return session_board.open_board(root)
    if step == "line":
        done = session_board.line_edit(root, named[0], request.get("line"))
        if not done.get("ok") or done["what"] == "open":
            return {**done, **({} if done.get("ok") else {"note": session_board.line_note(done)})}
        # (written: each steward is told this one line, once; a refusal or a line changed meanwhile tells no one)
        stewards, lost = session_panel.board_stewards(named[0]), False
        if stewards:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                steward = _peer_message("peer-steward.py")
            steward._current_session_identity = lambda: (binding["sid"], binding["harness"])
            lost = _tell(steward, [(h, s, session_board.line_notice(done)) for h, s in stewards], "board-panel")
        return {**done, "changed": len(done.get("changed") or []), "stewards": len(stewards), "lost": lost,
                "note": session_board.line_note(done, len(stewards), lost)}
    text = session_board.read_copy(root, request.get("copy"))
    if text is None:
        return {"ok": False, "reason": "invalid-board"}
    saved = session_board.save_board(root, request.get("sign"), text)
    if not saved.get("ok"):
        return {**saved, "copy": request["copy"]}          # (the person's text stays in its copy, beside the board)
    os.unlink(request["copy"])
    # Every save answers how many stewards there are; the changed lines (blank ones are none) are told to each once.
    stewards, lost = session_panel.board_stewards(named[0]), False
    if saved["changed"]:
        body = session_board.notice(saved["path"], saved["changed"])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            steward = _peer_message("peer-steward.py")
        steward._current_session_identity = lambda: (binding["sid"], binding["harness"])
        lost = _tell(steward, [(h, s, body) for h, s in stewards], "board-panel")
    return {"ok": True, "path": saved["path"], "changed": len(saved["changed"]), "stewards": len(stewards), "lost": lost}


def _steward_waiting(harness, sid, choices):
    """The popup's list, each row with ``notice``: whether a notice this steward's panel sent it (`steward-panel`) still waits
    for its session (a person typing there, say). Its receipt clears it on the next read."""
    try:
        waiting = {(row["to"].get("harness"), row["to"].get("session_id")) for row in _peer_message()._pending_rows(ref="steward-panel")
                   if (row["from"].get("harness"), row["from"].get("session_id")) == (harness, sid)}
    except Exception:  # noqa: BLE001 -- a mark unread never fails the list or the save's answer
        waiting = set()
    return {**choices, "rows": [{**row, "notice": (row["harness"], row["sid"]) in waiting} for row in choices["rows"]]}


def _block_answer(binding, request):
    """An explicit person action, using questions answer's existing exact request path. A closed window's question
    answered here is taken on by this window (``human_wait_state.open_to_every_window``)."""
    import contextlib
    import io
    import time
    import human_wait_state
    import questions
    from types import SimpleNamespace

    def word(name):
        registry_root()
        from fleet.config import ui_text
        return {"ok": False, "reason": ui_text("fleet.session_block." + name)}
    if binding.get("harness") == "codex" and not answer_attachment_current(binding):
        return {"ok": False, "reason": "current-session-unverified"}
    expected = {"harness": binding["harness"], "session_id": binding["sid"]}
    wanted = request.get("question_id")
    revision = request.get("revision")
    if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision):
        return {"ok": False, "reason": "question-changed"}
    if not isinstance(wanted, str) or len(wanted) > 512:
        return {"ok": False, "reason": "question-changed"}
    board = questions.load_board(wait=0, wanted=wanted)
    item, error = questions._find(board or {}, wanted)
    owner = {key: ((item or {}).get("owner") or {}).get(key) for key in expected}
    asked = (human_wait_state._find_message(wanted) or {}) if error and wanted.startswith("S4:") else {}
    elsewhere = bool(asked) and {key: asked[key] for key in expected} != expected
    if error and not (board or {}).get("complete"):
        # The question stands while the waits are not observed (11-22); it is sent once they are.
        return word("asker_unread" if elsewhere else "waits_unread")
    taken_by = None
    if not error and owner != expected and (item.get("answer") == "sent"
                                            or human_wait_state.open_to_every_window(item, time.time())):
        taken_by, expected = (expected["harness"], expected["session_id"]), owner
    if error or owner != expected or item.get("stale") and taken_by is None:
        return (word("answer_elsewhere") if elsewhere and asked.get("lifecycle") == "answered"
                else {"ok": False, "reason": "question-changed"})
    answers = request.get("answers")
    decision = request.get("decision")
    # Keep one command implementation for CLI, Fleet and block. No shell text,
    # second store, alternate send or optimistic receipt.
    out = io.StringIO()
    args = SimpleNamespace(id=wanted, choice=[], text=None, text_file=None,
                           decision=decision, answers_file=None, json=True,
                           expected_revision=revision, expected_owner=dict(expected), taken_by=taken_by)
    if binding["harness"] == "codex":
        args.answer_attachment = dict(binding)
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        if answers is not None:
            # The command accepts a dict through its shared implementation below.
            args.answers = answers
        code = questions._answer(args)
    try:
        result = json.loads(out.getvalue())
    except ValueError:
        result = {"reason": _plain(out.getvalue()) or "answer-unavailable"}
    if taken_by is not None and code != 0:
        seen = human_wait_state.read_selected_request({"id": wanted, **expected})
        if seen.get("state") in _RECEIPT_STATES:            # another window's answer came first
            return word("answer_elsewhere")
        refused = {human_wait_state.ASKER_OPEN: "asker_open", human_wait_state.ASKER_UNVERIFIED: "asker_unread",
                   human_wait_state.ANSWER_NOT_MADE: "answer_not_made"}
        if result.get("reason") in refused:
            return word(refused[result["reason"]])
    return {"ok": code == 0, **result}


# 11-15 (popup design B): the routes popup is Fleet's own table, drawn by Fleet's own functions into a
# grid of the popup's width; nothing here draws a table of its own. (The LAB and sessions popups went
# with their panel sections, 11-15.)
POPUP_KINDS = frozenset({"routes", "status", "now", "said", "backlog", "board", "memory", "past", "discussion", "goal"})
PAST_ROWS = 30       # rows of the MESSAGES popup's past ones read at a time
POPUP_ROWS = 160     # rows a table popup carries at most (the popup pages them with PgUp/PgDn)


def _paint_mode():
    """The colors the panel paints with: ``(colors, no_color)``, as the projection reads them."""
    no_color = "NO_COLOR" in os.environ
    colors = 256 if "256color" in os.environ.get("TERM", "") or os.environ.get("COLORTERM") else 8
    if os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit"):
        colors = 1 << 24
    return colors, no_color


def popup_rows(grid, *, colors=256, no_color=False):
    """``(rows, styles, hits)``: a Fleet grid's cells as runs ``[text, style index]`` (Fleet's row
    tints are not drawn: the panel has no shade), trailing blanks and empty rows dropped, and its
    press targets."""
    from fleet.palette import style_components
    styles, index = [], {}

    def style(key):
        if key not in index:
            try:
                value = style_components(key, colors=colors, no_color=no_color) if key else {}
            except Exception:  # noqa: BLE001 -- an unknown key draws in the terminal's own look
                value = {}
            index[key] = len(styles)
            styles.append(value)
        return index[key]
    rows = []
    for cells in grid.cells:
        runs, current, text = [], None, ""
        for char, key, _tint in cells:
            if char == "":
                continue
            if key != current and text:
                runs.append([text, current])
                text = ""
            current = key
            text += char
        if text:
            runs.append([text, current])
        while runs and not runs[-1][0].strip():
            runs.pop()
        if runs and not runs[-1][1]:
            runs[-1][0] = runs[-1][0].rstrip()
        rows.append([[text, style(key)] for text, key in runs])
    while rows and not rows[-1]:
        rows.pop()
    hits = [{"row": hit.y, "left": hit.x0, "right": hit.x1, "action": [str(part) for part in hit.action]}
            for hit in getattr(grid, "hits", ()) if hit.y < min(len(rows), POPUP_ROWS)]
    return rows[:POPUP_ROWS], styles, hits


POPUP_ANSWER_BYTES = 60 * 1024    # what a table's answer may weigh: the host reads 64 KB of one, and an answer past it is no table
BACKLOG_ANSWER_BYTES = 200 * 1024   # what the backlog's list answer may weigh (its titles only; the host reads 256 KiB of an answer): 500 titles stand whole
HOST_ANSWER_BYTES = 256 * 1024      # what the host reads of one answer (host.cjs `readAction`)
BOARD_RIDE_BYTES = 16 * 1024        # kept free under it for what rides on the board's list past its weighing (`measure`, about 5 KB)


def _popup_table(kind, rows, styles, hits, total, *, colors, no_color, **extra):
    """A routes table as the host reads it, whole when it fits and else as many of its rows as fit
    (``POPUP_ROWS`` rows and ``POPUP_ANSWER_BYTES``), with one dim last line for the rest (`외 N개`, the
    entrance's own words): ``total`` is how many routes the table has, and the ones its kept rows show
    are those that have a press target there. ``routes`` lists the shown ones."""
    from fleet.config import ui_text
    from fleet.palette import style_components

    def ident(hit):
        action = hit["action"]
        return action[1] if action[0] == "route" and len(action) > 1 else None

    def build(count):
        kept = [hit for hit in hits if hit["row"] < count]
        shown = list(dict.fromkeys(item for item in map(ident, kept) if item is not None))
        out, painted = rows[:count], styles
        left = max(0, total - len(shown))
        if left:
            try:
                dim = style_components("dim", colors=colors, no_color=no_color)
            except Exception:  # noqa: BLE001 -- an unknown key draws in the terminal's own look
                dim = {}
            painted = [*styles, dim]
            out = [*out, [[ui_text("entrance.more", count=left).strip(), len(styles)]]]
        return {"ok": True, "kind": kind, "rows": out, "styles": painted, "hits": kept, "routes": shown, **extra}

    def weight(result):
        return len(json.dumps({"id": 0, **result}, ensure_ascii=False).encode())
    full = build(len(rows))
    if weight(full) <= POPUP_ANSWER_BYTES:
        return full
    low, high = 0, len(rows)      # the most rows that fit: `low` fits, `high` does not
    while high - low > 1:
        middle = (low + high) // 2
        low, high = (middle, high) if weight(build(middle)) <= POPUP_ANSWER_BYTES else (low, middle)
    return build(low)


def _popup_view_model(harness, sid, kind):
    """Fleet's own view model, from Fleet's own collection (what its explorer shows), read once for
    a person who opened the routes popup; it interprets only this session's routes."""
    from fleet.collectors import collect_all
    from fleet.refresh import as_snapshot
    from fleet.explorer import live
    # The routes popup draws no steward badge; the STATUS popup keeps the collection it had.
    snapshot = as_snapshot(collect_all(usage="cache-only", include_report_verification=False,
                                       route_sessions=[(harness, sid)],
                                       **({"route_view": "routes"} if kind == "routes" else {})))
    return live.build_view_model(snapshot)


# A popup's held backend draws a route unfolded or its page from the collection it made, while the host says
# nothing changed (`reuse`). One slot: (harness, sid) -> (view model, the time it was collected).
_HELD_VIEW = {}


_ROUTE_ID = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")


def _status_request(request):
    """``(cwd, route ids)`` a status read names: the session's folder (absolute) and its route ids, else None."""
    cwd, routes = request.get("cwd"), request.get("routes")
    if (not isinstance(cwd, str) or not os.path.isabs(cwd) or len(cwd) > 4096 or "\0" in cwd
            or not isinstance(routes, list) or len(routes) > 64):
        return None
    return cwd, [route for route in routes if isinstance(route, str) and _ROUTE_ID.match(route)][:8]


def _panel_status(binding, request):
    """The panel's status button value (``fleet.session_status.read``), read in its own worker: the host asks
    at its first projection, when this session's routes change and at a watch event on the paths the value
    names, never per paint, so a slow first read holds neither the panel nor a key. No artifact root: None."""
    named = _status_request(request)
    if named is None:
        return {"ok": False, "reason": "invalid-status"}
    registry_root()
    from fleet import session_status
    value = session_status.read(*named)
    have = request.get("have") if isinstance(request.get("have"), dict) else {}
    # (11-21: the two short lists the panel shows under REPO come with it, read only where the document changed since the host's `have`)
    lists = session_status.panel_lists(named[0], value, {key: have.get(key) for key in ("status", "backlog", "board") if isinstance(have.get(key), str)}) if value else None
    return {"ok": True, "status": value, "lists": lists}


def _memory_popup(request):
    """The MEM popup's list (12-22): the newest ``MEMORY_LIST`` records with their bodies, laid out by the host. Read when the popup opens,
    never at a redraw. Where they pass what the host reads of an answer, the longest bodies are cut, each ending in ``…``."""
    named = _status_request(request)
    if named is None:
        return {"ok": False, "reason": "invalid-status"}
    from fleet import session_panel, session_work
    from fleet.collectors import memory
    rows, _paths = memory.newest_records(session_work.project_of(named[0]), session_panel.MEMORY_LIST, whole=True)
    if rows is None:
        return {"ok": False, "reason": "memory-unreadable"}
    records = session_panel.memory_list(rows)

    def cut(lines, most):
        kept = []
        for line in lines:
            if len(line) > most:
                return [*kept, line[:most] + "…"]
            kept.append(line)
            most -= len(line)
        return kept

    def answer(most=None):
        return {"ok": True, "kind": "memory", "part": "list",
                "records": records if most is None else [{**record, "lines": cut(record["lines"], most)} for record in records]}

    def fits(value):
        return len(json.dumps({"id": 0, **value}, ensure_ascii=False).encode()) <= BACKLOG_ANSWER_BYTES
    if fits(answer()):
        return answer()
    low, high = 0, max(sum(map(len, record["lines"])) for record in records)      # the most characters of one record that fit
    while high - low > 1:
        middle = (low + high) // 2
        low, high = (middle, high) if fits(answer(middle)) else (low, middle)
    return answer(low)


def _status_popup(binding, request, columns, colors, no_color, kind="status"):
    """The status popup, in the parts the host asks for (``part``); as ``kind="backlog"`` the backlog popup (the same answer from
    ``<artifact root>/backlog.md``, with no Fleet part). ``doc`` is the whole document at the popup's width, with
    no wait on Fleet's collection (the value the button already read comes with the request: ``session_status.held``, and
    only a request without one reads it); ``fleet`` is Fleet's status lines for this project (``session_status.popup_head_rows``),
    which the host puts above the document when they arrive. A document that cannot be read answers ``ok: False`` (the host
    draws its own dim word and keeps nothing, so the next opening reads it again) and Fleet's part is not asked. Without
    ``part``: both, as one answer. ``list`` (11-21) is the popup's first screen: for the campaign page Hearting generates it
    answers ``list``, the list screen as entries the host lays out by its own state (``session_status.listing_entries``),
    and no rows (the document read whole is asked for with ``doc`` when ``full document`` is opened, and is the
    answer it always was, rows and budget, whatever the list weighs); a list that alone passes the answer's size, and any
    other document (a hand-written page, none, a cut one), answers as ``doc`` does, with no ``list``. 12-09: the memo board's ``list``
    is its list screen (``session_board.board_entries``) and ``link`` the file one of its items links to (``open``: the item's key),
    read only under the artifact root or the repository, under the item's whole words (where it is not opened, the words why in its
    place; ``ok: False`` only where there is no such item)."""
    named = _status_request(request)
    if named is None:
        return {"ok": False, "reason": "invalid-status"}
    part = request.get("part")
    backlog, board = kind == "backlog", kind == "board"
    if (part not in (None, "doc", "fleet", "list", "detail", "link") or (backlog and part == "fleet") or (part == "detail" and not backlog)
            or (part == "link" and not board)):
        return {"ok": False, "reason": "invalid-status"}
    from fleet import session_status
    if part == "detail":
        return _backlog_detail(named, request, columns, colors, no_color, session_status)
    view = {}
    if part != "fleet" and not backlog and not board:
        view = session_status.held(named[0], request.get("status")) or session_status.read(*named)
        if view is None:
            return {"ok": False, "reason": "no-status"}
    rows = []
    if part in (None, "fleet") and board:
        # 12-08 (the memo board, `fleet.session_board`): its summary lines stand where the STATUS popup's Fleet lines do.
        import time
        from fleet import session_board
        try:
            root, vm = session_status._root(named[0], time.time()), _popup_view_model(binding["harness"], binding["sid"], "status")
            rows = session_board.summary_rows(session_board.gather(vm, named[0], root, time.time()), columns) if root else []
        except Exception:  # noqa: BLE001 -- the board reads on without its summary
            if part == "fleet":
                return {"ok": False, "reason": "no-fleet"}
    elif part in (None, "fleet") and not backlog:
        status = None
        try:
            from fleet.session_tags import assigned_tag
            vm = _popup_view_model(binding["harness"], binding["sid"], "status")
            tag = str(assigned_tag(binding["harness"], binding["sid"]))
            own = next((row for row in tuple(getattr(vm, "sessions", ()) or ()) if str(row.get("tag")) == tag), None)
            repo = next((row for row in tuple(getattr(vm, "repos", ()) or ())
                         if own is not None and str(row.get("id")) == str(own.get("repo_id"))), None)
            status = repo.get("status") if repo is not None else None
        except Exception:  # noqa: BLE001 -- without Fleet's lines the document still reads
            if part == "fleet":
                return {"ok": False, "reason": "no-fleet"}
        rows = session_status.popup_head_rows(status, columns)
    listing, later = None, None
    if part != "fleet":
        if backlog:
            import time
            # (the backlog needs no status value: the folder of this window's status document, which only says which group stands first,
            # is the host's word, kept to a folder name)
            own = request.get("own") if isinstance(request.get("own"), str) and len(request["own"]) <= 200 and "/" not in request["own"] else ""
            doc, listing, shown = session_status.backlog_view(session_status._root(named[0], time.time()), own, columns, want_list=part == "list")
            view = {"title": shown["title"], "has_doc": shown["has_doc"]}
        elif board:
            import time
            from fleet import session_board
            root = session_status._root(named[0], time.time())
            if not root:
                return {"ok": False, "reason": "no-status"}
            if part == "link":
                key = request.get("open")
                if not isinstance(key, str) or not key.startswith("i:") or len(key) > 64:
                    return {"ok": False, "reason": "invalid-status"}
                doc, reason, link = session_board.link_rows(root, named[0], key, columns)
                if doc is None:
                    return {"ok": False, "reason": reason, "link": link[:300]}
                view = {"title": "BOARD", "has_doc": True}
            else:
                try:
                    doc, title, has, listing = session_board.popup_doc(root, columns, time.time(), want_list=part == "list")
                    view = {"title": title, "has_doc": has}
                except OSError:
                    doc = None
        else:
            doc, listing = session_status.popup_doc(view, columns, want_list=part == "list")
        if doc is None:
            return {"ok": False, "reason": "doc-unreadable"}
        # (with a list the document's rows are made only if the list is dropped, below)
        if callable(doc):
            later, doc = doc, []
        rows = rows + doc
    styles, index = [], {}

    def style(key):
        if key not in index:
            index[key] = len(styles)
            styles.append(_runs([("", key)], colors, no_color)[0] if key else {})
            styles[-1].pop("text", None)
        return index[key]
    # Each run carries its cells as Fleet measured them (``cell_width``), so the host lays the rows out by
    # the same measure Fleet drew them with (its own differs for some characters: Thai marks, jamo, new emoji).
    from fleet.explorer.grid import cell_width

    def lay(rows_of):
        return [[[text, style(key), cell_width(text)] for text, key in row if text] for row in rows_of]
    result = {"ok": True, "kind": kind, "rows": [], "styles": styles, "hits": [], "page": False}
    if part != "fleet":
        result.update(title=view.get("title") or view.get("word") or "", has_doc=view.get("has_doc") is True)
    if part:
        result["part"] = part

    def weight(value):
        return len(json.dumps({"id": 0, **value}, ensure_ascii=False).encode())
    if listing:
        known = len(styles)

        def entries_of(drawn):
            return [{**{k: v for k, v in entry.items() if k not in ("rows", "alt", "more")}, "rows": lay(entry["rows"]),
                     **({"alt": lay(entry["alt"])} if entry.get("alt") else {}),
                     **({"more": lay(entry["more"])} if entry.get("more") else {})} for entry in drawn]

        def forget():
            del styles[known:]            # (the styles only the list used go with it, and the names that pointed at them)
            for name in [k for k, at in index.items() if at >= known]:
                del index[name]
        # The list screen's answer carries the list alone: the document's rows are the other answer (``doc``), asked for when
        # the document is read whole, so the two never share the answer's size. A list that alone does not fit is left out and
        # the answer is the document's, as it always was.  The backlog's list is a function of how many items it draws: the most
        # that fit stand, and the rest is one line (`… N more in backlog.md`), so a long backlog is never a page with no list.
        if callable(listing) and getattr(listing, "board", False):
            # 11-26 (scheme A): the backlog's board is one short row per item, newest first, and the host groups, filters and finds on them
            # (``backlog-board.cjs``); the most that fit the answer stand (the newest), and the board says how many more the document has.
            names = {name: style(name) for name in session_status.BOARD_STYLES}

            def boarded(drawn=None):
                return {**result, "board": {**listing(drawn), "styles": names}}
            whole = boarded()
            if weight(whole) <= BACKLOG_ANSWER_BYTES:
                return whole
            low, high = -1, listing.total      # the most items that fit (-1: not even none)
            while high - low > 1:
                middle = (low + high) // 2
                low, high = (middle, high) if weight(boarded(middle)) <= BACKLOG_ANSWER_BYTES else (low, middle)
            if low >= 0:
                return boarded(low)
            forget()
        elif callable(listing):
            listed = {**result, "list": entries_of(listing())}
            if weight(listed) <= BACKLOG_ANSWER_BYTES:
                return listed
            low, high = -1, listing.total      # the most items that fit (-1: not even none)
            while high - low > 1:
                middle = (low + high) // 2
                forget()
                low, high = (middle, high) if weight({**result, "list": entries_of(listing(middle))}) <= BACKLOG_ANSWER_BYTES else (low, middle)
            forget()
            if low >= 0:
                return {**result, "list": entries_of(listing(low))}
        else:
            # (12-09: the memo board's list is of a board of 48 KiB at most, and holds the whole words of every item it cut: it may weigh
            # what the backlog's may)
            listed = {**result, "list": entries_of(listing)}
            if board:
                # (12-10, the review of #2242 B 🔴2: the board's list is weighed as it was before its line keys, without what points them
                # at a part's head and at an item's detail lines (a head's `key`, `check`), which ride past the weighing within what the
                # host reads; a board so long that they would not fit is listed as before, its heads and those items then not for `c`)
                bare = {**listed, "list": [{k: v for k, v in e.items() if k != "check" and not (k == "key" and str(v).startswith("h:"))}
                                           for e in listed["list"]]}
                if weight(bare) <= BACKLOG_ANSWER_BYTES:
                    return listed if weight(listed) <= HOST_ANSWER_BYTES - BOARD_RIDE_BYTES else bare
            elif weight(listed) <= POPUP_ANSWER_BYTES:
                return listed
        forget()
    runs = lay(rows + (later() if later else []))
    result["rows"] = runs
    if weight(result) <= POPUP_ANSWER_BYTES:
        return result
    low, high = 0, len(runs)      # the most rows that fit with a dim `…` under them
    dim = style("dim")
    while high - low > 1:
        middle = (low + high) // 2
        low, high = (middle, high) if weight({**result, "rows": runs[:middle] + [[["…", dim, 1]]]}) <= POPUP_ANSWER_BYTES else (low, middle)
    return {**result, "rows": runs[:low] + [[["…", dim, 1]]]}


def _backlog_detail(named, request, columns, colors, no_color, session_status):
    """The indented lines under one backlog item (``open`` is its key), asked for when the person opens the item: the list answer
    carries titles only.  ``ok: False`` where the document or the item is not there (the host shows the item as it was)."""
    import time
    key = request.get("open")
    own = request.get("own") if isinstance(request.get("own"), str) and len(request["own"]) <= 200 and "/" not in request["own"] else ""
    if not isinstance(key, str) or not key.startswith("i:") or len(key) > 64:
        return {"ok": False, "reason": "invalid-status"}
    indent = request.get("indent") if isinstance(request.get("indent"), int) and not isinstance(request.get("indent"), bool) else 0
    rows = session_status.backlog_detail(session_status._root(named[0], time.time()), own, key, columns, max(0, min(40, indent)))
    if rows is None:
        return {"ok": False, "reason": "no-item"}
    styles, index = [], {}
    from fleet.explorer.grid import cell_width
    runs = []
    for row in rows:
        out = []
        for text, name in row:
            if text:
                if name not in index:
                    index[name] = len(styles)
                    styles.append(_runs([("", name)], colors, no_color)[0] if name else {})
                    styles[-1].pop("text", None)
                out.append([text, index[name], cell_width(text)])
        runs.append(out)
    return {"ok": True, "kind": "backlog", "part": "detail", "open": key, "rows": runs, "styles": styles, "hits": [], "page": False}


SAID_LIST = 100                 # how many of the person's own words the SAID popup lists
SAID_CHARS = 8000               # and how much of one it shows


def _now_popup(binding, request, columns, colors, no_color):
    """The NOW popup: this session's story as a list (``timeline.rows``, folded by ``timeline.fold`` where it is
    taller than the popup) or, with ``page``, the conversation one row stands for (``timeline.passage``). Nothing
    is drawn here that the timeline layer does not give; the rows are painted in the panel's own style keys.
    ``open`` is the key of the row the person stands on."""
    from fleet.explorer import timeline, timeline_popup
    from fleet.explorer.grid import cell_width
    wanted = request.get("open") if isinstance(request.get("open"), str) and len(request["open"]) <= 320 else ""
    room = request.get("rows") if type(request.get("rows")) is int and 3 <= request["rows"] <= 200 else 12
    story = timeline.rows(binding["harness"], binding["sid"], events=True)
    page = request.get("page") is True
    target = next((row for row in story if row.get("key") == wanted and row.get("kind") in ("prompt", "now")), None)
    if page and target is None:
        return {"ok": False, "reason": "no-row"}
    if page:
        view = timeline_popup.page_view(target, columns)
        drawn, meta, extra = view["rows"], [{"key": "", "kind": "page", "select": False}] * len(view["rows"]), {
            "title": view["title"], "start": wanted, "folded": False, "read": view["ok"]}
    else:
        view = timeline_popup.list_view(story, columns, room, wanted)
        drawn, meta, extra = view["rows"], view["meta"], {"title": view["title"], "start": view["start"],
                                                          "folded": view["folded"]}
    styles, index = [], {}

    def style(key):
        if key not in index:
            index[key] = len(styles)
            styles.append(_runs([("", key)], colors, no_color)[0] if key else {})
            styles[-1].pop("text", None)
        return index[key]
    runs = [[[text, style(key), cell_width(text)] for text, key in row if text] for row in drawn]
    result = {"ok": True, "kind": "now", "rows": runs, "styles": styles, "hits": [], "page": page, "meta": [],
              **extra}

    def weight(value):
        return len(json.dumps({"id": 0, **value}, ensure_ascii=False).encode())

    def build(keep):
        """The rows ``keep`` names (indices, in order), each with its note; the gap between is one dim ``…``."""
        out, notes, last = [], [], -1
        for number in keep:
            if number != last + 1 and out:
                out.append([["…", style("dim"), 1]])
                notes.append({"key": "", "kind": "gap", "select": False})
            out.append(runs[number])
            notes.append(meta[number])
            last = number
        return {**result, "rows": out, "meta": notes}
    everything = list(range(len(runs)))
    full = build(everything)
    if weight(full) <= POPUP_ANSWER_BYTES:
        return full
    if page:
        # Too much for one answer: a page keeps its top rows and as many of its last ones as fit, with a `…` between.
        head = timeline_popup.PAGE_HEAD_ROWS
        low, high = 0, len(runs) - head      # `low` rows from the end fit, `high` do not
        while high - low > 1:
            middle = (low + high) // 2
            low, high = (middle, high) if weight(build(everything[:head] + everything[len(runs) - middle:])) <= POPUP_ANSWER_BYTES else (low, middle)
        return build(everything[:head] + everything[len(runs) - low:])

    # Too much for one answer: a list keeps its newest rows (the popup opens at the bottom), from a group's start (a
    # date, a divider or a prompt, never a NOW without its prompt), and says how many rows it left off.
    def newest(first):
        kept = build(everything[first:])
        word = timeline_popup._word("now_earlier", count=first)
        return {**kept, "rows": [[[word, style("dim"), cell_width(word)]]] + kept["rows"],
                "meta": [{"key": "", "kind": "gap", "select": False}] + kept["meta"]}
    starts = [number for number, note in enumerate(meta) if note.get("kind") in ("date", "divider", "prompt") and number]
    if not starts or weight(newest(starts[-1])) > POPUP_ANSWER_BYTES:
        starts = everything[1:]              # one group past the answer: any row will do
    low, high = -1, len(starts) - 1          # `starts[high]` fits (or is the last that can); `low` does not
    while high - low > 1:
        middle = (low + high) // 2
        low, high = (low, middle) if weight(newest(starts[middle])) <= POPUP_ANSWER_BYTES else (middle, high)
    return newest(starts[high])


def _said_popup(binding):
    """The SAID popup's list (12-27): the newest ``SAID_LIST`` things the person said in this session, whole, laid out by the host
    (``panelView.saidEntries``). Read when the popup opens. Where they pass what the host reads of an answer the oldest are left out."""
    from fleet.explorer import timeline
    sid = _panel_read_target(binding["harness"], binding["sid"], binding.get("native_pid"), binding.get("native_start"))[0]
    today, records, room = time.strftime("%Y-%m-%d", time.localtime(time.time())), [], BACKLOG_ANSWER_BYTES - 200
    rows = timeline.said(binding["harness"], sid, most=SAID_LIST + 1, whole=True)
    for row in rows[:SAID_LIST]:
        day, clock = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["at"])).split(" ")
        record = {"id": row["id"], "day": "" if day == today else day[5:], "at": clock, "text": row["text"][:SAID_CHARS],
                  **({"asked": row["asked"]} if row.get("asked") else {})}
        room -= len(json.dumps(record, ensure_ascii=False).encode()) + 2
        if room < 0:
            break
        records.append(record)
    return {"ok": True, "kind": "said", "records": records, "more": len(rows) > len(records)}


def _past_popup(binding, request, columns, colors, no_color):
    """The MESSAGES popup's past ones (12-22): the requests and discussions this session sent or received that closed in the last
    seven days, in three small reads, each made when the person gets there (never at a projection). ``count``, at the popup's
    opening: their ids and when each closed, newest first, from the records alone. ``rows``, once unfolded: the lines of the
    ``ids`` asked, ``PAST_ROWS`` at most, from their records alone. ``detail``, once one is opened: all the panel's own list
    would open of it, its deliveries and its sealed body read for it alone. Nothing is written and nothing is watched. ``of`` is
    this session's own record of a discussion that has another's id (the second one of three sessions)."""
    import time
    import peer_request
    from fleet.session_panel import past_rows
    from fleet.session_tags import assigned_tags
    from peer_read_context import PeerReadContext
    part, ids = request.get("part"), request.get("ids")
    if part not in ("count", "rows", "detail") or part != "count" and not (
            isinstance(ids, list) and 0 < len(ids) <= (PAST_ROWS if part == "rows" else 1) and all(isinstance(i, str) for i in ids)):
        return {"ok": False, "reason": "invalid-past"}
    harness, now = binding["harness"], time.time()
    # (the session this panel reads, as its projection does)
    sid = _panel_read_target(harness, binding["sid"], binding.get("native_pid"), binding.get("native_start"))[0]
    context = PeerReadContext()
    with context.pinned_lineage():
        listing = peer_request.session_requests(harness, sid, read_context=context, only=None if part == "count" else set(ids))
    peer, views = _peer_message(), []
    for side in ("in", "out"):
        for record in listing[side]:
            if record["state"] not in peer_request._CLOSED_STATES or now - float(record.get("updated") or 0) > PAST_SECONDS:
                continue
            view = {"record": record, "side": side, "rows": {}, "body": ""}
            if part == "detail":
                view["rows"] = _request_deliveries(peer, record, {})
                ref = _current_revision(record).get("transfer_ref")
                view["body"] = _request_body(peer, ref) if ref else ""
            views.append(view)
    known = {view["record"]["id"]: view["record"] for view in views}
    for view in views:
        if peer_request.discussion_parent(view["record"]):
            with contextlib.suppress(Exception):
                view["group"] = peer_request.discussion_records(view["record"], known=known)
    doers = {}
    if part != "count":
        with contextlib.suppress(Exception):
            import human_wait_state
            doers = (human_wait_state.cached_view(request=False) or {}).get("session_doers") or {}

    def doer_of(other_harness, other_sid):
        return doers.get(str(other_harness) + "\0" + str(other_sid))
    rows = past_rows(views, now, assigned_tags() if part != "count" else lambda *_session: "", own=(harness, sid), doer_of=doer_of,
                     own_repo=(doer_of(harness, sid) or {}).get("repo"))
    result = {"ok": True, "kind": "past", "part": part}
    if part == "count":
        of = {anchor: record["id"] for record in known.values() if (anchor := peer_request.discussion_parent(record)) and anchor not in known}
        return {**result, "items": [{"id": line["id"], "at": line["at"], **({"talk": True} if line.get("talk") else {}),
                                     **({"of": of[line["id"]]} if line["id"] in of else {})} for line, _whole in rows]}
    if part == "rows":
        return {**result, "rows": [line for line, _whole in rows]}
    if not rows:
        return {"ok": False, "reason": "no-request"}
    line, whole = rows[0]
    whole = {**whole, **line}
    if not line.get("talk"):
        _request_tables(whole, columns, colors, no_color)
        if len(json.dumps(whole, ensure_ascii=False).encode()) > POPUP_ANSWER_BYTES:
            whole.pop("body_parts", None)      # (its tables as they were written, rather than no body)
    return {**result, "item": whole}


def _panel_popup(binding, request):
    """One popup's content, read when the person opens it and again at the watch events it names."""
    registry_root()
    from fleet.explorer.grid import CellGrid
    kind = request.get("kind")
    columns = request.get("columns")
    if kind not in POPUP_KINDS or type(columns) is not int or not 20 <= columns <= 200:
        return {"ok": False, "reason": "invalid-popup"}
    colors, no_color = _paint_mode()
    harness, sid = binding["harness"], binding["sid"]
    if kind in ("status", "backlog", "board"):
        answer = _status_popup(binding, request, columns, colors, no_color, kind)
        if kind == "board" and request.get("part") == "list" and request.get("measure") is True and answer.get("ok"):
            # (12-10: what the board's input line counts and drops by, the backend's own, asked once and kept by the host; it rides on
            # the list's answer past its weighing, so a list that fits stands whatever it adds: the review of #2242 🔴2)
            from fleet import session_board
            answer = {**answer, "measure": session_board.measure()}
        return answer
    if kind == "now":
        return _now_popup(binding, request, columns, colors, no_color)
    if kind == "said":
        return _said_popup(binding)
    if kind == "memory":
        return _memory_popup(request)
    if kind == "past":
        return _past_popup(binding, request, columns, colors, no_color)
    if kind == "discussion":
        # 12-22: the record of this session's discussion with the person, read whole when its box is pressed.
        from fleet import discussion_record
        read_sid = _panel_read_target(harness, sid, binding["native_pid"], binding["native_start"])[0]
        # (12-22: with rounds, what the request records of this session tell of them now; `open` names what is unfolded)
        opened, live = request.get("open"), None
        from peer_read_context import PeerReadContext
        seats = _seats_moved(PeerReadContext(compact_lineage=True))
        if discussion_record.pointed(harness, read_sid, seats):
            import time
            from fleet.session_panel import discussion_rows
            from fleet.session_tags import assigned_tag
            views = _request_views(harness, read_sid, time.time())[0]
            live = _topic_rounds(views, discussion_rows(views, time.time(), assigned_tag, own=(harness, read_sid)))
        drawn = discussion_record.popup_rows(harness, read_sid, columns, live, opened if isinstance(opened, str) and len(opened) <= 64 else "", seats)
        if drawn is None:
            return {"ok": False, "reason": "no-discussion"}
        return _drawn_answer(drawn[0], colors, no_color, kind=kind, page=False, hits=drawn[1])
    opened = request.get("open") if isinstance(request.get("open"), str) and len(request["open"]) <= 64 else ""
    if kind == "goal":
        import goal_line
        drawn = goal_line.popup_rows(request.get("goal") if isinstance(request.get("goal"), str) else "", columns)
        if drawn is None:
            return {"ok": False, "reason": "no-goal"}
        return _drawn_answer(drawn, colors, no_color, kind=kind, page=False)
    held = _HELD_VIEW.get((harness, sid)) if request.get("reuse") is True else None
    if held is None:
        import time
        started = time.time()
        held = (_popup_view_model(harness, sid, kind), started)
        _HELD_VIEW.clear()
        _HELD_VIEW[(harness, sid)] = held
    vm, read_at = held
    grid = CellGrid(columns, POPUP_ROWS + 8)
    from dataclasses import replace
    from fleet.explorer import pages
    from fleet.session_tags import assigned_tag
    tag = str(assigned_tag(harness, sid))
    routes = tuple(route for route in tuple(getattr(vm, "routes", ()) or ()) if str(route.get("session_tag")) == tag)
    ids = [str(route.get("id") or "") for route in routes]
    page = request.get("page") is True and opened in ids
    if page and request.get("basis") is True:
        return _work_basis_answer(request, next(route for route in routes if str(route.get("id") or "") == opened),
                                  columns, kind, ids, read_at, colors, no_color)
    if page:
        return _route_page_answer(replace(vm, routes=routes), opened, columns, kind, ids, read_at, colors, no_color,
                                  request.get("framed") is True)
    if routes:
        pages._draw_route_subset(grid, vm, routes, 0, 0, grid.rows - 4, opened=opened, no_repo_group=True)
    rows, styles, hits = popup_rows(grid, colors=colors, no_color=no_color)
    return _popup_table(kind, rows, styles, hits, len(ids), colors=colors, no_color=no_color, page=False,
                        read_at=int(read_at))


def _route_page_answer(subset, opened, columns, kind, ids, read_at, colors, no_color, framed):
    """A route's page as the host reads it (the host fits it to the window and reads the rest with PgUp/PgDn). Its frame stands first
    where the host's first screen showed that frame (``framed``) and the whole page then fits the answer (``POPUP_ROWS`` rows and
    ``POPUP_ANSWER_BYTES``); else it is the answer as before 11-27, byte for byte (the lines first, the frame under them; one past what
    the held reader takes is read the one-shot way, as it always was). Drawn twice at most."""
    from fleet.explorer.grid import CellGrid
    from fleet.explorer import pages

    def draw(frame_first):
        grid = CellGrid(columns, POPUP_ROWS + 8)
        end = pages._route_page(grid, subset, opened, 0, columns - 1, grid.rows,
                                pages._SubsetState(None, "route:" + opened, opened, True), whole=True, frame_first=frame_first)
        rows, styles, hits = popup_rows(grid, colors=colors, no_color=no_color)
        # The route page starts under Fleet's page head: its empty rows above the content go.
        while rows and not rows[0]:
            rows.pop(0)
            hits = [{**hit, "row": hit["row"] - 1} for hit in hits if hit["row"] > 0]
        return {"ok": True, "kind": kind, "rows": rows, "styles": styles, "hits": hits, "routes": ids[:64], "page": True,
                "read_at": int(read_at)}, end

    def weight(result):
        return len(json.dumps({"id": 0, **result}, ensure_ascii=False).encode())
    if framed:
        answer, end = draw(True)
        if end is not None and end <= POPUP_ROWS and weight(answer) <= POPUP_ANSWER_BYTES:
            return answer
    return draw(False)[0]


def _work_basis_answer(request, route, columns, kind, ids, read_at, colors, no_color):
    """A route's work basis (``fleet.work_basis``), read when the person opens it from that route's page and
    again when this session's routes change while it stands; the memory fence is the panel's own folder's
    project. Rows past what the popup carries end in one dim ``…``."""
    cwd = request.get("cwd")
    if not isinstance(cwd, str) or not os.path.isabs(cwd) or len(cwd) > 4096 or "\0" in cwd:
        return {"ok": False, "reason": "invalid-popup"}
    from fleet import work_basis
    # The popup's inside can be narrower than the 20 columns a popup is asked for: the rows fit the inside.
    inside = request.get("basis_columns")
    width = min(columns, max(16, inside)) if type(inside) is int else columns
    drawn = work_basis.page(str(route.get("id") or ""), cwd=cwd, width=width, title=str(route.get("title") or ""))
    return _drawn_answer(drawn, colors, no_color, POPUP_ROWS, kind=kind, routes=ids[:64], page=True, basis=True,
                         read_at=int(read_at))


def _drawn_answer(drawn, colors, no_color, most=None, **extra):
    """``(text, key)`` rows as the host reads a popup's answer; the rows past what it carries (``most`` rows,
    ``POPUP_ANSWER_BYTES``) end in one dim ``…``."""
    from fleet.explorer.grid import cell_width
    most = len(drawn) if most is None else most
    styles, index = [], {}

    def style(key):
        if key not in index:
            index[key] = len(styles)
            styles.append(_runs([("", key)], colors, no_color)[0] if key else {})
            styles[-1].pop("text", None)
        return index[key]
    runs = [[[text, style(key), cell_width(text)] for text, key in row if text] for row in drawn]
    result = {"ok": True, "rows": runs, "styles": styles, "hits": [], **extra}

    def weight(value):
        return len(json.dumps({"id": 0, **value}, ensure_ascii=False).encode())
    if len(runs) <= most and weight(result) <= POPUP_ANSWER_BYTES:
        return result
    tail = [[["…", style("dim"), 1]]]
    low, high = 0, min(len(runs), most)      # the most rows that fit with the `…` under them
    while high - low > 1:
        middle = (low + high) // 2
        low, high = (middle, high) if weight({**result, "rows": runs[:middle] + tail}) <= POPUP_ANSWER_BYTES else (low, middle)
    return {**result, "rows": runs[:low] + tail}


def _input_readiness(binding, request):
    """Use the ordinary form/draft judgment on this PTY's parsed native cells.

    ``ready`` is a message's answer. ``unseen`` is there only when closing the window would not have
    the same one (`peer_steward_duties._draft_state`): what may stand in the box without showing."""
    from peer_steward_duties import _composer_box, _screen_ready
    lines, why = screen_lines(request.get("screen"))
    if lines is None:
        return {"ok": False, "reason": why}
    codex_startup = (binding["harness"], binding["sid"]) == ("codex", "-")
    caret, doubt = request.get("caret"), request.get("caretDoubt")
    if not (isinstance(caret, list) and len(caret) == 2 and all(type(n) is int for n in caret)):
        caret = None
    seen = {"touched": request.get("composerTouched") is True, "caret": caret,
            "doubt": doubt if isinstance(doubt, str) else ""}
    reason = _screen_ready(binding["harness"], lines, message=True, **seen)
    more = {}
    if reason is None and (unseen := _screen_ready(binding["harness"], lines, **seen)):
        more["unseen"] = unseen
    elif reason in ("draft", "draft-unknown"):
        # What the judgment had beside the text, kept with a waiting message (`held.saw`).
        box = _composer_box(binding["harness"], lines)
        first = box.first if box else (None, None)
        where = ("none" if caret is None else "first" if tuple(caret) == first
                 else "row" if caret[1] == first[1] else "away")
        more["saw"] = f"{'touched' if seen['touched'] else 'untouched'} {seen['doubt'][:8] or '-'} caret-{where}"
    idle = request.get("state") == "idle" or codex_startup and request.get("state") == "unknown"
    if binding["harness"] == "claude":
        from fleet import session_registry
        record = session_registry.read("claude", binding["native_pid"])
        # Claude writes `shell` once a turn has ended while a background shell it started still
        # runs (a foreground call holds `busy`; see fleet.model._session_status_state): its composer
        # takes input as at `idle`, so a waiting message goes in (11-16: held for that shell's life).
        # Only this delivery reading counts it so; tidy and Fleet read the record themselves.
        idle = bool(record and record.get("pid") == binding["native_pid"]
                    and process_row.same_start(str(record.get("procStart")), binding["native_start"])
                    and record.get("sessionId") == binding["sid"]
                    and (record.get("status") in ("idle", "shell") or _busy_from_before_the_stop(record, request)))
    return {"ok": True, "idle": idle, "ready": idle and reason is None and valid_binding(binding),
            "reason": reason or (None if idle else "native-idle-unobserved"), **more}


def _busy_from_before_the_stop(record, request):
    """Claude's `busy` that the host has since seen a turn end after: the turn is over.

    While dynamic workflows it started still run, Claude keeps its record at `busy` past the end
    of every turn and writes it again only when its status changes (12-15: written at a turn's
    start at 10:52, then nine turns ended with it unchanged, and every message and answer to the
    window waited for hours though its composer took the person's prompts as usual). The host's
    ``stoppedAt`` is when its stop callback came; the host drops it once anything may have begun
    another turn (a prompt event, the person's Enter, a delivery). A `busy` written after it, as
    a turn that starts from `idle` writes it, still keeps the message out."""
    stopped, changed = request.get("stoppedAt"), record.get("statusUpdatedAt")
    return (record.get("status") == "busy" and request.get("state") == "idle"
            and type(stopped) is int and type(changed) is int and 0 < changed < stopped)


def _backend_operation(request: dict) -> dict:
    op = request.get("op")
    binding = request.get("binding") or {}
    if op in {"display-settings", "display-bootstrap", "display-model", "fleet-settings",
              "harness-settings", "allocation-policy", "model-settings"}:
        # Local display preferences need no SID, but still only our live parent.
        host = process(binding.get("host_pid"))
        if not host or host["pid"] != os.getppid() or host["start"] != binding.get("host_start"):
            return {"ok": False, "reason": "attachment-changed"}
        if op == "display-model":
            from pane_ownership import codex_footer_threads
            lines = request.get("lines")
            if (binding.get("harness") != "codex" or not isinstance(lines, list)
                    or len(lines) > 1000 or any(not isinstance(line, str) for line in lines)
                    or sum(len(line) for line in lines) > 60000):
                return {"ok": False}
            ids = codex_footer_threads(lines, current_id_only=True)
            if len(ids) != 1:
                return {"ok": False}
            display_sid = next(iter(ids))
            candidate = {**binding, "sid": display_sid}
            if not valid_binding(candidate):
                return {"ok": False}
            registry_root()
            from fleet.native_display import codex_selected_model
            values = codex_selected_model(candidate["native_pid"], candidate["native_start"], display_sid)
            return {"ok": bool(values) and valid_binding(candidate), "display": values}
        if op == "display-bootstrap":
            registry_root()
            from fleet.session_panel import presentation
            from fleet.palette import style_components
            panel = presentation({}, {}, binding.get("harness"), "", 40)
            no_color = "NO_COLOR" in os.environ
            colors = 256 if "256color" in os.environ.get("TERM", "") or os.environ.get("COLORTERM") else 8
            panel["model"] = [{"text": text, **style_components(key, colors=colors, no_color=no_color)} for text, key in panel["model"]]
            panel["status"] = []
            panel["summary"] = []
            panel["session"] = panel["brief"] = []
            for name in ("head", "repo", "git", "selected", "context", "quota", "jobs", "mcp"):
                panel[name] = [{"text": text, **style_components(key, colors=colors, no_color=no_color)}
                               for text, key in panel[name]]
            panel["styles"] = {key: style_components(key, colors=colors, no_color=no_color)
                               for key in PANEL_STYLE_KEYS}
            panel.update(colors=colors, no_color=no_color)
            return {"ok": True, "panel": panel}
        if op == "model-settings":
            return panel_model_settings(request["settings"] if request.get("action") == "write" else None)
        if op == "harness-settings":
            return panel_harness_settings(request["settings"] if request.get("action") == "write" else None)
        if op == "fleet-settings":
            committed = {}
            try:
                written = request.get("action") == "write"
                if written:
                    values = fleet_settings_apply(request.get("settings"), committed=committed)
                else:
                    values = fleet_settings_values()
            except Exception:
                # DefaultsConfigError (a malformed user policy) is a plain Exception
                # subclass in dispatch-defaults; it must land here as unavailable,
                # not escape to the backend loop's generic catch.
                return {"ok": False, "reason": "fleet-settings-unavailable", "committed": committed}
            try:
                data = allocation_panel_data()
            except Exception:  # noqa: BLE001 -- the values stand without the read lines
                data = None
            return {"ok": True, "fleet": values, "policy": data, "committed": committed} if written \
                else {"ok": True, "fleet": values, "policy": data}
        if op == "allocation-policy":
            try:
                if request.get("action") == "write":
                    payload = request.get("settings")
                    sentences = payload.get("sentences") if isinstance(payload, dict) else None
                    settings = _fleet_settings_module()
                    saved = settings.set_policy_text(sentences, config=settings.config_path())
                    return {"ok": True, "policy": allocation_panel_data(), "saved": saved}
                return {"ok": True, "policy": allocation_panel_data()}
            except Exception:
                return {"ok": False, "reason": "allocation-policy-unavailable"}
        try:
            return {"ok": True, "settings": save_display_policy(request.get("settings"))}
        except (OSError, ValueError, TypeError):
            return {"ok": False, "reason": "settings-unavailable"}
    if op == "unregister":
        host = process(binding.get("host_pid"))
        if not host or host["pid"] != os.getppid() or host["start"] != binding.get("host_start"):
            return {"ok": False, "reason": "attachment-changed"}
        path = binding_path(binding.get("harness"), host["pid"])
        try:
            if _private_json(path, MAX_RECORD_BYTES) == binding:
                path.unlink()
        except FileNotFoundError:
            pass
        return {"ok": True}
    # Only the live Node parent can own this subprocess's attachment.
    if binding.get("host_pid") != os.getppid() or not valid_binding(binding):
        return {"ok": False, "reason": "attachment-changed"}
    harness, sid = binding["harness"], binding["sid"]
    if op == "register":
        return {"ok": publish_binding(binding)}
    if op == "selection":
        selected = _codex_selected_root(binding)
        return {"ok": bool(selected and selected.get("selected_sid")), **(selected or {})}
    if op == "projection":
        columns = request.get("columns", 100)
        if type(columns) is not int or not 20 <= columns <= 10000:
            return {"ok": False, "reason": "invalid-display-size"}
        rows = request.get("rows", 30)
        if type(rows) is not int or not 8 <= rows <= 10000:
            return {"ok": False, "reason": "invalid-display-size"}
        # The question popup's width (11-15); an older host sends none and keeps the panel's.
        popup = request.get("popup_columns")
        popup = popup if type(popup) is int and 20 <= popup <= 10000 else None
        # The MESSAGES popup's inside (a table popup's width); an older host sends none.
        table = request.get("table_columns")
        table = table if type(table) is int and 16 <= table <= 10000 else None
        return {"ok": True, **panel_projection(harness, sid,
            native_pid=binding["native_pid"], native_start=binding["native_start"],
            columns=columns, rows=rows, state=request.get("state", "unknown"), expanded=request.get("expanded") is True,
            popup_columns=popup, table_columns=table,
            native_context=request.get("native_context"),native_badges=request.get("native_badges"),
            retained_questions=request.get("retained_questions", ()), pane_binding=binding,
            answer_busy=request.get("answer_busy") is True,
            upgrade_note=request.get("upgrade_note") if request.get("upgrade_note") in ("pending", "scrollback") else "",
            upgrade_reason=request.get("upgrade_reason") if isinstance(request.get("upgrade_reason"), str)
                           and request.get("upgrade_reason") in UPGRADE_REASONS else "",
            native_model=request.get("native_model"), side=request.get("side") is True)}
    if op == "answer":
        return _block_answer(binding, request)
    if op == "popup":
        return _panel_popup(binding, request)
    if op == "status":
        return _panel_status(binding, request)
    if op == "action":
        return _block_action(binding, request)
    if op == "steward":
        return _panel_steward(binding, request)
    if op == "board":
        return _panel_board(binding, request)
    if op == "dismiss-results":
        # 12-18: the panel's ✕ on a finished result (or `a` for all of them): the closed
        # results' record in the hearting state folder, which the projection then honours.
        rows = request.get("results")
        if not isinstance(rows, list) or len(rows) > 256:
            return {"ok": False, "reason": "invalid-results"}
        try:
            from fleet.session_panel import dismiss_results
            dismiss_results(rows)
        except (OSError, ValueError, TypeError):
            return {"ok": False, "reason": "results-unavailable"}
        return {"ok": True}
    if op == "readiness":
        return _input_readiness(binding, request)
    if op == "courier-wake":
        return {"ok": True, "woke": _wake_courier(harness, sid)}
    if op == "payload":
        readiness = _input_readiness(binding, request)
        if not readiness.get("ready"):
            return {"ok": False, "reason": readiness.get("reason") or "not-idle-empty"}
        claim = request.get("claim")
        if isinstance(claim, dict) and claim.get("tidy"):
            # A booked tidy, not a peer row: the text comes from the booking itself.
            import session_tidy_shell
            return session_tidy_shell.payload(binding, claim, unseen=bool(readiness.get("unseen")))
        peer = _peer_message()
        row = peer._read_pending(request.get("ref"))
        # A window's first input (`_deliver_first_input`): this seat is still the home route, and
        # its native is the process the row was sealed for (same pid and birth).
        proof = peer.pending_first_input_process(row) if row else None
        first_owner = (proof is not None and proof["harness"] == harness
                       and (proof["pid"], proof["start"]) == (binding["native_pid"], binding["native_start"]))
        first_input = bool(
            isinstance(claim, dict) and claim.get("first_input") is True and sid == "-"
            and first_owner
            and (harness != "codex" or _opened_for(row))
            and claim.get("recipient") == {"harness": harness, "session_id": None,
                                           "pane_id": proof["pane_id"]})
        if (not row or row.get("state") != "pending" or row.get("no_trailer")
                or not isinstance(claim, dict) or row.get("rpc_claim") != claim
                or (harness == "codex" and not first_input)
                or (proof is not None and row.get("handoff") and not first_owner)
                or not (first_input or peer._pending_target_matches(row, {"harness": harness, "session_id": sid}))):
            return {"ok": False, "reason": "peer-claim-changed"}
        owner = process(claim.get("pid"))
        if not owner or owner["start"] != claim.get("start"):
            return {"ok": False, "reason": "claimant-unavailable"}
        # Fix the late-delivery header on the row before sending, so this payload and
        # every retry/reuse of the row carry the same text.
        try:
            with peer.pending_lock(request.get("ref")):
                current = peer._read_pending(request.get("ref"))
                if current and current.get("rpc_claim") == claim:
                    fixed = peer._fix_delay_header(current, claim.get("recipient"))
                    if fixed != current:
                        peer._save_pending(fixed)
                    row = fixed
        except (BlockingIOError, OSError, ValueError, TypeError):
            pass
        text = peer.pasted_text(row)
        if (not isinstance(text, str) or not text.strip() or len(text.encode()) > 32768
                or any(ord(c) < 32 and c not in "\n\t" or ord(c) == 127 for c in text)):
            return {"ok": False, "reason": "unsafe-payload"}
        # The source's existing first-write predicate belongs here, after the
        # final native observation, while the reservation is still pending.
        # The live sender owns this claim; the private parent owns this PTY.
        begun = peer.begin_pending_write(
            row, recipient=claim["recipient"] if first_input else {"harness": harness, "session_id": sid},
            receipt="session-shell-inflight", claimant={"pid": owner["pid"], "start": owner["start"]})
        if begun is None:
            return {"ok": False, "reason": "peer-claim-changed"}
        return {"ok": True, "text": text}
    return {"ok": False, "reason": "unknown-operation"}


def _backend() -> int:
    try:
        # The panel backend re-reads the same ledgers at every projection; reuse
        # unchanged ones, as the obligation runner does.
        import dispatch_seat_handover
        dispatch_seat_handover.trust_unchanged_ledgers()
    except Exception:
        pass
    for line in sys.stdin:
        request = {}
        try:
            size = len(line.encode())
            if size > MAX_SCREEN_BYTES:
                raise ValueError("request too large")
            request = json.loads(line)
            if size > MAX_CONTROL_BYTES and request.get("op") not in SCREEN_REQUESTS:
                raise ValueError("request too large")
            result = _backend_operation(request)
        except Exception:
            result = {"ok": False, "reason": "source-unavailable"}
        print(json.dumps({"id": request.get("id"), **result}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["backend"]:
        raise SystemExit(_backend())
    raise SystemExit("session_shell.py is an internal attachment client")
