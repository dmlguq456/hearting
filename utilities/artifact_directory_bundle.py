"""Bounded-memory directory bundle selection, descriptor, and tree verification.

A raw tree a person approved for deletion in place leaves a marker beside the descriptors,
`<name>.retired.json` (§47 D-137): the tree's sealed numbers, the list of the files it had, and
the files that were kept.  With `moved_to` the tree was not deleted but moved, to that path below the
raw data root.  This module only reads it; nothing here deletes or moves raw data or writes one.

Raw data a cycle keeps outside the artifact root leaves two ordinary files there when the cycle first
closes (§47 D-138): `raw-data.location.json` says where, below the raw data root, and
`raw-data.files.tsv` lists path, bytes and SHA-256 of each file.  `read_outside` makes them.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Sequence, Tuple

import artifact_manifest

SCHEMA = "hearting-directory-bundle/v1"
ALGORITHM = "sha256-canonical-leaf-list/v1"
MEDIA_TYPE = "application/vnd.hearting.directory-bundle+json"
CHUNK_BYTES = 1024 * 1024
MAX_DESCRIPTOR_BYTES = 64 * 1024
DESCRIPTOR_DIRECTORY = "artifacts/_internal/directory-bundles"
RETIRED_SCHEMA = "hearting-retired-bundle/v1"
RETIRED_SUFFIX = ".retired.json"
RAW_DATA_ROOT = "raw-data-root"
LOCATION_SCHEMA = "hearting-raw-data-location/v1"
MAX_RETIRED_BYTES = 8 * 1024 * 1024
MAX_FILE_LIST_BYTES = 256 * 1024 * 1024
# A folder whose files would take this many manifest rows is a bundle, whatever its name (§47 D-139).
MANY_ROWS = 2000


class DirectoryBundleError(ValueError):
    def __init__(self, code: str, path: str = "", detail: str = "") -> None:
        super().__init__(f"{code}: {path}: {detail}" if detail else f"{code}: {path}")
        self.code, self.path, self.detail = code, path, detail or code


@dataclass(frozen=True)
class Leaf:
    path: str
    digest: str
    size: int
    fingerprint: Tuple[int, int, int, int, int]


@dataclass(frozen=True)
class Tree:
    directory: str
    leaves: Tuple[Leaf, ...]
    directories: Tuple[Tuple[str, Tuple[int, int, int, int, int]], ...]
    body: Mapping[str, Any]
    descriptor: bytes
    descriptor_digest: str


@dataclass(frozen=True)
class Retired:
    """One tree deleted in place after approval, as its marker tells it.

    `files` is the whole tree before the deletion (path below `directory` -> digest, size); `kept` are the
    ones that stay.  `body` is the marker itself, with the words written for people.  `moved_to` is the new
    place (`kind`, `path`) of a tree that was moved; None when it was deleted."""
    locator: str
    file_list: str
    directory: str
    body: Mapping[str, Any]
    files: Mapping[str, Tuple[str, int]]
    kept: frozenset
    moved_to: Mapping[str, str] | None = None

    def deleted(self, rel: str) -> Tuple[str, int] | None:
        """(digest, size) of a cycle-relative path the marker says is gone, else None."""
        if not rel.startswith(self.directory + "/"):
            return None
        inner = rel[len(self.directory) + 1:]
        return None if inner in self.kept else self.files.get(inner)


def _identity(st: os.stat_result) -> Tuple[int, int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _open_directory_chain(path: Path) -> int:
    """Open every absolute path component without following a symlink."""
    absolute = Path(os.path.abspath(path))
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(absolute.anchor or "/", flags)
    try:
        for part in absolute.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _open_relative_directory(root_fd: int, relative: str) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.dup(root_fd)
    try:
        for part in relative.split("/"):
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _canonical(value: Any) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise DirectoryBundleError("descriptor-invalid", detail=str(exc)) from exc


def canonical_descriptor_bytes(body: Mapping[str, Any]) -> bytes:
    validate_body(body)
    return _canonical(body)


def parse_descriptor(data: bytes) -> Dict[str, Any]:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise DirectoryBundleError("descriptor-duplicate-key", key)
            result[key] = value
        return result
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=pairs,
                           parse_constant=lambda token: (_ for _ in ()).throw(
                               DirectoryBundleError("descriptor-invalid-number", token)))
    except DirectoryBundleError:
        raise
    except (UnicodeError, ValueError, TypeError) as exc:
        raise DirectoryBundleError("descriptor-invalid", detail=str(exc)) from exc
    validate_body(value)
    if _canonical(value) != data:
        raise DirectoryBundleError("descriptor-noncanonical")
    return value


def validate_body(body: Any) -> None:
    keys = {"schema", "directory", "file_count", "total_bytes", "tree_digest", "digest_algorithm"}
    if not isinstance(body, dict) or set(body) != keys:
        raise DirectoryBundleError("descriptor-unknown-or-missing-field")
    if body["schema"] != SCHEMA or body["digest_algorithm"] != ALGORITHM:
        raise DirectoryBundleError("descriptor-schema-or-algorithm")
    directory = body["directory"]
    if not isinstance(directory, dict) or set(directory) != {"kind", "path"} or directory["kind"] != "cycle-relative":
        raise DirectoryBundleError("descriptor-directory-invalid")
    path = directory["path"]
    if (not isinstance(path, str) or not path.startswith("artifacts/")
            or not artifact_manifest.validate_locator_path(path).ok):
        raise DirectoryBundleError("descriptor-directory-invalid", str(path))
    _validate_totals(body)


def _validate_totals(body: Mapping[str, Any]) -> None:
    if isinstance(body["file_count"], bool) or not isinstance(body["file_count"], int) or body["file_count"] <= 0:
        raise DirectoryBundleError("descriptor-file-count-invalid")
    if isinstance(body["total_bytes"], bool) or not isinstance(body["total_bytes"], int) or body["total_bytes"] < 0:
        raise DirectoryBundleError("descriptor-total-bytes-invalid")
    digest = body["tree_digest"]
    if not isinstance(digest, str) or len(digest) != 71 or not digest.startswith("sha256:") or any(c not in "0123456789abcdef" for c in digest[7:]):
        raise DirectoryBundleError("descriptor-tree-digest-invalid")


def _with_many_rows(rows: Sequence[str], bundles: Iterable[str], apart: Iterable[str]) -> List[str]:
    """`bundles`, and every folder that would still take `MANY_ROWS` rows, counted from the innermost one out.

    A folder found here takes one row in the folder above it, and belongs to that one's tree once it is found too.
    One that holds a path of `apart` or of `bundles`, or is one, is not: `raw-results` keeps a descriptor of its
    own, the one an approved deletion names (§47 D-137)."""
    def over(path: str) -> List[str]:
        return [path[:index] for index, char in enumerate(path) if char == "/"]

    found = set(bundles)
    closed = {folder for path in (*apart, *found) for folder in (path, *over(path))}
    count = Counter(path.rpartition("/")[0] for path in rows)
    folders = {folder for path in count for folder in (path, *over(path))}
    for folder in sorted(folders, key=lambda path: path.count("/"), reverse=True):
        many = count[folder] >= MANY_ROWS and folder not in closed
        if many:
            found = {path for path in found if not path.startswith(folder + "/")} | {folder}
        count[folder.rpartition("/")[0]] += 1 if many else count[folder]
    return list(found)


def select_outermost(artifacts: Path, *, prune_directory: Callable[[Path], bool] | None = None,
                     takes_row: Callable[[str], bool] | None = None,
                     keep_rows: Callable[[Sequence[str]], Iterable[str]] = lambda rows: ()) -> Tuple[str, ...]:
    """Find outermost raw-results directories, optionally applying candidate policy.

    With `takes_row` (would this file get a manifest row of its own?) the folders of `MANY_ROWS` such files
    are found too, by `_with_many_rows`.  A link, an excluded folder, a special file or a name no bundle can
    hold keeps the folders above it out, and so do the paths `keep_rows` names when it is shown all the rows.

    Candidate collection excludes links without following them. A tree containing
    one stays in ordinary file collection, which records the excluded link.
    Without a candidate policy links stop the selection.
    """
    root = Path(artifacts)
    try:
        rst = os.lstat(root)
    except OSError as exc:
        raise DirectoryBundleError("artifacts-dir-missing", str(root), str(exc)) from exc
    if not stat.S_ISDIR(rst.st_mode):
        raise DirectoryBundleError("artifacts-dir-not-directory", str(root))
    if prune_directory is not None and prune_directory(root):
        return ()
    selected: List[str] = []
    rows_taken: List[str] = []
    apart: List[str] = [DESCRIPTOR_DIRECTORY]
    stack = [(root, "artifacts")]

    def has_excluded_descendant(start: Path) -> bool:
        """A bundle cannot cover links or subtrees that candidate collection excludes."""
        pending = [start]
        found = False
        while pending:
            directory = pending.pop()
            try:
                with os.scandir(directory) as entries:
                    children = sorted(entries, key=lambda e: e.name)
            except OSError as exc:
                raise DirectoryBundleError("tree-read-failed", str(directory), str(exc)) from exc
            for child in children:
                try:
                    info = child.stat(follow_symlinks=False)
                except OSError as exc:
                    raise DirectoryBundleError("tree-read-failed", child.path, str(exc)) from exc
                if stat.S_ISLNK(info.st_mode):
                    found = True
                    continue
                if not stat.S_ISDIR(info.st_mode):
                    continue
                child_path = Path(child.path)
                if prune_directory is not None and prune_directory(child_path):
                    found = True
                    continue
                pending.append(child_path)
        return found

    while stack:
        directory, rel = stack.pop()
        try:
            with os.scandir(directory) as entries:
                rows = sorted(entries, key=lambda e: e.name.encode("utf-8"), reverse=True)
        except OSError as exc:
            raise DirectoryBundleError("tree-read-failed", rel, str(exc)) from exc
        for entry in rows:
            child_rel = f"{rel}/{entry.name}"
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise DirectoryBundleError("tree-read-failed", child_rel, str(exc)) from exc
            if prune_directory is not None and stat.S_ISLNK(info.st_mode):
                apart.append(child_rel)
                continue
            if stat.S_ISDIR(info.st_mode) and prune_directory is not None:
                if prune_directory(Path(entry.path)):
                    apart.append(child_rel)
                    continue
            if entry.name == "raw-results":
                if stat.S_ISDIR(info.st_mode):
                    if prune_directory is None or not has_excluded_descendant(Path(entry.path)):
                        selected.append(child_rel)
                        continue
                    # Keep searching for nested candidates outside excluded entries;
                    # the outer tree will be collected as ordinary files instead.
                    stack.append((Path(entry.path), child_rel))
                    continue
                if stat.S_ISLNK(info.st_mode):
                    raise DirectoryBundleError("raw-results-symlink", child_rel)
            if stat.S_ISDIR(info.st_mode):
                stack.append((Path(entry.path), child_rel))
            if takes_row is None:
                continue
            if (not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                    or not artifact_manifest.validate_locator_path(child_rel).ok):
                apart.append(child_rel)
            elif stat.S_ISREG(info.st_mode) and takes_row(child_rel):
                rows_taken.append(child_rel)
    if takes_row is not None:
        selected = _with_many_rows(rows_taken, selected, [*apart, *keep_rows(rows_taken)])
    return tuple(sorted(selected, key=lambda p: p.encode("utf-8")))


def _hash_fd(fd: int, rel: str) -> Tuple[str, int, Tuple[int, int, int, int, int]]:
    before = os.fstat(fd)
    if not stat.S_ISREG(before.st_mode):
        raise DirectoryBundleError("tree-non-regular", rel)
    digest = hashlib.sha256()
    size = 0
    with os.fdopen(os.dup(fd), "rb") as stream:
        while True:
            chunk = stream.read(CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    after = os.fstat(fd)
    if _identity(before) != _identity(after) or size != after.st_size:
        raise DirectoryBundleError("output-changed-while-reading", rel)
    return "sha256:" + digest.hexdigest(), size, _identity(before)


def scan_tree(cycle_root: Path, directory: str, *, stop: Callable[[int, bool], bool] | None = None,
              known: Mapping[str, Sequence[Any]] | None = None, note: Callable[[Leaf], None] | None = None) -> Tree:
    """The bundle of one tree.  `stop`, `known` and `note` are `read_tree`'s: only a close gives them."""
    leaves, dirs = read_tree(cycle_root, directory, named=lambda path: artifact_manifest.validate_locator_path(path).ok,
                             stop=stop, known=known, note=note)
    body = {"schema": SCHEMA, "directory": {"kind": "cycle-relative", "path": directory}, **_totals(leaves)}
    descriptor = canonical_descriptor_bytes(body)
    return Tree(directory, leaves, dirs, body, descriptor,
                "sha256:" + hashlib.sha256(descriptor).hexdigest())


def kept_row(identity: Sequence[int]) -> List[int]:
    """Size, mtime and inode of an `_identity`: what the refresh bookkeeping knows an unchanged file by."""
    return [identity[2], identity[3], identity[1]]


def _next_directory(done_fd: int, root_fd: int, rel: str, listed: Tuple[int, ...]) -> int:
    """Open the next folder, following no link, and close the one just read: still the one that was listed."""
    try:
        fd = _open_relative_directory(root_fd, rel)
    except OSError as exc:
        raise DirectoryBundleError("output-changed-while-reading", rel, str(exc)) from exc
    if _identity(os.fstat(fd)) != listed:
        os.close(fd)
        raise DirectoryBundleError("output-changed-while-reading", rel)
    os.close(done_fd)
    return fd


def _totals(leaves: Sequence[Leaf]) -> Dict[str, Any]:
    return {"file_count": len(leaves), "total_bytes": sum(x.size for x in leaves),
            "tree_digest": _tree_digest((x.path, x.digest, x.size) for x in leaves), "digest_algorithm": ALGORITHM}


def read_tree(root: Path, directory: str, *, named: Callable[[str], bool], skip: Sequence[str] = (),
              links: List[str] | None = None, stop: Callable[[int, bool], bool] | None = None,
              known: Mapping[str, Sequence[Any]] | None = None, note: Callable[[Leaf], None] | None = None):
    """The files (hashed, in path order) and folders of `directory` below `root`, following no link.

    `named` judges each path below `root`.  A link refuses the tree, or with `links` is left out and
    named there.  `skip` are folders below `directory` that are not its own.  `stop` is asked before
    each file, with its size and whether it has to be read.  `known` holds `[*kept_row, digest]` of files an earlier read hashed: one
    that is still the same is not read again.  `note` is told of each file that was read.

    Folders are opened in turn, not all at once, so their number has no limit."""
    root = Path(os.path.abspath(root))
    if not named(directory):
        raise DirectoryBundleError("tree-locator-invalid", directory)
    root_fd = None
    try:
        root_fd = _open_directory_chain(root)
        base_fd = _open_relative_directory(root_fd, directory)
    except OSError as exc:
        if root_fd is not None:
            os.close(root_fd)
        raise DirectoryBundleError("tree-ancestor-unsafe", directory, str(exc)) from exc
    base_stat = os.fstat(base_fd)
    if not stat.S_ISDIR(base_stat.st_mode):
        os.close(base_fd)
        os.close(root_fd)
        raise DirectoryBundleError("tree-not-directory", directory)
    leaves: List[Leaf] = []
    dirs: List[Tuple[str, Tuple[int, int, int, int, int]]] = []
    listing: List[Tuple[str, str, Tuple[int, int, int, int, int]]] = []
    stack: List[Tuple[str, Tuple[int, int, int, int, int]]] = [("", _identity(base_stat))]
    try:
      while stack:
        inner, listed = stack.pop()
        if inner:
            base_fd = _next_directory(base_fd, root_fd, f"{directory}/{inner}", listed)
        current_fd = base_fd
        st = os.fstat(current_fd)
        dirs.append((inner, _identity(st)))
        try:
            with os.scandir(current_fd) as it:
                entries = sorted(it, key=lambda e: e.name.encode("utf-8"))
        except OSError as exc:
            raise DirectoryBundleError("tree-read-failed", inner, str(exc)) from exc
        for entry in entries:
            rel_inner = f"{inner}/{entry.name}" if inner else entry.name
            rel = f"{directory}/{rel_inner}"
            try:
                pre = entry.stat(follow_symlinks=False)
            except OSError as exc:
                raise DirectoryBundleError("tree-read-failed", rel, str(exc)) from exc
            if stat.S_ISLNK(pre.st_mode):
                if links is None:
                    raise DirectoryBundleError("tree-symlink-forbidden", rel)
                links.append(rel_inner)
                continue
            if stat.S_ISDIR(pre.st_mode):
                if rel_inner in skip:
                    continue
                if not named(rel):
                    raise DirectoryBundleError("tree-locator-invalid", rel)
                listing.append((rel_inner, "directory", _identity(pre)))
                try:
                    child_fd = os.open(entry.name, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) |
                                       getattr(os, "O_NOFOLLOW", 0), dir_fd=current_fd)
                except OSError as exc:
                    raise DirectoryBundleError("tree-ancestor-unsafe", rel, str(exc)) from exc
                opened = _identity(os.fstat(child_fd))
                os.close(child_fd)
                if opened != _identity(pre):
                    raise DirectoryBundleError("output-changed-while-reading", rel)
                stack.append((rel_inner, opened))
                continue
            if not stat.S_ISREG(pre.st_mode):
                raise DirectoryBundleError("tree-non-regular", rel)
            if not named(rel):
                raise DirectoryBundleError("tree-locator-invalid", rel)
            row = known.get(rel_inner) if known else None
            same = row is not None and list(row[:3]) == kept_row(_identity(pre))
            if stop is not None and stop(pre.st_size, not same):
                raise DirectoryBundleError("tree-read-stopped", rel, "too much for a background close to read")
            if same:
                leaves.append(Leaf(rel_inner, row[3], pre.st_size, _identity(pre)))
                listing.append((rel_inner, "file", _identity(pre)))
                continue
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            try:
                fd = os.open(entry.name, flags, dir_fd=current_fd)
            except OSError as exc:
                raise DirectoryBundleError("tree-open-failed", rel, str(exc)) from exc
            try:
                fdst = os.fstat(fd)
                if _identity(pre) != _identity(fdst):
                    raise DirectoryBundleError("output-changed-while-reading", rel)
                digest, size, fingerprint = _hash_fd(fd, rel)
            finally:
                os.close(fd)
            try:
                post = os.stat(entry.name, dir_fd=current_fd, follow_symlinks=False)
            except OSError as exc:
                raise DirectoryBundleError("output-changed-while-reading", rel, str(exc)) from exc
            if _identity(post) != fingerprint:
                raise DirectoryBundleError("output-changed-while-reading", rel)
            leaves.append(Leaf(rel_inner, digest, size, fingerprint))
            listing.append((rel_inner, "file", fingerprint))
            if note is not None:
                note(leaves[-1])
    finally:
      os.close(base_fd)
      os.close(root_fd)
    if not leaves:
        raise DirectoryBundleError("tree-empty", directory)
    leaves.sort(key=lambda leaf: leaf.path.encode("utf-8"))
    # Final inventory detects additions, removals, replacements, and directory races.
    check = scan_inventory(root, directory, skip=skip, links_left_out=links is not None)
    if check != tuple(sorted(listing, key=lambda x: x[0].encode("utf-8"))):
        raise DirectoryBundleError("output-changed-while-reading", directory, "tree inventory changed")
    return tuple(leaves), tuple(dirs)


@dataclass(frozen=True)
class Outside:
    """What a cycle keeps below the raw data root, as it was read once: the record's body without its
    `file_list`, and that list (None when it could not be made; `problem` says why)."""
    body: Mapping[str, Any]
    listing: bytes | None


def read_outside(raw_root: Path, directory: str, *, skip: Sequence[str] = (),
                 stop: Callable[[int, bool], bool] | None = None, known: Mapping[str, Sequence[Any]] | None = None,
                 note: Callable[[Leaf], None] | None = None) -> Outside | None:
    """Read the folder `directory` (a path below the raw data root) for the record of a close.

    None when nothing is kept there.  Every other failure is a `problem`, never an error: a close does
    not wait for raw data.  Links are left out and named in `problem`; the rest is listed."""
    links: List[str] = []
    leaves: Tuple[Leaf, ...] = ()
    problem = None
    try:
        os.lstat(raw_root)
        try:
            os.lstat(Path(raw_root) / directory)
        except (FileNotFoundError, NotADirectoryError):
            return None
        leaves, _dirs = read_tree(raw_root, directory, named=_below_a_root, skip=skip, links=links, stop=stop,
                                  known=known, note=note)
    except DirectoryBundleError as exc:
        if exc.code == "tree-empty" and not links:
            return None
        problem = str(exc)
    except (OSError, UnicodeError) as exc:      # a name that is not UTF-8 is met while sorting
        problem = f"raw-data-unreadable: {exc}"
    if links:
        left_out = f"symbolic links left out: {len(links)}, first {links[0]}"
        problem = f"{problem}; {left_out}" if problem else left_out
    totals = _totals(leaves) if leaves else dict.fromkeys(("file_count", "total_bytes", "tree_digest", "digest_algorithm"))
    body = {"schema": LOCATION_SCHEMA, "location": {"kind": RAW_DATA_ROOT, "path": directory}, **totals,
            "read_from": {"path": str(Path(raw_root) / directory), "host": os.uname().nodename}, "problem": problem}
    listing = "".join(f"{leaf.path}\t{leaf.size}\t{leaf.digest[7:]}\n" for leaf in leaves).encode("utf-8")
    return Outside(body, listing if leaves else None)


def scan_inventory(cycle_root: Path, directory: str, *, skip: Sequence[str] = (), links_left_out: bool = False):
    rows = []
    root_fd = _open_directory_chain(cycle_root)
    current_fd = _open_relative_directory(root_fd, directory)
    stack: List[Tuple[str, Tuple[int, ...]]] = [("", ())]
    try:
        while stack:
            inner, listed = stack.pop()
            if inner:
                current_fd = _next_directory(current_fd, root_fd, f"{directory}/{inner}", listed)
            try:
                entries = list(os.scandir(current_fd))
            except OSError as exc:
                raise DirectoryBundleError("tree-read-failed", inner, str(exc)) from exc
            for entry in entries:
                rel = f"{inner}/{entry.name}" if inner else entry.name
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    raise DirectoryBundleError("tree-read-failed", rel, str(exc)) from exc
                if stat.S_ISDIR(st.st_mode):
                    if rel in skip:
                        continue
                    rows.append((rel, "directory", _identity(st)))
                    child = os.open(entry.name, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) |
                                    getattr(os, "O_NOFOLLOW", 0), dir_fd=current_fd)
                    opened = _identity(os.fstat(child))
                    os.close(child)
                    if opened != _identity(st):
                        raise DirectoryBundleError("output-changed-while-reading", f"{directory}/{rel}")
                    stack.append((rel, opened))
                elif stat.S_ISREG(st.st_mode):
                    rows.append((rel, "file", _identity(st)))
                elif not (links_left_out and stat.S_ISLNK(st.st_mode)):
                    raise DirectoryBundleError("tree-unsafe-entry", f"{directory}/{rel}")
        return tuple(sorted(rows, key=lambda x: x[0].encode("utf-8")))
    finally:
        os.close(current_fd)
        os.close(root_fd)


def _tree_digest(rows: Iterable[Tuple[str, str, int]]) -> str:
    ordered = sorted(rows, key=lambda row: row[0].encode("utf-8"))
    return "sha256:" + hashlib.sha256(_canonical([list(row) for row in ordered])).hexdigest()


def _read_payload(cycle_root: Path, rel: str, limit: int, name: str) -> bytes:
    """Bytes of one regular file below the cycle, no link followed; `name` leads the error codes."""
    root_fd = _open_directory_chain(Path(cycle_root))
    try:
        parent_rel, leaf_name = rel.rsplit("/", 1)
        parent_fd = _open_relative_directory(root_fd, parent_rel)
        st = os.stat(leaf_name, dir_fd=parent_fd, follow_symlinks=False)
        if not stat.S_ISREG(st.st_mode):
            raise DirectoryBundleError(name + "-not-regular", rel)
        if st.st_size > limit:
            raise DirectoryBundleError(name + "-size-limit", rel)
        fd = os.open(leaf_name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) |
                     getattr(os, "O_NONBLOCK", 0), dir_fd=parent_fd)
        with os.fdopen(fd, "rb") as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise DirectoryBundleError(name + "-size-limit", rel)
        return data
    except OSError as exc:
        raise DirectoryBundleError(name + "-unreadable", rel, str(exc)) from exc
    finally:
        os.close(root_fd)
        if 'parent_fd' in locals(): os.close(parent_fd)


def verify_coverage(cycle_root: Path, descriptor_path: str, row: Mapping[str, Any]) -> Tuple[str, ...]:
    """The files on disk a sealed bundle covers; raises when tree and descriptor disagree.

    What was bundled is the descriptor's to say: a folder a close would not select today is read all the same,
    as long as it is a real folder (no link on the way to it) with exactly those files.
    A tree deleted after approval passes on its marker instead, and covers the files that were kept."""
    if row.get("media_type") != MEDIA_TYPE:
        raise DirectoryBundleError("bundle-media-type-invalid", descriptor_path)
    data = _read_payload(cycle_root, descriptor_path, MAX_DESCRIPTOR_BYTES, "bundle-descriptor")
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    if len(data) != row.get("byte_size") or digest != row.get("content_digest"):
        raise DirectoryBundleError("bundle-descriptor-revision-mismatch", descriptor_path)
    body = parse_descriptor(data)
    directory = body["directory"]["path"]
    try:
        tree = scan_tree(cycle_root, directory)
        if tree.body != body:
            raise DirectoryBundleError("bundle-tree-mismatch", directory)
        return tuple(f"{directory}/{leaf.path}" for leaf in tree.leaves)
    except DirectoryBundleError:
        marker = marker_naming(cycle_root, directory)
        if marker is None:
            raise
        return verify_retired(cycle_root, read_retired(cycle_root, marker), body)


# ---------------------------------------------------------------- trees deleted in place after approval

def retired_markers(cycle_root: Path) -> Tuple[str, ...]:
    """Locators of the retirement markers of a cycle, whatever they say."""
    try:
        names = os.listdir(Path(cycle_root) / DESCRIPTOR_DIRECTORY)
    except OSError:
        return ()
    return tuple(f"{DESCRIPTOR_DIRECTORY}/{name}" for name in sorted(names) if name.endswith(RETIRED_SUFFIX))


def _marker_body(cycle_root: Path, locator: str) -> Dict[str, Any]:
    data = _read_payload(cycle_root, locator, MAX_RETIRED_BYTES, "retired-marker")
    try:
        body = json.loads(data.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise DirectoryBundleError("retired-marker-invalid", locator, str(exc)) from exc
    if not isinstance(body, dict):
        raise DirectoryBundleError("retired-marker-invalid", locator, "not a JSON object")
    return body


def _directory_in(body: Mapping[str, Any]) -> str | None:
    directory = body.get("directory")
    path = directory.get("path") if isinstance(directory, dict) else None
    return path if isinstance(path, str) else None


def marked_directory(cycle_root: Path, locator: str) -> str | None:
    """The folder a marker names, right or wrong about it; None when it names none that can be read."""
    try:
        return _directory_in(_marker_body(cycle_root, locator))
    except DirectoryBundleError:
        return None


def marker_naming(cycle_root: Path, directory: str) -> str | None:
    """Locator of the marker that names this tree, right or wrong about it; None when there is none."""
    return next((locator for locator in retired_markers(cycle_root)
                 if marked_directory(cycle_root, locator) == directory), None)


def read_retired(cycle_root: Path, locator: str) -> Retired:
    """A marker that agrees with its own file list, or the reason it does not."""
    body = _marker_body(cycle_root, locator)

    def wrong(detail: str) -> DirectoryBundleError:
        return DirectoryBundleError("retired-marker-invalid", locator, detail)

    if body.get("schema") != RETIRED_SCHEMA:
        raise wrong(f"schema is not {RETIRED_SCHEMA}")
    if body.get("digest_algorithm") != ALGORITHM:
        raise wrong(f"digest_algorithm is not {ALGORITHM}")
    directory = _directory_in(body)
    if directory is None or body["directory"].get("kind") != "cycle-relative" or not _in_payload(directory):
        raise wrong("directory is not a folder of the cycle payload")
    try:
        _validate_totals(body)
    except (KeyError, DirectoryBundleError) as exc:
        raise wrong(f"file_count, total_bytes or tree_digest: {exc}") from exc
    listed = body.get("file_list")
    if not isinstance(listed, dict) or not isinstance(listed.get("path"), str) or not isinstance(listed.get("sha256"), str):
        raise wrong("file_list needs path and sha256")
    if not _in_payload(listed["path"]):
        raise wrong("file_list path is not the whole path from the cycle, artifacts/...")
    data = _read_payload(cycle_root, listed["path"], MAX_FILE_LIST_BYTES, "retired-file-list")
    if hashlib.sha256(data).hexdigest() != listed["sha256"].split(":")[-1]:
        raise DirectoryBundleError("retired-file-list-changed", listed["path"], "its SHA-256 is not the marker's")
    files = _listed_files(directory, listed["path"], data)
    if (len(files) != body["file_count"] or sum(size for _digest, size in files.values()) != body["total_bytes"]
            or _tree_digest((path, digest, size) for path, (digest, size) in files.items()) != body["tree_digest"]):
        raise wrong("file_count, total_bytes and tree_digest are not the file list's")
    kept = body.get("kept")
    if not isinstance(kept, list) or not all(isinstance(path, str) for path in kept):
        raise wrong("kept is not a list of paths")
    inner = frozenset(_below(directory, path) for path in kept)
    strangers = sorted(inner - files.keys())
    if strangers:
        raise wrong(f"kept file is not in the file list: {strangers[0]}")
    moved_to = None
    if "moved_to" in body:
        place = body["moved_to"] if isinstance(body["moved_to"], dict) else {}
        if place.get("kind") != RAW_DATA_ROOT or not _below_a_root(place.get("path")):
            raise wrong(f"moved_to is not {{kind: {RAW_DATA_ROOT}, path: a path below that root}}")
        moved_to = {"kind": RAW_DATA_ROOT, "path": place["path"]}
    return Retired(locator, listed["path"], directory, body, files, inner, moved_to)


def _in_payload(path: str) -> bool:
    return path.startswith(("artifacts/", "_internal/")) and artifact_manifest.validate_locator_path(path).ok


def _below_a_root(path: Any) -> bool:
    """A plain path below some root.  Wider than a cycle locator: raw data keeps names like `.claude_reports` and 음원.

    A control character or a line separator is refused: the file list and the history hold one path in one line."""
    return (isinstance(path, str) and not {"", ".", ".."} & set(path.split("/"))
            and not any(ord(char) < 32 or 127 <= ord(char) < 160 or ord(char) in (0x2028, 0x2029)
                        or 0xD800 <= ord(char) <= 0xDFFF for char in path))


def _below(directory: str, path: str) -> str:
    """A listed path as one below the tree; people write it from the cycle as well."""
    return path[len(directory) + 1:] if path.startswith(directory + "/") else path


def _listed_files(directory: str, locator: str, data: bytes) -> Dict[str, Tuple[str, int]]:
    """`path TAB bytes TAB SHA-256` lines; one heading line is allowed."""
    files: Dict[str, Tuple[str, int]] = {}
    try:
        lines = data.decode("utf-8").split("\n")
    except UnicodeError as exc:
        raise DirectoryBundleError("retired-file-list-invalid", locator, str(exc)) from exc
    for number, line in enumerate(lines, 1):
        if not line:
            continue
        cells = line.rstrip("\r").split("\t")
        digest = cells[2].split(":")[-1] if len(cells) == 3 else ""
        if len(cells) == 3 and cells[1].isdecimal() and len(digest) == 64 and not set(digest) - set("0123456789abcdef"):
            path = _below(directory, cells[0])
            if {"", ".", ".."} & set(path.split("/")):      # it would never be found on disk, deleted or not
                raise DirectoryBundleError("retired-file-list-invalid", locator, f"line {number} is not a path below the folder")
            if path in files:
                raise DirectoryBundleError("retired-file-list-invalid", locator, f"line {number}: {path} is listed twice")
            files[path] = ("sha256:" + digest, int(cells[1]))
        elif number > 1:
            raise DirectoryBundleError("retired-file-list-invalid", locator, f"line {number} is not path, bytes, SHA-256")
    return files


def ever_recorded(retired: Retired, document: Mapping[str, Any]) -> bool:
    """Whether a cycle's manifest has, or had, a file the marker calls deleted: the same path with the same bytes.

    A row leaves with its file and its recording event stays, so the answer is the same before and after the
    tree is retired.  Without it, or a descriptor of the same folder, a marker is about nothing sealed there."""
    rows = document.get("artifact_revisions") or []
    if any(retired.deleted(row.get("locator", {}).get("path", "")) == (row.get("content_digest"), row.get("byte_size"))
           for row in rows):
        return True
    for event in document.get("events") or []:
        gone = retired.deleted(event.get("payload", {}).get("locator") or "")
        if gone is not None and gone[0] == event.get("provenance", {}).get("source_digest"):
            return True
    return False


def disagreement(retired: Retired, body: Mapping[str, Any]) -> str | None:
    """The first sealed number a marker has differently from the bundle's descriptor, else None."""
    return next((key for key in ("directory", "file_count", "total_bytes", "tree_digest", "digest_algorithm")
                 if retired.body[key] != body[key]), None)


def verify_retired(cycle_root: Path, retired: Retired, body: Mapping[str, Any]) -> Tuple[str, ...]:
    """The kept files of a tree deleted after approval: the marker is this bundle's, and they are all that is left."""
    key = disagreement(retired, body)
    if key:
        raise DirectoryBundleError("retired-marker-mismatch", retired.locator, f"{key} is not the sealed bundle's")
    left: Dict[str, Tuple[str, int]] = {}
    if _on_disk(cycle_root, retired.directory):
        try:
            left = {leaf.path: (leaf.digest, leaf.size) for leaf in scan_tree(cycle_root, retired.directory).leaves}
        except DirectoryBundleError as exc:
            if exc.code != "tree-empty":
                raise
    for path in sorted(retired.kept | left.keys()):
        full = f"{retired.directory}/{path}"
        if path not in left:
            raise DirectoryBundleError("retired-kept-file-missing", full)
        if path not in retired.kept:
            raise DirectoryBundleError("retired-file-not-in-kept", full, "still there, and the marker does not say so")
        if left[path] != retired.files[path]:
            raise DirectoryBundleError("retired-kept-file-changed", full)
    return tuple(f"{retired.directory}/{path}" for path in sorted(left, key=lambda path: path.encode("utf-8")))


def _on_disk(cycle_root: Path, rel: str) -> os.stat_result | None:
    """`lstat` of a cycle path; None only when it is not there."""
    try:
        return os.lstat(Path(cycle_root) / rel)
    except (FileNotFoundError, NotADirectoryError):
        return None


def retired_places(cycle_root: Path, retired: Retired) -> Dict[str, Tuple[int, ...] | None] | None:
    """The folders left of a deleted tree with their `lstat` identity (None: no folder), hashing nothing.

    None as the whole answer when a file the marker calls deleted is still there: the deletion is not over."""
    first = _on_disk(cycle_root, retired.directory)
    if first is None:
        return {retired.directory: None}
    if not stat.S_ISDIR(first.st_mode):
        return None                     # a link to the data somewhere else is not a deletion
    places: Dict[str, Tuple[int, ...] | None] = {}
    pending = [retired.directory]
    try:
        while pending:
            rel = pending.pop()
            places[rel] = _identity(os.lstat(Path(cycle_root) / rel))
            with os.scandir(Path(cycle_root) / rel) as entries:
                for entry in entries:
                    path = f"{rel}/{entry.name}"
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(path)
                    elif retired.deleted(path) is not None:
                        return None
    except FileNotFoundError:
        return None                     # it is being deleted right now
    return places


def places_hold(cycle_root: Path, places: Mapping[str, Tuple[int, ...] | None]) -> bool:
    """With `lstat` only: are the folders still what `retired_places` saw?"""
    for rel, seen in places.items():
        now = _on_disk(cycle_root, rel)
        if (None if now is None else _identity(now)) != seen:
            return False
    return True


def copy_file_streaming(source: Path, destination: Path, *, expected_digest: str | None = None,
                        expected_size: int | None = None) -> Tuple[str, int]:
    """Copy one regular payload with bounded reads, no-follow leaf open, and fsync."""
    src = Path(source)
    dst = Path(destination)
    parent_fd = None
    fd = None
    try:
        parent_fd = _open_directory_chain(src.parent)
        before_path = os.stat(src.name, dir_fd=parent_fd, follow_symlinks=False)
        if not stat.S_ISREG(before_path.st_mode):
            raise DirectoryBundleError("tree-non-regular", str(src))
        fd = os.open(src.name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) |
                     getattr(os, "O_NONBLOCK", 0), dir_fd=parent_fd)
    except DirectoryBundleError:
        if parent_fd is not None: os.close(parent_fd)
        raise
    except OSError as exc:
        if parent_fd is not None: os.close(parent_fd)
        raise DirectoryBundleError("tree-open-failed", str(src), str(exc)) from exc
    digest = hashlib.sha256()
    size = 0
    try:
        before = os.fstat(fd)
        if _identity(before_path) != _identity(before) or not stat.S_ISREG(before.st_mode):
            raise DirectoryBundleError("output-changed-while-reading", str(src))
        dst.parent.mkdir(parents=True, exist_ok=True)
        out_fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(os.dup(fd), "rb") as rfh, os.fdopen(os.dup(out_fd), "wb") as wfh:
                while True:
                    chunk = rfh.read(CHUNK_BYTES)
                    if not chunk:
                        break
                    digest.update(chunk)
                    size += len(chunk)
                    wfh.write(chunk)
                wfh.flush()
                os.fsync(wfh.fileno())
            after = os.fstat(fd)
        finally:
            os.close(out_fd)
    except BaseException:
        try:
            dst.unlink()
        except OSError:
            pass
        raise
    finally:
        if fd is not None: os.close(fd)
        if parent_fd is not None: os.close(parent_fd)
    try:
        check_parent_fd = _open_directory_chain(src.parent)
        after_path = os.stat(src.name, dir_fd=check_parent_fd, follow_symlinks=False)
        os.close(check_parent_fd)
    except OSError as exc:
        dst.unlink(missing_ok=True)
        raise DirectoryBundleError("output-changed-while-reading", str(src), str(exc)) from exc
    actual = "sha256:" + digest.hexdigest()
    if (_identity(before) != _identity(after) or _identity(after_path) != _identity(after)
            or size != after.st_size or expected_size is not None and size != expected_size
            or expected_digest is not None and actual != expected_digest):
        dst.unlink(missing_ok=True)
        raise DirectoryBundleError("output-changed-while-reading", str(src))
    return actual, size
