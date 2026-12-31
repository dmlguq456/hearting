"""Retire the `codex` wrapper that releases before v2.158.0 installed.

Its record names what stood at the wrapper's path. Retiring puts that back, takes our PATH
block out of the shell startup file and deletes the record last, so the next run finishes one
that was cut short. Nothing installs the wrapper any more.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import stat

import paths
import safe_fs
import session_shell_install

PROFILE_START = b"# >>> hearting-codex protected ingress >>>"
PROFILE_END = b"# <<< hearting-codex protected ingress <<<"


class CodexLauncherError(RuntimeError):
    """The wrapper stays: something is not as its record says, or a write failed."""


def state_path(codex_home: Path) -> Path:
    return codex_home / ".harness" / "codex-launcher.json"


def _authority(path: Path, expected: safe_fs.PathState) -> safe_fs.Authority:
    return safe_fs.authority(path, owner="codex-launcher", allowed_paths=(path,), expected=expected)


def _record(state_file: Path) -> tuple[dict, safe_fs.PathState]:
    for directory in (state_file.parent.parent, state_file.parent):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise CodexLauncherError(f"not a real directory of the current user: {directory}")
    leaf = safe_fs.capture_state(state_file, include_payload=True, payload_limit=32_768)
    try:
        state = json.loads(leaf.payload or b"")
    except ValueError as exc:
        raise CodexLauncherError(f"invalid Codex launcher state: {state_file}") from exc
    if not isinstance(state, dict) or state.get("schema") not in (1, 2):
        raise CodexLauncherError(f"unsupported Codex launcher state: {state_file}")
    return state, leaf


def _profile_edit(profile: object, bin_dir: Path) -> tuple[safe_fs.Authority, bytes | None] | None:
    """The startup file and its bytes without our block (None: the file was ours too), or None."""
    if not isinstance(profile, dict) or profile.get("policy") != "manage":
        return None
    if not isinstance(profile.get("path"), str) or not profile["path"]:
        raise CodexLauncherError("managed shell profile lacks its recorded path")
    path = Path(profile["path"]).expanduser().absolute()
    session_shell_install._validate_profile_path(path)
    current = safe_fs.capture_state(path, include_payload=True)
    data, restore = current.payload or b"", profile.get("restore")
    marks = data.count(PROFILE_START), data.count(PROFILE_END)
    if not isinstance(restore, dict) or not restore.get("owned") or marks == (0, 0):
        return None
    block = PROFILE_START + f'\nexport PATH="{bin_dir}:$PATH"\n'.encode() + PROFILE_END + b"\n"
    start = (b"\n" + data + b"\n").find(b"\n" + block)
    if marks != (1, 1) or start < 0:
        raise CodexLauncherError(f"managed shell profile block was changed: {path}; "
                                 "delete it or put it back, then run this again")
    head, tail = data[:start], data[start + len(block):]
    # The newline we added to a file that did not end in one, unless a line now follows it.
    if (not tail and restore.get("separator_hex") == "0a" and restore.get("before_length") == start - 1
            and hashlib.sha256(head[:-1]).hexdigest() == restore.get("before_sha256")):
        head = head[:-1]
    ours = not head + tail and restore.get("before_kind") == "missing"
    return _authority(path, current), None if ours else head + tail


# destructive-ok: reason=retire the wrapper's leftover lock with its record; boundary=the lock file beside the record read here
def _retire(state_file: Path, dry_run: bool) -> dict:
    if not os.path.lexists(state_file):  # another run finished while this one waited
        return {"action": "managed-launcher", "status": "not-installed"}
    state, leaf = _record(state_file)
    target = Path(str(state.get("wrapper_path", "")))
    if not target.is_absolute() or target.name != "codex":
        raise CodexLauncherError(f"installed Codex launcher uses a different place: {target}")
    previous = state.get("previous_wrapper")
    kind, link = (previous.get("kind"), previous.get("target")) if isinstance(previous, dict) else (None, None)
    # No release could record a file: only a link's target or that nothing was there.
    if not (kind == "missing" and link is None or kind == "symlink" and isinstance(link, str) and link):
        raise CodexLauncherError("installed Codex launcher lacks restoration metadata")
    current = safe_fs.capture_state(target)
    restored = (current.kind, current.link_target) == (kind, link)
    if not (restored or current.kind == "missing"
            or current.kind == "file" and current.digest == state.get("wrapper_sha256")):
        raise CodexLauncherError(f"refusing to overwrite modified Codex launcher: {target}; move it aside and "
                                 "run this again to put back what it replaced. Only if it is a command of your "
                                 f"own, not Hearting's wrapper with changes, keep it and delete {state_file}")
    # Everything that can refuse comes before the first write.
    wrapper, record = _authority(target, current), _authority(state_file, leaf)
    edit = _profile_edit(state.get("profile"), target.parent)
    if dry_run:
        return {"action": "managed-launcher", "status": "planned-restore", "target": str(target)}
    if not restored and link is None:
        safe_fs.remove_exact(wrapper)
    elif not restored:
        safe_fs.atomic_write_symlink(wrapper, link, create_parents=True)
    if edit and edit[1] is None:
        safe_fs.remove_exact(edit[0])
    elif edit:
        safe_fs.atomic_write_bytes(edit[0], edit[1], edit[0].expected.mode)
    if isinstance(state.get("previous_codex_home_mode"), int):
        os.chmod(state_file.parent.parent, state["previous_codex_home_mode"])
    state_file.with_suffix(".lock").unlink(missing_ok=True)
    safe_fs.remove_exact(record)
    return {"action": "managed-launcher", "status": "restored", "target": str(target)}


def uninstall(*, codex_home: Path | None = None, dry_run: bool = False) -> dict:
    """Retire the recorded wrapper; without a record, touch nothing."""
    state_file = state_path((codex_home or paths.runtime_home("codex")).expanduser().absolute())
    if not os.path.lexists(state_file):
        return {"action": "managed-launcher", "status": "not-installed"}
    try:
        # `harness install`, `harness uninstall` and the projection script hold no install lock.
        with safe_fs.TargetLock(state_file):
            return _retire(state_file, dry_run)
    except (OSError, ValueError, safe_fs.SafetyError) as exc:
        raise CodexLauncherError(str(exc)) from exc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-home", type=Path)
    try:
        result, code = uninstall(codex_home=parser.parse_args().codex_home), 0
    except CodexLauncherError as exc:
        result, code = {"action": "managed-launcher", "status": "blocked", "detail": str(exc)}, 3
    print(json.dumps(result, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
