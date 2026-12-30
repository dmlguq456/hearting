"""The results a removed worktree leaves: where they go, how they get there, how they are found again.

`worktree-cleanup.py` removes a `<repository>-wt/<name>` once nothing uses it. What git ignores there and no
tool can rebuild (trained weights, logs) moves to `<raw_data_root>/<project>/worktrees/<name>/`, each file at
the path it had in the worktree, and one record beside it (`moved-worktree.json`) says where it came from.

A result is in at least one of the two places at every moment. On one file system each entry is renamed. On
another it is copied, read back and compared, and the worktree's own copy goes only with the folder. The record
is written before the first file moves, so a pass that was cut off is put back by the next one (`put_back`).

`moved_path` answers a path inside a removed worktree with the place its result has now. Run records keep the
path they were written with.
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import errno
import functools
import hashlib
from itertools import chain
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import stat
import time

RECORD = "moved-worktree.json"
FOLDER = "worktrees"
FILE_LIMIT = 100_000      # an entry list longer than this is not one run's results: the folder stays
FREE_SPACE_LEFT = 1 << 30  # a copy never fills the other disk
# Another server's unfinished move is left to that server for this long.
OTHER_HOST_SECONDS = 3 * 86400
_CHUNK = 4 << 20
# A small text file with one of these words in its name reads as a login or a token.
_SECRET_WORD = re.compile(
    r"(?:^|[^a-z0-9])(?:api[_-]?keys?|(?:access|auth|refresh|bearer)?[_-]?tokens?|passwords?|passwd"
    r"|secrets?|credentials?|cookies?|auth)(?:[^a-z0-9]|$)")
_SECRET_SUFFIXES = frozenset({"", ".txt", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".token"})
_PATH_KEYS = frozenset({"output_dir", "path", "source_path"})


class StaysError(RuntimeError):
    """The results do not move, so the worktree stays. The text is `<reason>[: <path>]`."""


class Plan:
    """What would move, and the ignored files that go with the checkout."""

    def __init__(self, worktree: Path, place: Path | None, entries: list[str], files: list[dict],
                 method: str | None, discarded: list[dict]):
        self.worktree, self.place, self.entries, self.files = worktree, place, entries, files
        self.method, self.discarded = method, discarded
        self.bytes = sum(row["size"] for row in files)


def looks_secret(name: str, *, folder: bool = False) -> bool:
    from execution_access import _SENSITIVE_NAMES, _SENSITIVE_PREFIXES, _SENSITIVE_SUFFIXES
    name = name.lower()
    return (name in _SENSITIVE_NAMES or name.startswith((".env", *_SENSITIVE_PREFIXES))
            or name.endswith(_SENSITIVE_SUFFIXES)
            # A folder may be named after a method ("speaker_token"); a file of settings is not.
            or not folder and (name == "env" or name.startswith("env.")
                               or os.path.splitext(name)[1] in _SECRET_SUFFIXES
                               and _SECRET_WORD.search(name) is not None))


def _place(primary: Path, name: str, setting: str) -> Path:
    from artifact_root_selection import select_artifact_root
    from worker_bootstrap import raw_data_project_dir
    return raw_data_project_dir(select_artifact_root(primary), setting) / FOLDER / name


def place_for(worktree: Path, primary: Path) -> Path:
    """Where this worktree's results go. Raises StaysError where this host has no usable raw data folder."""
    from artifact_root_selection import select_artifact_root
    from worker_bootstrap import raw_data_dir_resolution, raw_data_root_setting
    reason = raw_data_dir_resolution(select_artifact_root(primary), "", source_root=worktree)[1]
    if reason != "configured":
        raise StaysError(f"raw-data-root-{reason}")
    return _place(primary, worktree.name, raw_data_root_setting())


def _walk(worktree: Path, entries: list[str]) -> dict[str, list[dict]]:
    """Files and links grouped by the ignored entry git listed. Names are checked before reading metadata."""
    found: list[tuple[str, str]] = []

    def judged(rel: str, *, folder: bool) -> None:
        name = rel.rsplit("/", 1)[-1]
        if name == ".git":
            raise StaysError(f"nested-repository: {rel}")
        if looks_secret(name, folder=folder):
            raise StaysError(f"secret-looking-file: {rel}")

    def keep(entry: str, rel: str, plain: bool) -> None:
        judged(rel, folder=False)
        if not plain:
            raise StaysError(f"special-file: {rel}")
        found.append((entry, rel))
        if len(found) > FILE_LIMIT:
            raise StaysError(f"more-than-{FILE_LIMIT}-files")

    rows = {entry: [] for entry in entries}
    try:
        for entry in entries:
            for above in Path(entry).parts[:-1]:
                judged(above, folder=True)
            mode = os.lstat(worktree / entry).st_mode
            if not stat.S_ISDIR(mode):
                keep(entry, entry, stat.S_ISLNK(mode) or stat.S_ISREG(mode))
                continue
            judged(entry, folder=True)
            folders = [entry]
            while folders:
                folder = folders.pop()
                with os.scandir(worktree / folder) as items:
                    for item in items:
                        rel = f"{folder}/{item.name}"
                        if item.is_dir(follow_symlinks=False):
                            judged(rel, folder=True)
                            folders.append(rel)
                        else:
                            keep(entry, rel, item.is_symlink() or item.is_file(follow_symlinks=False))
        for entry, rel in found:
            info = os.lstat(worktree / rel)
            row = {"path": rel, "size": info.st_size, "mtime_ns": info.st_mtime_ns}
            if stat.S_ISLNK(info.st_mode):
                row["link"] = os.readlink(worktree / rel)
            rows[entry].append(row)
    except OSError as exc:
        raise StaysError(f"unreadable: {exc}") from exc
    return rows


def _external_link(worktree: Path, row: dict) -> bool:
    # Inspect the link text only. A target can be missing or on a different mount.
    destination = worktree / Path(row["path"]).parent / row["link"]
    return not Path(os.path.abspath(destination)).is_relative_to(worktree)


def _partition(worktree: Path, groups: dict[str, list[dict]], is_tracked):
    @functools.lru_cache(maxsize=None)
    def generated_directory(directory: Path) -> bool:
        if directory.name.endswith(".egg-info"):
            return True
        if directory.name == ".next":
            return is_tracked(directory.parent / "package.json")
        if directory.name == ".agent_runtime":
            with os.scandir(worktree / directory) as entries:
                item = next(entries, None)
                return (item is not None and item.name == ".gitignore" and item.is_file(follow_symlinks=False)
                        and next(entries, None) is None)
        return False

    def disposable(row):
        if "link" in row:
            return _external_link(worktree, row)
        path = Path(row["path"])
        return path.name.endswith(".tsbuildinfo") or any(
            generated_directory(parent) for parent in path.parents
            if parent.name.endswith(".egg-info") or parent.name in {".next", ".agent_runtime"})

    kept, files, discarded = [], [], []
    for entry, rows in groups.items():
        if all(disposable(row) for row in rows):
            discarded.extend(rows)
        else:
            # A result keeps the ignored directory intact, including its links and empty subfolders.
            kept.append(entry)
            files.extend(rows)
    return kept, _by_path(files), _by_path(discarded)


def _by_path(rows):
    return sorted(rows, key=lambda row: row["path"])


def _existing(path: Path) -> Path:
    while not path.exists():
        path = path.parent
    return path


def plan(worktree: Path, primary: Path, entries: list[str], *, unused_since: float, is_tracked) -> Plan:
    """Reads only. Raises StaysError with the reason the results, and so the folder, stay: also when one was
    written after `unused_since`, which is all that shows of a training on another server."""
    entries = [entry.rstrip("/") for entry in entries]
    entries, files, discarded = _partition(worktree, _walk(worktree, entries), is_tracked)
    left = unfinished(worktree, primary)  # only a check sees one: a removal puts it back first
    # Recent links still count as activity. Rebuildable caches go with the checkout.
    newest = max(chain(files, (row for row in discarded if "link" in row)),
                 key=lambda row: row["mtime_ns"], default=None)
    if newest is not None and newest["mtime_ns"] > unused_since * 1e9:
        raise StaysError(f"written-lately: {newest['path']}")
    if not files and left is None:
        return Plan(worktree, None, [], [], None, discarded)
    place = place_for(worktree, primary)
    if left is not None and _mover_may_live(left[1], place):
        raise StaysError(f"another-pass-is-moving-it: {place}")
    if left is None and os.path.lexists(place):
        raise StaysError(f"place-taken: {place}")
    if RECORD in entries:
        raise StaysError(f"name-taken: {RECORD}")
    if left is not None:
        here = {row["path"] for row in files}
        files += [row for row in left[1]["files"] if row["path"] not in here]
        entries += [entry for entry in left[1]["entries"] if entry not in entries]
    above = _existing(place)
    method = "rename" if os.stat(above).st_dev == os.stat(worktree).st_dev else "copy"
    made = Plan(worktree, place, entries, files, method, discarded)
    if method == "copy":
        _require_space(made)
    return made


def _require_space(made: Plan) -> None:
    if shutil.disk_usage(_existing(made.place)).free < made.bytes + FREE_SPACE_LEFT:
        raise StaysError(f"not-enough-space: {made.place}")


def still_there(made: Plan, entries: list[str]) -> bool:
    """Check the ignored files that stay until git removes the checkout."""
    expected = made.discarded
    if made.method == "copy":
        copies = ({key: val for key, val in row.items() if key != "sha256"} for row in made.files)
        expected = _by_path(chain(expected, copies))
    try:
        remaining = _walk(made.worktree, [entry.rstrip("/") for entry in entries])
        return expected == _by_path(row for group in remaining.values() for row in group)
    except StaysError:
        return False


# The record.

def _mover() -> dict:
    import process_row
    return {"host": socket.gethostname(), "pid": os.getpid(),
            "start": (process_row.row(os.getpid()) or {}).get("start")}


def _write(place: Path, record: dict) -> None:
    """Replace the record; the bytes are on disk before anything it speaks of happens."""
    new = place / (RECORD + ".new")
    with new.open("w", encoding="utf-8") as handle:
        json.dump(record, handle, indent=1)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(new, place / RECORD)


def _load(path: str) -> dict:
    record = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(record, dict) or record.get("schema_version") != 1:
        raise ValueError("unknown record")
    return record


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def recreate_command(primary, worktree, branch: str, head: str) -> str:
    from_what = [str(worktree), branch] if branch and branch != "detached" else ["--detach", str(worktree), head]
    return shlex.join(["git", "-C", str(primary), "worktree", "add", *from_what])


# Moving.

class Moved:
    """A move in progress or done: the plan and its record. `put_back` undoes it, `finish` closes it."""

    def __init__(self, made: Plan, record: dict):
        self.plan, self.record = made, record

    def put_back(self) -> None:
        put_back(self.plan.worktree, self.plan.place, self.record)

    def finish(self) -> None:
        self.record.update(state="removed", removed_at=_now())
        self.record.pop("mover", None)
        self.record.pop("folder_times", None)
        _write(self.plan.place, self.record)


def _open_place(place: Path, record: dict) -> None:
    """`place` appears together with its record, and never over something that is there."""
    place.parent.mkdir(parents=True, exist_ok=True)
    fresh = place.with_name(f".{place.name}.new")
    with contextlib.suppress(FileNotFoundError):  # a pass cut off in this step left at most the record here
        for name in (RECORD, RECORD + ".new"):
            (fresh / name).unlink(missing_ok=True)
        fresh.rmdir()
    fresh.mkdir()
    _write(fresh, record)
    if os.path.lexists(place):
        raise StaysError(f"place-taken: {place}")
    os.rename(fresh, place)


def move(made: Plan, *, primary: Path, branch: str, head: str) -> Moved:
    """Move the planned results. On any failure they are back where they were and the error is raised."""
    parents = {str(Path(entry).parent) for entry in made.entries} | {"."}
    times = {rel: [(info := os.stat(made.worktree / rel)).st_atime_ns, info.st_mtime_ns] for rel in parents}
    record = {
        "schema_version": 1, "state": "moving", "worktree": str(made.worktree), "primary_worktree": str(primary),
        "branch": branch, "head": head, "moved_at": _now(), "method": made.method,
        "recreate": recreate_command(primary, made.worktree, branch, head),
        "entries": made.entries, "folder_times": times, "mover": _mover(), "files": made.files}
    moved = Moved(made, record)
    try:
        _open_place(made.place, record)
    except OSError as exc:
        raise StaysError(f"place-not-writable: {exc}") from exc
    try:
        if made.method == "rename":
            try:
                _rename(made)
            except OSError as exc:
                if exc.errno != errno.EXDEV:
                    raise
                # One mount number, yet two file systems (a bind mount, a subvolume): copy instead.
                _rename_back(made.worktree, made.place, made.entries)
                _require_space(made)
                made.method = record["method"] = "copy"
                _write(made.place, record)
        if made.method == "copy":
            _copy(made)
        _restore_times(made.worktree, times)
        record["state"] = "moved"
        _write(made.place, record)
    except BaseException:
        moved.put_back()
        raise
    return moved


def _rename(made: Plan) -> None:
    for entry in made.entries:
        target = made.place / entry
        target.parent.mkdir(parents=True, exist_ok=True)
        if os.path.lexists(target):
            raise FileExistsError(errno.EEXIST, "already there", str(target))
        os.rename(made.worktree / entry, target)


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _copy(made: Plan) -> None:
    folders = set()
    for entry in made.entries:
        if (made.worktree / entry).is_dir() and not (made.worktree / entry).is_symlink():
            for base, _names, _files in os.walk(made.worktree / entry):
                folder = os.path.relpath(base, made.worktree)
                (made.place / folder).mkdir(parents=True, exist_ok=True)
                folders.add(folder)
    for row in made.files:
        source, target = made.worktree / row["path"], made.place / row["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        if "link" in row:
            os.symlink(row["link"], target)
            continue
        digest = hashlib.sha256()
        with source.open("rb") as reading, target.open("xb") as writing:
            while chunk := reading.read(_CHUNK):
                digest.update(chunk)
                writing.write(chunk)
            writing.flush()
            os.fsync(writing.fileno())
        shutil.copystat(source, target, follow_symlinks=False)
        after = os.lstat(source)
        row["sha256"] = digest.hexdigest()
        if ((after.st_size, after.st_mtime_ns) != (row["size"], row["mtime_ns"])
                or os.lstat(target).st_size != row["size"] or _digest(target) != row["sha256"]):
            raise OSError(errno.EIO, "the copy does not match the original", str(source))
    for folder in sorted(folders, reverse=True):
        shutil.copystat(made.worktree / folder, made.place / folder)


# Putting back.

def _restore_times(worktree: Path, times: dict) -> None:
    for rel, value in times.items():
        with contextlib.suppress(OSError):
            os.utime(worktree / rel, ns=tuple(value))


def _rename_back(worktree: Path, place: Path, entries: list[str]) -> None:
    for entry in reversed(entries):
        here, there = worktree / entry, place / entry
        if not os.path.lexists(there):
            continue  # it never left
        if os.path.lexists(here):
            raise StaysError(f"both-places-hold: {entry}")
        here.parent.mkdir(parents=True, exist_ok=True)
        os.rename(there, here)


def _drop_copies(worktree: Path, place: Path, files: list[dict]) -> None:
    """The worktree never lost its own copy, so that one counts, also when it changed since."""
    for row in files:
        if not os.path.lexists(worktree / row["path"]):
            raise StaysError(f"original-missing: {row['path']}")
    for row in files:
        (place / row["path"]).unlink(missing_ok=True)


def _drop_folders(place: Path) -> None:
    """Only empty folders and the record: anything else that appeared there stays, with the record."""
    for base, _names, _files in os.walk(place, topdown=False):
        if base != str(place):
            os.rmdir(base)
    if {item.name for item in os.scandir(place)} - {RECORD, RECORD + ".new"}:
        raise StaysError(f"place-holds-more: {place}")
    for name in (RECORD + ".new", RECORD):
        (place / name).unlink(missing_ok=True)
    place.rmdir()


def _is_worktree(folder: Path) -> bool:
    try:
        link = (folder / ".git").read_text(encoding="utf-8")
        return (folder / link.removeprefix("gitdir: ").strip() / "HEAD").is_file()
    except (OSError, UnicodeError):
        return False


def put_back(worktree: Path, place: Path, record: dict) -> None:
    """Undo a move whose worktree is still there. What cannot go back stays where it is, with the record."""
    if not _is_worktree(worktree):
        return  # git already took it apart: the results stay in their new place
    if not os.path.lexists(place):
        return
    if record["method"] == "rename":
        _rename_back(worktree, place, record["entries"])
    else:
        _drop_copies(worktree, place, record["files"])
    _drop_folders(place)
    _restore_times(worktree, record.get("folder_times") or {})


def _mover_may_live(record: dict, place: Path) -> bool:
    import process_row
    mover = record.get("mover") or {}
    if mover.get("host") != socket.gethostname():
        return time.time() - (place / RECORD).stat().st_mtime < OTHER_HOST_SECONDS
    pid = mover.get("pid")
    if type(pid) is not int or not process_row.exists(pid):
        return False
    row = process_row.row(pid)
    return row is None or row["start"] == mover.get("start")


def unfinished(worktree: Path, primary: Path) -> tuple[Path, dict] | None:
    """A move out of `worktree` that was cut off: `(place, record)`. None when there is none."""
    from worker_bootstrap import raw_data_root_setting
    setting = raw_data_root_setting()
    if not setting:
        return None
    place = _place(primary, worktree.name, setting)
    try:
        record = _load(str(place / RECORD))
    except (OSError, ValueError):
        return None
    if record.get("worktree") != str(worktree) or record.get("state") not in ("moving", "moved"):
        return None
    return place, record


def settle(worktree: Path, primary: Path) -> None:
    """Put back what a cut-off pass moved. Raises StaysError while its mover may still be at work."""
    left = unfinished(worktree, primary)
    if left is None:
        return
    place, record = left
    if _mover_may_live(record, place):
        raise StaysError(f"another-pass-is-moving-it: {place}")
    put_back(worktree, place, record)


# Finding a result again.

@functools.lru_cache(maxsize=64)
def _cached_origin(path: str, _changed: tuple) -> str | None:
    try:
        return _load(path).get("worktree")
    except (OSError, ValueError):
        return None


def results_of(worktree) -> Path | None:
    """The folder that holds a removed worktree's results, or None."""
    worktree = Path(worktree)
    beside = worktree.parent.name
    if not beside.endswith("-wt") or beside == "-wt":
        return None
    from worker_bootstrap import raw_data_root_setting
    setting = raw_data_root_setting()
    if not setting:
        return None
    try:
        place = _place(worktree.parent.with_name(beside[:-len("-wt")]), worktree.name, setting)
        info = os.stat(place / RECORD)
    except (OSError, RuntimeError, ValueError):
        return None
    origin = _cached_origin(str(place / RECORD), (info.st_ino, info.st_size, info.st_mtime_ns))
    return place if origin == str(worktree) else None


def removal(worktree, audit: Path) -> dict | None:
    """How to make a removed worktree again, and where its results are: `{"recreate", "results"}`. From this
    host's cleanup log, else from the record beside the results; None when neither names the folder."""
    place = results_of(worktree)
    results = str(place) if place else ""
    try:
        lines = audit.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in reversed(lines):
        with contextlib.suppress(ValueError, AttributeError):
            row = json.loads(line)
            if row.get("action") == "removed" and row.get("worktree") == str(worktree):
                return {"recreate": recreate_command(row["primary_worktree"], worktree, row["branch"], row["head"]),
                        "results": results}
    return {"recreate": _load(str(place / RECORD))["recreate"], "results": results} if place else None


def moved_path(path: str) -> str:
    """`path`, or where its file is now when it lay in a worktree whose results were moved away."""
    if "-wt/" not in path or not os.path.isabs(path) or os.path.lexists(path):
        return path
    parts = Path(os.path.normpath(path)).parts
    for index in range(1, len(parts) - 2):
        if parts[index].endswith("-wt"):
            place = results_of(Path(*parts[:index + 2]))
            if place is not None:
                there = place.joinpath(*parts[index + 2:])
                return str(there) if os.path.lexists(there) else path
    return path


def with_moved_paths(value):
    """A run record whose `output_dir` and `path` values say where the files are now. Nothing is written."""
    if isinstance(value, dict):
        return {key: _moved(item) if key in _PATH_KEYS else with_moved_paths(item) for key, item in value.items()}
    if isinstance(value, list):
        return [with_moved_paths(item) for item in value]
    return value


def _moved(value):
    if isinstance(value, str):
        return moved_path(value)
    if isinstance(value, list):
        return [_moved(item) for item in value]
    return with_moved_paths(value)
