"""The results a removed worktree leaves: where they go, how they get there, how they are found again.

`worktree-cleanup.py` removes a `<repository>-wt/<name>` once nothing uses it. What git ignores there and no
tool can rebuild (trained weights, logs) moves to `worktrees/<name>/` in the project's raw data folder, each
file at the path it had in the worktree, and one record beside it (`moved-worktree.json`) says where it came from.

A result is in at least one of the two places at every moment. On one file system each entry is renamed. On
another it is copied, read back and compared, and the worktree's own copy goes only with the folder. The record
is written before the first file moves.

Several servers clean the same folders. A pass works on a worktree only while its claim, a file in that
worktree's own git directory, is there (`claim`): the check, the move and the removal all happen under it. git
deletes the claim with the worktree, and a pass that gives up deletes it once the results are back. A claim
whose pass was cut off is what tells the next one to put the results back, so a worktree made again under the
same name, whose git directory is new, is never taken for the old one.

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
import tarfile
import tempfile
import time
import uuid

RECORD = "moved-worktree.json"
DRAFT = "uncommitted.tar"
FOLDER = "worktrees"
CLAIM = "hearting-cleanup"  # in the worktree's own git directory
FILE_LIMIT = 100_000      # an entry list longer than this is not one run's results: the folder stays
FREE_SPACE_LEFT = 1 << 30  # a copy never fills the other disk
# Another server's claim is left to that server for this long.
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
                 method: str | None, discarded: list[dict], discarded_links: list[dict], draft=None):
        self.worktree, self.place, self.entries, self.files = worktree, place, entries, files
        self.method, self.discarded, self.discarded_links = method, discarded, discarded_links
        self.draft = draft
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


def _places(primary: Path, name: str, setting: str) -> list[Path]:
    """The first is where results go; older ones may still be in another."""
    from artifact_root_selection import select_artifact_root
    from worker_bootstrap import raw_data_project_dirs
    return [folder / FOLDER / name for folder in raw_data_project_dirs(select_artifact_root(primary), setting)]


def place_for(worktree: Path, primary: Path) -> Path:
    """Where this worktree's results go. Raises StaysError where this host has no usable raw data folder."""
    from artifact_root_selection import select_artifact_root
    from worker_bootstrap import raw_data_dir_resolution, raw_data_root_setting
    reason = raw_data_dir_resolution(select_artifact_root(primary), "", source_root=worktree)[1]
    if reason != "configured":
        raise StaysError(f"raw-data-root-{reason}")
    return _places(primary, worktree.name, raw_data_root_setting())[0]


def _walk(worktree: Path, entries: list[str]) -> dict[str, list[dict]]:
    """Files and links grouped by the entry git listed."""
    found: list[tuple[str, str]] = []

    def keep(entry: str, rel: str, plain: bool) -> None:
        if not plain:
            raise StaysError(f"special-file: {rel}")
        found.append((entry, rel))
        if len(found) > FILE_LIMIT:
            raise StaysError(f"more-than-{FILE_LIMIT}-files")

    rows = {entry: [] for entry in entries}
    try:
        for entry in entries:
            mode = os.lstat(worktree / entry).st_mode
            if not stat.S_ISDIR(mode):
                keep(entry, entry, stat.S_ISLNK(mode) or stat.S_ISREG(mode))
                continue
            folders = [entry]
            while folders:
                folder = folders.pop()
                with os.scandir(worktree / folder) as items:
                    for item in items:
                        rel = f"{folder}/{item.name}"
                        if item.is_dir(follow_symlinks=False):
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


def _require_plain_names(rows) -> None:
    """Of what is moved or saved. A link holds a path, not a value, so its name says nothing."""
    for row in rows:
        *folders, name = parts = row["path"].split("/")
        if ".git" in parts:
            raise StaysError("nested-repository: " + "/".join(parts[:parts.index(".git") + 1]))
        if "link" not in row and (looks_secret(name) or any(looks_secret(part, folder=True) for part in folders)):
            raise StaysError(f"secret-looking-file: {row['path']}")


def _external_link(worktree: Path, row: dict) -> bool:
    # Inspect the link text only. A target can be missing or on a different mount.
    destination = worktree / Path(row["path"]).parent / row["link"]
    return not Path(os.path.abspath(destination)).is_relative_to(worktree)


def _partition(worktree: Path, groups: dict[str, list[dict]], is_tracked):
    """(entries that move, their files, files that go with the checkout, those of them that are links a tool
    does not make again)."""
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

    def generated(row):
        path = Path(row["path"])
        return "link" not in row and path.name.endswith(".tsbuildinfo") or any(
            generated_directory(parent) for parent in path.parents
            if parent.name.endswith(".egg-info") or parent.name in {".next", ".agent_runtime"})

    kept, files, discarded, links = [], [], [], []
    for entry, rows in groups.items():
        outside = [row for row in rows if not generated(row)]
        if all("link" in row and _external_link(worktree, row) for row in outside):
            discarded.extend(rows)
            links.extend(outside)
        else:
            # A result keeps the ignored directory intact, including its links and empty subfolders.
            kept.append(entry)
            files.extend(rows)
    return kept, _by_path(files), _by_path(discarded), _by_path(links)


def _by_path(rows):
    return sorted(rows, key=lambda row: row["path"])


def _existing(path: Path) -> Path:
    while not path.exists():
        path = path.parent
    return path


def plan(worktree: Path, primary: Path, entries: list[str], *, unused_since: float, is_tracked,
         left: tuple[Path, dict] | None = None, draft=None) -> Plan:
    """Reads only. Raises StaysError with the reason the results, and so the folder, stay: also when one was
    written after `unused_since`, which is all that shows of a training on another server. `left` is what a
    cut-off pass moved (`interrupted`): only a check sees one, a removal puts it back first."""
    entries = [entry.rstrip("/") for entry in entries]
    entries, files, discarded, links = _partition(worktree, _walk(worktree, entries), is_tracked)
    _require_plain_names(files)
    # Recent links still count as activity. Rebuildable caches go with the checkout.
    newest = max(chain(files, links), key=lambda row: row["mtime_ns"], default=None)
    if newest is not None and newest["mtime_ns"] > unused_since * 1e9:
        raise StaysError(f"written-lately: {newest['path']}")
    if draft is not None:
        # Untracked files are edits even when their names resemble ignored caches.
        new_files = list(chain(*_walk(worktree, draft.untracked).values()))
        _require_plain_names(new_files)
        entries += draft.untracked
        files = _by_path(chain(files, new_files))
        if any(row["mtime_ns"] >= draft.cutoff_ns for row in new_files):
            raise StaysError("uncommitted-changes-written-lately")
    if not files and left is None and draft is None:
        return Plan(worktree, None, [], [], None, discarded, links)
    place = place_for(worktree, primary)
    if left is None and os.path.lexists(place):
        raise StaysError(f"place-taken: {place}")
    reserved = {RECORD, RECORD + ".new"} | ({DRAFT} if draft is not None else set())
    if reserved.intersection(Path(entry).parts[0] for entry in entries):
        raise StaysError("name-taken: cleanup record or archive")
    if left is not None:
        here = {row["path"] for row in files}
        files += [row for row in left[1]["files"] if row["path"] not in here]
        entries += [entry for entry in left[1]["entries"] if entry not in entries]
    above = _existing(place)
    # Keep the original dirty checkout intact through preservation and verification.
    method = "rename" if draft is None and os.stat(above).st_dev == os.stat(worktree).st_dev else "copy"
    made = Plan(worktree, place, entries, files, method, discarded, links, draft)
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


def _write(path: Path, record: dict) -> None:
    """Replace the record; the bytes are on disk before anything it speaks of happens."""
    new = path.with_name(path.name + ".new")
    with new.open("w", encoding="utf-8") as handle:
        json.dump(record, handle, indent=1)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(new, path)


def _load(path: str) -> dict:
    record = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(record, dict) or record.get("schema_version") != 1:
        raise ValueError("unknown record")
    return record


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def recreate_command(primary, worktree, branch: str, head: str, *, saved_changes=False) -> str:
    from_what = [str(worktree), branch] if branch and branch != "detached" else ["--detach", str(worktree), head]
    git = ["git", "-C", str(primary)]
    recreate = shlex.join([*git, "worktree", "add", *from_what])
    if saved_changes and branch and branch != "detached":
        ref = shlex.join([*git, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"])
        detached = shlex.join([*git, "worktree", "add", "--detach", str(worktree), head])
        return f'if test "$({ref})" = {shlex.quote(head)}; then {recreate}; else {detached}; fi'
    return recreate


def _restore_command(place: Path, worktree: Path, head: str) -> str:
    git = shlex.join(["git", "--no-optional-locks", "-C", str(worktree)])
    archive = shlex.quote(str(place / DRAFT))
    destination = shlex.quote(str(worktree))
    return (
        f'(test "$({git} rev-parse --verify HEAD)" = {shlex.quote(head)} && '
        f'state=$({git} status --porcelain --untracked-files=all) && test -z "$state" && '
        'tmp=$(mktemp -d) && trap \'rm -rf -- "$tmp"\' EXIT && trap \'exit 1\' HUP INT TERM && '
        f'tar -xf {archive} -C "$tmp" && '
        f'{git} apply --allow-empty --whitespace=nowarn --index "$tmp/staged.patch" && '
        f'{git} apply --allow-empty --whitespace=nowarn "$tmp/unstaged.patch" && '
        f'cd {shlex.quote(str(place))} && '
        f'xargs -0 -r cp -an --parents -t {destination} -- < "$tmp/entries")'
    )


class Draft:
    """Read-only eligibility evidence and an exact replay of an old dirty checkout."""

    def __init__(self, worktree, gitdir, head, tracked, untracked, cutoff, run):
        self.worktree, self.head, self.untracked = worktree, head, untracked
        self.cutoff_ns = int(cutoff * 1e9)
        self.run = run
        self.index = self.git(worktree, "ls-files", "--stage", "-z").stdout
        base = self.git(worktree, "ls-tree", "-r", "-z", head).stdout
        index, base = ([row.split("\t", 1) for row in text.split("\0") if row] for text in (self.index, base))
        members = index + base
        # `--force` skips git's own refusal of a worktree that holds a submodule's repository.
        if (gitdir / "modules").exists() or any(meta.startswith("160000 ") for meta, _path in members):
            raise StaysError("submodule")
        if any(meta.rsplit(" ", 1)[-1] in {"1", "2", "3"} for meta, _path in members):
            raise StaysError("unmerged-index")
        added = {path for meta, path in index if not meta.startswith("120000 ")} - {path for _meta, path in base}
        _require_plain_names({"path": path} for path in sorted(added))
        # A tracked file git calls unchanged though it is not there lies outside a sparse checkout.
        changed = {*tracked, *untracked}
        self.paths = sorted(changed.union(
            path for path in {path for _meta, path in members} - changed if os.path.lexists(worktree / path)))
        # Where git does not look at the executable bit, only a new file's copy keeps it.
        modes = self.git(worktree, "config", "--type=bool", "--default=true", "--get", "core.fileMode").stdout
        self.modes = set(untracked if modes.strip() == "false" else self.paths)
        stamps = [item.lstat().st_mtime_ns for item in (worktree, gitdir / "HEAD", gitdir / "index")]
        for path in tracked:
            item = worktree / path
            while (info := self.file_info(worktree, item)) is None:
                item = item.parent  # the parent's mtime sees an unstaged deletion
            stamps.append(info.st_mtime_ns)
        if max(stamps) >= self.cutoff_ns:
            raise StaysError("uncommitted-changes-written-lately")
        self.status = self.read_status(worktree)

    def git(self, folder, *args):
        return self.run(["git", "-C", str(folder), *args], stdout_errors="surrogateescape")

    def read_status(self, folder):
        return self.run(
            ["git", "--no-optional-locks", "-C", str(folder), "status", "--porcelain=v1",
             "--no-renames", "-z", "--untracked-files=all"],
            stdout_errors="surrogateescape",
        ).stdout

    @staticmethod
    def file_info(root, path):
        if not path.is_relative_to(root) or path.parent.resolve() != path.parent:
            raise StaysError("ambiguous-working-path")
        try:
            return path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return None

    def tree(self, root, *, contents=False):
        for rel in self.paths:
            path = root / rel
            info = self.file_info(root, path)
            if info is None:
                yield None
            elif not contents:
                yield (info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
            elif stat.S_ISLNK(info.st_mode):
                yield ("link", os.readlink(path))
            elif stat.S_ISREG(info.st_mode):
                yield ("file", rel in self.modes and bool(info.st_mode & stat.S_IXUSR), _digest(path))
            elif stat.S_ISDIR(info.st_mode):
                yield ("directory",)
            else:
                raise StaysError("unsupported-working-file")

    def unchanged(self):
        return (
            self.index == self.git(self.worktree, "ls-files", "--stage", "-z").stdout
            and self.status == self.read_status(self.worktree)
            and self.fingerprint == tuple(self.tree(self.worktree))
        )

    def save(self, made, primary):
        self.fingerprint = tuple(self.tree(self.worktree))
        with tempfile.TemporaryDirectory(prefix="cleanup-restore-") as scratch:
            folder = Path(scratch)
            for label, flags in (("staged", ["--cached", self.head]), ("unstaged", [])):
                self.git(self.worktree, "-c", "diff.autoRefreshIndex=false", "diff", "--binary", "--no-renames",
                         "--no-ext-diff", "--no-textconv", "--no-color", "--src-prefix=a/", "--dst-prefix=b/",
                         f"--output={folder / label}.patch", *flags)
            # Ignored results stay in the place, compared by `_copy`; only new files go back into a checkout.
            (folder / "entries").write_bytes(b"".join(os.fsencode(entry) + b"\0" for entry in self.untracked))
            with (made.place / DRAFT).open("xb") as output:
                with tarfile.open(fileobj=output, mode="w") as archive:
                    for name in ("staged.patch", "unstaged.patch", "entries"):
                        archive.add(folder / name, arcname=name)
                output.flush()
                os.fsync(output.fileno())

            restored = folder / "restored"
            self.run(["git", "-c", "core.hooksPath=/dev/null", "clone", "--shared", "--no-checkout",
                      "--", str(primary), str(restored)])
            self.git(restored, "-c", "core.hooksPath=/dev/null", "checkout", "--detach", self.head)
            self.run(["sh", "-c", _restore_command(made.place, restored, self.head)])
            status = self.read_status(restored)
            index = self.git(restored, "ls-files", "--stage", "-z").stdout
            if (status != self.status or index != self.index
                    or tuple(self.tree(restored, contents=True)) != tuple(self.tree(self.worktree, contents=True))
                    or not self.unchanged()):
                raise StaysError("uncommitted-restore-does-not-match")


# The claim.

def git_dir(worktree: Path) -> Path | None:
    """A linked worktree's own git directory, as its `.git` file names it; None when that cannot be read."""
    try:
        link = (worktree / ".git").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    return Path(os.path.normpath(worktree / link.removeprefix("gitdir: ").strip()))


class Claim:
    """This pass's hold on one worktree. `place` in the file says where its results may be meanwhile."""

    def __init__(self, gitdir: Path, names: list[str], record: dict):
        self.gitdir, self.names, self.record = gitdir, names, record

    def moving_to(self, place: Path | None) -> None:
        self.record["place"] = str(place or "")
        _write(self.gitdir / self.names[-1], self.record)

    def release(self) -> None:
        """Not while results may still be away: then the claim stays, and the next pass puts them back."""
        if not self.record["place"]:
            for name in self.names:  # the first one first: see `claim`
                (self.gitdir / name).unlink(missing_ok=True)


def _claims(gitdir: Path) -> tuple[list[dict], str]:
    """(the claims from the first to the one that counts, the name a next one has to take). A claim that takes
    over a cut-off one is named after that one's token."""
    found, name = [], CLAIM
    while True:
        path = gitdir / name
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return found, name
        info = os.stat(path)
        try:
            record = dict(json.loads(text))
        except (TypeError, ValueError):
            record = {}  # it is being written, or its pass was cut off right there: nothing moved under it
        record.setdefault("token", f"{info.st_ino}-{info.st_mtime_ns}")
        found.append({**record, "name": name, "mtime": info.st_mtime})
        name = f"{CLAIM}.{record['token']}"


def _claim_may_live(held: dict) -> bool:
    import process_row
    mover = held.get("mover") or {}
    if mover.get("host") != socket.gethostname():
        return time.time() - held["mtime"] < OTHER_HOST_SECONDS
    pid = mover.get("pid")
    if type(pid) is not int or not process_row.exists(pid):
        return False
    row = process_row.row(pid)
    return row is None or row["start"] == mover.get("start")


def _cut_off(gitdir: Path) -> tuple[list[dict], str]:
    """`_claims`, all of them cut off. Raises StaysError while another pass holds the worktree."""
    found, name = _claims(gitdir)
    if found and _claim_may_live(found[-1]):
        raise StaysError(f"another-pass-holds-it: {(found[-1].get('mover') or {}).get('host', 'unknown')}")
    return found, name


def _left(worktree: Path, claims: list[dict]) -> tuple[Path, dict] | None:
    """`(place, record)` of what a cut-off pass moved out of this worktree and nobody put back."""
    place = next((held["place"] for held in reversed(claims) if "place" in held), "")
    if not place:
        return None
    place = Path(place)
    if not place.parent.parent.parent.is_dir():
        raise StaysError(f"raw-data-root-not-there: {place}")
    try:
        record = _load(str(place / RECORD))
    except FileNotFoundError:
        return None  # it was cut off before the first file moved, or everything is back
    if record.get("worktree") != str(worktree) or record.get("state") not in ("moving", "moved"):
        return None
    return place, record


def interrupted(worktree: Path, gitdir: Path) -> tuple[Path, dict] | None:
    """What `claim` would put back. Reads only."""
    return _left(worktree, _cut_off(gitdir)[0])


def claim(worktree: Path, gitdir: Path) -> Claim:
    """Take the worktree for this pass, first putting back what a cut-off pass moved. Raises StaysError when
    another pass has it. Creating a file that must not exist yet is what one server alone wins, also on NFS;
    and a cut-off claim is followed, not replaced, so that only one pass can take over from it."""
    before, name = _cut_off(gitdir)
    record = {"token": uuid.uuid4().hex, "mover": _mover()}
    try:
        handle = (gitdir / name).open("x", encoding="utf-8")
    except FileExistsError:
        raise StaysError("another-pass-holds-it: it was first") from None
    try:
        with handle:
            json.dump(record, handle)
            handle.flush()
            os.fsync(handle.fileno())
        if before and [held["token"] for held in _claims(gitdir)[0]][:1] != [before[0]["token"]]:
            # The pass that took over in between is done and let go.
            raise StaysError("another-pass-holds-it: it was first")
        left = _left(worktree, before)
        if left is not None:
            put_back(worktree, *left)
        made = Claim(gitdir, [held["name"] for held in before] + [name], record)
        made.moving_to(None)
    except BaseException:  # the cut-off claim counts again, and still says where the results are
        (gitdir / name).unlink(missing_ok=True)
        raise
    return made


def settle(worktree: Path, gitdir: Path) -> None:
    """Put back what a cut-off pass moved, if one left its claim. Raises StaysError while another pass holds it."""
    if os.path.lexists(gitdir / CLAIM):
        claim(worktree, gitdir).release()


# Moving.

class Moved:
    """A move in progress or done: the plan and its record. `put_back` undoes it, `finish` closes it."""

    def __init__(self, made: Plan, record: dict, held: Claim):
        self.plan, self.record, self.claim = made, record, held

    def put_back(self) -> None:
        put_back(self.plan.worktree, self.plan.place, self.record)
        with contextlib.suppress(FileNotFoundError):  # git already took the worktree apart
            self.claim.moving_to(None)

    def finish(self) -> None:
        self.record.update(state="removed", removed_at=_now())
        self.record.pop("folder_times", None)
        _write(self.plan.place / RECORD, self.record)

    def begin_removal(self) -> None:
        """Once Git may have deleted tracked files, retain the verified archive on interruption."""
        self.record["state"] = "removing"
        _write(self.plan.place / RECORD, self.record)
        _sync_dir(self.plan.place)


def _sync_dir(folder: Path) -> None:
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _open_place(place: Path, record: dict) -> None:
    """`place` appears together with its record, and never over something that is there."""
    place.parent.mkdir(parents=True, exist_ok=True)
    fresh = place.with_name(f".{place.name}.new")
    with contextlib.suppress(FileNotFoundError):  # a pass cut off in this step left at most the record here
        for name in (RECORD, RECORD + ".new"):
            (fresh / name).unlink(missing_ok=True)
        fresh.rmdir()
    fresh.mkdir()
    _write(fresh / RECORD, record)
    if os.path.lexists(place):
        raise StaysError(f"place-taken: {place}")
    os.rename(fresh, place)


def move(made: Plan, held: Claim, *, primary: Path, branch: str, head: str) -> Moved:
    """Move the planned results. On any failure they are back where they were and the error is raised."""
    parents = {str(Path(entry).parent) for entry in made.entries} | {"."}
    times = {rel: [(info := os.stat(made.worktree / rel)).st_atime_ns, info.st_mtime_ns] for rel in parents}
    record = {
        "schema_version": 1, "state": "moving", "worktree": str(made.worktree), "primary_worktree": str(primary),
        "branch": branch, "head": head, "moved_at": _now(), "method": made.method,
        "recreate": recreate_command(primary, made.worktree, branch, head, saved_changes=made.draft is not None),
        "entries": made.entries, "folder_times": times, "files": made.files}
    if made.draft is not None:
        record["restore"] = _restore_command(made.place, made.worktree, head)
    moved = Moved(made, record, held)
    with contextlib.suppress(OSError):  # `assets/raw` may be new; `_left` takes a missing root for a missing disk
        made.place.parent.parent.parent.mkdir(exist_ok=True)
    held.moving_to(made.place)
    try:
        _open_place(made.place, record)
    except StaysError:
        held.moving_to(None)
        raise
    except OSError as exc:
        held.moving_to(None)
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
                _write(made.place / RECORD, record)
        if made.method == "copy":
            _copy(made)
        if made.draft is not None:
            made.draft.save(made, primary)
        else:
            _restore_times(made.worktree, times)
        record["state"] = "moved"
        _write(made.place / RECORD, record)
        if made.draft is not None:
            directories = (Path(base) for base, _, _ in os.walk(made.place, topdown=False))
            for folder in chain(directories, (made.place.parent, made.place.parent.parent)):
                _sync_dir(folder)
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
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as handle:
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
        with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), "rb") as reading, target.open("xb") as writing:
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


def put_back(worktree: Path, place: Path, record: dict) -> None:
    """Undo a move whose worktree is still there. What cannot go back stays where it is, with the record."""
    gitdir = git_dir(worktree)
    if gitdir is None or not (gitdir / "HEAD").is_file():
        return  # git already took it apart: the results stay in their new place
    if not os.path.lexists(place) or record.get("state") == "removing":
        return
    if record["method"] == "rename":
        _rename_back(worktree, place, record["entries"])
    else:
        _drop_copies(worktree, place, record["files"])
    if record.get("restore"):
        (place / DRAFT).unlink(missing_ok=True)
    _drop_folders(place)
    if not record.get("restore"):
        _restore_times(worktree, record.get("folder_times") or {})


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
    with contextlib.suppress(OSError, RuntimeError, ValueError):
        for place in _places(worktree.parent.with_name(beside[:-len("-wt")]), worktree.name, setting):
            with contextlib.suppress(FileNotFoundError):
                info = os.stat(place / RECORD)
                if _cached_origin(str(place / RECORD), (info.st_ino, info.st_size, info.st_mtime_ns)) == str(worktree):
                    return place
    return None


def removal(worktree, audit: Path) -> dict | None:
    """Recreation, saved results and optional draft restoration for a removed worktree, from the record beside
    its results or from a later removal that moved nothing there."""
    place = results_of(worktree)
    results = str(place) if place else ""
    record = _load(str(place / RECORD)) if place else {}
    since = (record.get("removed_at") or record.get("moved_at") or "")[:19]
    try:
        lines = audit.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in reversed(lines):
        with contextlib.suppress(ValueError, AttributeError):
            row = json.loads(line)
            if row.get("action") == "removed" and row.get("worktree") == str(worktree):
                if record and (row.get("results_to") or row.get("at", "")[:19] < since):
                    break  # the row of the record's own removal, or an older one
                return {"recreate": recreate_command(row["primary_worktree"], worktree, row["branch"], row["head"]),
                        "results": results}
    # The archive may have moved with its raw data folder since the record was written.
    restore = {"restore": _restore_command(place, Path(worktree), record["head"])} if record.get("restore") else {}
    return {"recreate": record["recreate"], "results": results} | restore if record else None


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
