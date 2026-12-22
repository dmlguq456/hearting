"""Edit the user-owned dispatch policy keys in place, validated by dispatch-defaults."""
from __future__ import annotations

import importlib.util
import os
import re
import stat
from pathlib import Path

import paths
import safe_fs
from model_settings import _backup

# The allocation keys a user may change here; each keeps the meaning dispatch-defaults gives it.
SCALAR_KEYS = ("strategy", "window", "usage_gate_used_percent", "usage_headroom_exponent",
               "depth_affinity_weight")
NESTED_KEYS = {"depth_affinity": ("owner", "worker"),
               "harness_weights": ("claude", "codex", "opencode")}
UNSET = None   # a nested value of None removes that line (no fixed affinity harness)
# The steward block's user-tunable scalars; the 1f backend owns their meaning and ranges.
STEWARD_KEYS = ("check_interval_seconds", "max_supervisors_per_repo")
# The per-tier candidate bands (`profiles.<tier>.<band>`): the tier names and band
# keys dispatch-defaults owns (MODEL_PROFILES/QUALITY_BANDS), restated here so this
# writer needs no import of that module at edit time. `top` is not one of them: it
# borrows deep's bands at read time and has no block of its own to write.
PROFILE_NAMES = ("deep", "balanced-deep", "balanced", "light", "mini")
PROFILE_BANDS = ("primary", "relief", "last_resort")
PROFILE_KEYS = PROFILE_BANDS + ("promote_relief_below",)
# `harnesses.enabled`: the connected harnesses (`hearting connect`, harness_connect.py).
SECTIONS = {"allocation": (SCALAR_KEYS, NESTED_KEYS), "steward": (STEWARD_KEYS, {}),
            "harnesses": (("enabled",), {}),
            "profiles": ((), {name: PROFILE_KEYS for name in PROFILE_NAMES})}
# The person's allocation policy text: its section at the head of the user file.
# The markers and the reader's limits are allocation_policy's (`utilities/`); they
# are restated here so this writer needs no import of that reader at edit time.
POLICY_START = "# 배분 방침 시작"
POLICY_END = "# 배분 방침 끝"
POLICY_MARKERS = ((POLICY_START, POLICY_END),
                  ("# allocation policy start", "# allocation policy end"))
POLICY_MAX_SENTENCES = 40
POLICY_MAX_SENTENCE_CHARS = 300
_POLICY_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_POLICY_NUMBER = re.compile(r"^(?:\d{1,3}\s*[.)]|[-*•])\s*")
_POLICY_BODIES = frozenset(" ".join(marker.lstrip("#").split()).casefold()
                           for pair in POLICY_MARKERS for marker in pair)


class DispatchSettingsError(RuntimeError):
    pass


class DispatchSettingsUsageError(DispatchSettingsError):
    pass


def _defaults_module():
    path = Path(__file__).resolve().parents[2] / "utilities" / "dispatch-defaults.py"
    spec = importlib.util.spec_from_file_location("hearting_dispatch_defaults_settings", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def config_path(environ=None) -> Path:
    """The file a save goes to: the explicit override, else the user-owned policy.

    A dispatched worker saves into its private home instead of the person's own file,
    so resolving this path and writing to it is as safe there as `set_allocation`.
    """
    environment = os.environ if environ is None else environ
    override = environment.get("DISPATCH_DEFAULTS_CONFIG")
    return worker_safe(Path(override) if override else
                       paths.hearting_config_dir() / "dispatch-defaults.yaml", environment)


def worker_safe(path: Path, environ=None) -> Path:
    """``path``, or in a dispatched worker the private file that stands in for the person's."""
    environment = os.environ if environ is None else environ
    if not environment.get("HEARTING_WORKER_HOME"):
        return path
    return Path(_defaults_module().save_path(path, environment))


def _seed(module, path: Path) -> tuple[bytes, str]:
    """What a missing policy file starts from: a worker's private copy continues the
    person's own settings, anything else the shipped policy."""
    shipped = Path(module.SHIPPED_CONFIG_PATH)
    if os.environ.get("HEARTING_WORKER_HOME") and path == config_path():
        current = Path(module.default_config_path())
        if current != shipped:
            return current.read_bytes(), "worker copy of the user policy"
    return shipped.read_bytes(), "user-missing; shipped seed"


def _text(value) -> str:
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_text(item) for item in value) + "]"
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise DispatchSettingsUsageError(f"unsupported value: {value!r}")
    if isinstance(value, float):
        return repr(round(value, 4))
    text = str(value)
    if not text or any(char in text for char in "#:\n[]{}'\"") or text != text.strip():
        raise DispatchSettingsUsageError(f"unsupported value: {value!r}")
    return text


def _split(line: str) -> tuple[int, str, str, str]:
    """``(indent, key, value, trailing comment)`` of one ``key: value`` line."""
    body, hash_mark, comment = line.partition("#")
    indent = len(line) - len(line.lstrip(" "))
    key, _colon, value = body.strip().partition(":")
    return indent, key.strip(), value.strip(), (hash_mark + comment) if hash_mark else ""


def _block(lines: list[str], start: int, indent: int) -> int:
    """Index just past the last content line nested deeper than ``indent`` after ``start``."""
    end = start + 1
    for index in range(start + 1, len(lines)):
        stripped = lines[index].split("#", 1)[0].strip()
        if not stripped:
            continue
        if len(lines[index]) - len(lines[index].lstrip(" ")) <= indent:
            break
        end = index + 1
    return end


def _find(lines: list[str], start: int, end: int, indent: int, key: str):
    for index in range(start, end):
        if lines[index].split("#", 1)[0].strip() and _split(lines[index])[:2] == (indent, key):
            return index
    return None


def _empty_mapping(value: str) -> bool:
    """The parser's `key: {}` test (`parse_yaml_subset`): braces holding only whitespace."""
    return value.startswith("{") and value.endswith("}") and not value[1:-1].strip()


def _set_line(lines, index, indent, key, value):
    _indent, _key, old, comment = _split(lines[index])
    padding = ""
    if comment:
        width = len(lines[index].split("#", 1)[0])
        padding = " " * max(1, width - len(" " * indent + f"{key}: {value}"))
    lines[index] = " " * indent + f"{key}: {value}" + (padding + comment if comment else "")
    return old


def edit_text(text: str, updates: dict, section: str = "allocation") -> str:
    """Rewrite only the requested lines of one section; comments and every other line stay as written."""
    if section not in SECTIONS:
        raise DispatchSettingsUsageError(f"{section} is not an editable section")
    scalar_keys, nested_keys = SECTIONS[section]
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(newline)
    top = _find(lines, 0, len(lines), 0, section)
    if top is None:
        raise DispatchSettingsError(f"the policy file has no {section} block")
    if _split(lines[top])[2]:
        raise DispatchSettingsError(f"{section} must be a block mapping to be edited")
    for name, value in updates.items():
        end = _block(lines, top, 0)
        if name in scalar_keys:
            if value is UNSET:
                raise DispatchSettingsUsageError(f"{section}.{name} needs a value")
            index = _find(lines, top + 1, end, 2, name)
            if index is None:
                lines.insert(end, f"  {name}: {_text(value)}")
            else:
                _set_line(lines, index, 2, name, _text(value))
            continue
        parent, _dot, child = name.partition(".")
        if child not in nested_keys.get(parent, ()):
            raise DispatchSettingsUsageError(f"{section}.{name} is not an editable key")
        head = _find(lines, top + 1, end, 2, parent)
        if head is not None and _split(lines[head])[2]:
            if not _empty_mapping(_split(lines[head])[2]):
                raise DispatchSettingsError(f"{section}.{parent} must be a block mapping to be edited")
            if value is UNSET:
                continue
            # `parent: {}` is an empty mapping: open it as a block for the child.
            comment = _split(lines[head])[3]
            lines[head] = f"  {parent}:" + (" " + comment if comment else "")
        if head is None:
            if value is UNSET:
                continue
            lines[end:end] = [f"  {parent}:", f"    {child}: {_text(value)}"]
            continue
        inner = _block(lines, head, 2)
        index = _find(lines, head + 1, inner, 4, child)
        if value is UNSET:
            if index is not None:
                del lines[index]
                if _block(lines, head, 2) == head + 1:
                    del lines[head]          # an empty mapping would read as a scalar
        elif index is None:
            lines.insert(inner, f"    {child}: {_text(value)}")
        else:
            _set_line(lines, index, 4, child, _text(value))
    return newline.join(lines)


def _validated(module, text: str):
    try:
        config = module.parse_yaml_subset(text)
        errors = module.validate(config, module.load_topology_capabilities(module.default_topology_path()))
    except module.DefaultsConfigError as exc:
        errors = [str(exc)]
    if errors:
        raise DispatchSettingsUsageError("; ".join(errors))
    return config


def _section_values(module, config, section) -> dict:
    values = config.get(section)
    if not isinstance(values, dict):
        return {}
    if section != "allocation":
        return dict(values)
    # `allocation: {}` or a block missing a required key has no applied values
    # yet; the edit and the validator name what is wrong instead of a KeyError.
    if not {"strategy", "window"} <= set(values):
        return {}
    return module.query_allocation(config)


def _diff(before: dict, after: dict, updates: dict) -> list[str]:
    lines = []
    for name in updates:
        parent, _dot, child = name.partition(".")
        old = (before.get(parent) or {}).get(child) if child else before.get(name)
        new = (after.get(parent) or {}).get(child) if child else after.get(name)
        if old != new:
            lines.append(f"{name}: {'·' if old is None else old} -> {'·' if new is None else new}")
    return lines


def set_allocation(updates: dict, *, config: str | Path | None = None, dry_run: bool = False,
                   section: str = "allocation") -> dict:
    """Plan or apply edits of one section on the user policy, shaped like ``model set``.

    A missing user file is seeded from the shipped policy. The candidate must pass the
    dispatch-defaults validator before anything is written; the old file goes to ``.bak``.
    New dispatch decisions read the result; running and sealed routes keep what they chose.
    """
    if not isinstance(updates, dict) or not updates:
        raise DispatchSettingsUsageError(f"no {section} change was requested")
    return set_sections({section: updates}, config=config, dry_run=dry_run, label=section)


def set_sections(plan, *, config: str | Path | None = None, dry_run: bool = False,
                 label: str = "policy", _locked: bool = False) -> dict:
    """`set_allocation` for several sections in one save.

    ``plan`` is ``{section: updates}``, or a function of the parsed policy that returns it.
    The function runs again under the lock on the text about to be edited, so a value worked
    out from the file (a list with one name added) never undoes a save made in between.
    """
    module = _defaults_module()
    path = Path(config) if config is not None else config_path()
    missing = not path.exists() and not path.is_symlink()
    if missing:
        raw, reason = _seed(module, path)
        mode = 0o600
    else:
        if path.is_symlink() or not path.is_file():
            raise DispatchSettingsError(f"policy file must be a regular non-symlink file: {path}")
        info = os.lstat(path)
        if info.st_nlink != 1:
            raise DispatchSettingsError(f"policy file has a hardlink alias: {path}")
        raw = path.read_bytes()
        mode = stat.S_IMODE(info.st_mode)
        reason = "user"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DispatchSettingsError(f"policy file is not UTF-8: {path}") from exc
    try:
        parsed = module.parse_yaml_subset(text)
        sections = plan(parsed) if callable(plan) else plan
        before = {name: _section_values(module, parsed, name) for name in sections}
    except module.DefaultsConfigError as exc:
        raise DispatchSettingsError(f"existing policy file is malformed: {exc}") from exc
    candidate_text = text
    for name, updates in sections.items():
        candidate_text = edit_text(candidate_text, updates, name)
    after_config = _validated(module, candidate_text) if sections else parsed
    changes = []
    for name, updates in sections.items():
        lines = _diff(before[name], _section_values(module, after_config, name), updates)
        changes += lines if len(sections) == 1 else [f"{name}.{line}" for line in lines]
    warnings = (list(module.allocation_warnings(after_config, str(path)))
                if "allocation" in sections else [])
    result = {"operation": f"{label}-set", "config_path": str(path), "source_reason": reason,
              "changes": changes, "warnings": warnings, "backup": None, "exit": 0}
    if candidate_text == text or not changes:
        return {**result, "status": "unchanged", "lines": [f"{label}: unchanged"]}
    if dry_run:
        return {**result, "status": "planned",
                "lines": [f"{label}: would set " + "; ".join(changes), f"config: {path}"]}
    if not _locked:
        path.parent.mkdir(parents=True, exist_ok=True)
        with safe_fs.TargetLock(path):
            return set_sections(plan, config=path, label=label, _locked=True)
    current = safe_fs.capture_state(path, include_payload=True)
    if missing and current.kind != "missing":
        raise DispatchSettingsError(f"policy file changed during update; preserving successor: {path}")
    if not missing and (current.kind != "file" or current.payload != raw or current.mode != mode):
        raise DispatchSettingsError(f"policy file changed during update; preserving successor: {path}")
    backup = None if missing else _backup(path, raw, mode)
    auth = safe_fs.authority(path, owner="dispatch-settings:set", allowed_paths=(path,),
                             allow_leaf_symlink=False, expected=current)
    safe_fs.atomic_write_bytes(auth, candidate_text.encode("utf-8"), mode, expected=current,
                               create_parents=True)
    return {**result, "status": "changed", "backup": str(backup) if backup else None,
            "lines": [f"{label}: set " + "; ".join(changes), f"config: {path}",
                      f"backup: {backup or 'none (new user policy)'}"]}


def _policy_sentence(value):
    """One written sentence as the reader walks it back: control characters become
    blanks and a leading number is the reader's to strip, so strip it first."""
    if not isinstance(value, str):
        raise DispatchSettingsUsageError(f"unsupported policy sentence: {value!r}")
    return _POLICY_NUMBER.sub("", _POLICY_CONTROL.sub(" ", value).strip()).strip()


def policy_sentences(sentences):
    """The sentences as they will be written (and read back): blanks dropped, the
    reader's limits applied, and a sentence that is itself a marker numbered so
    its line is a sentence, never the section's end."""
    if not isinstance(sentences, (list, tuple)):
        raise DispatchSettingsUsageError(f"policy sentences must be a list: {sentences!r}")
    written = []
    for value in sentences:
        sentence = _policy_sentence(value)[:POLICY_MAX_SENTENCE_CHARS]
        if not sentence:
            continue
        if " ".join(sentence.split()).casefold() in _POLICY_BODIES:
            sentence = "1. " + sentence
        written.append(sentence)
        if len(written) >= POLICY_MAX_SENTENCES:
            break
    return written


def _policy_marker(line):
    return " ".join(line.split()).casefold()


def edit_policy_text(text: str, sentences) -> str:
    """Rewrite only the inside of the policy section; every other line stays as
    written. No section yet: the section is made at the file's head. No sentences:
    the section goes. A start marker with no end marker is left alone (an error),
    never guessed at."""
    written = policy_sentences(sentences)
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(newline)
    starts = {start.casefold(): end.casefold() for start, end in POLICY_MARKERS}
    for index, line in enumerate(lines):
        end = starts.get(_policy_marker(line))
        if end is None:
            continue
        tail = next((at for at in range(index + 1, len(lines))
                     if _policy_marker(lines[at]) == end), None)
        if tail is None:
            raise DispatchSettingsError("the policy file's allocation policy section has no end marker")
        if written:
            lines[index + 1:tail] = [f"# {sentence}" for sentence in written]
        else:
            del lines[index:tail + 1]
        return newline.join(lines)
    if not written:
        return text
    block = [POLICY_START, *[f"# {sentence}" for sentence in written], POLICY_END]
    return newline.join(block + lines)


def set_policy_text(sentences, *, config: str | Path | None = None, dry_run: bool = False,
                    _locked: bool = False) -> dict:
    """Write the person's allocation policy sentences through the same locked,
    backed-up, validated save as `set_allocation`. Nothing here allocates."""
    written = policy_sentences(sentences)
    module = _defaults_module()
    path = Path(config) if config is not None else config_path()
    missing = not path.exists() and not path.is_symlink()
    if missing:
        raw, reason = _seed(module, path)
        mode = 0o600
    else:
        if path.is_symlink() or not path.is_file():
            raise DispatchSettingsError(f"policy file must be a regular non-symlink file: {path}")
        info = os.lstat(path)
        if info.st_nlink != 1:
            raise DispatchSettingsError(f"policy file has a hardlink alias: {path}")
        raw = path.read_bytes()
        mode = stat.S_IMODE(info.st_mode)
        reason = "user"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DispatchSettingsError(f"policy file is not UTF-8: {path}") from exc
    try:
        reader_path = Path(__file__).resolve().parents[2] / "utilities" / "allocation_policy.py"
        spec = importlib.util.spec_from_file_location("hearting_allocation_policy_settings", reader_path)
        policy_text = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(policy_text)
        before = policy_text.parse_section(text)["found"] or []
    except Exception:  # noqa: BLE001 -- a missing section reads as no sentences
        before = []
    candidate_text = edit_policy_text(text, written)
    _validated(module, candidate_text)
    changes = [f"policy: {len(before)} -> {len(written)} sentences"] if candidate_text != text else []
    result = {"operation": "policy-set", "config_path": str(path), "source_reason": reason,
              "changes": changes, "warnings": [], "backup": None, "exit": 0, "sentences": written}
    if candidate_text == text:
        return {**result, "status": "unchanged", "lines": ["policy: unchanged"]}
    if dry_run:
        return {**result, "status": "planned",
                "lines": [f"policy: would set {len(written)} sentences", f"config: {path}"]}
    if not _locked:
        path.parent.mkdir(parents=True, exist_ok=True)
        with safe_fs.TargetLock(path):
            return set_policy_text(written, config=path, dry_run=False, _locked=True)
    current = safe_fs.capture_state(path, include_payload=True)
    if missing and current.kind != "missing":
        raise DispatchSettingsError(f"policy file changed during update; preserving successor: {path}")
    if not missing and (current.kind != "file" or current.payload != raw or current.mode != mode):
        raise DispatchSettingsError(f"policy file changed during update; preserving successor: {path}")
    backup = None if missing else _backup(path, raw, mode)
    auth = safe_fs.authority(path, owner="dispatch-settings:policy", allowed_paths=(path,),
                             allow_leaf_symlink=False, expected=current)
    safe_fs.atomic_write_bytes(auth, candidate_text.encode("utf-8"), mode, expected=current,
                               create_parents=True)
    return {**result, "status": "changed", "backup": str(backup) if backup else None,
            "lines": [f"policy: set {len(written)} sentences", f"config: {path}",
                      f"backup: {backup or 'none (new user policy)'}"]}
