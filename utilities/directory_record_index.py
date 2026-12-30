"""Disposable filename indexes for write-once/atomically replaced JSON records.

Directory entries supply names and inodes without one NAS stat/read per record.
The listing and checksum bind a compact key -> filename projection. Selected
records are always read and classified afresh; the projection is never evidence.
A listing that moved on costs only the new and replaced names. An unavailable or
contradicted projection reads every record and opportunistically repairs it.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path

import route_identity


ROUTE_SIDECARS = (".outcome.json", ".gate-release.json")
_CACHE_NAMES = {".route-children-index.json", ".cycle-routes-index.json"}


def route_key(route_id, route_hash):
    return json.dumps([route_id, route_hash], separators=(",", ":"))


def route_keys(name, value):
    if (not isinstance(value, dict) or value.get("continuation_contract_version") != 1
            or Path(name).stem == value.get("source_route_id")
            or not isinstance(value.get("source_route_id"), str)
            or route_identity.route_hash(value) != value.get("route_hash")):
        return []
    return [route_key(value["source_route_id"], value.get("source_route_hash"))]


def cycle_keys(name, value):
    return ([value["route_id"]] if Path(name).suffix == ".json" and isinstance(value, dict)
            and isinstance(value.get("route_id"), str)
            else [])


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=True).encode("utf-8")).hexdigest()


def _listing(directory, ignored):
    try:
        with os.scandir(directory) as entries:
            return {entry.name: entry.inode() for entry in entries
                    if entry.name.endswith(".json") and entry.name not in _CACHE_NAMES
                    and not (ignored and entry.name.endswith(ignored))}
    except FileNotFoundError:
        return {}


def _path(directory, kind):
    return Path(directory) / f".{kind}-index.json"


# {index path: (file generation, body)}: one verified body per index file. The file is only ever
# replaced whole, so its generation names its content; a body is read, never changed.
_LOADED = {}
_LOADED_LIMIT = 16


def _generation(path):
    try:
        info = os.lstat(path)
    except OSError:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _load(path):
    before, key = _generation(path), os.fspath(path)
    held = _LOADED.get(key)
    if held is not None and before is not None and held[0] == before:
        return held[1]
    body = _load_file(path)
    _LOADED.pop(key, None)
    if body is not None and before is not None and _generation(path) == before:
        _LOADED[key] = (before, body)
        while len(_LOADED) > _LOADED_LIMIT:
            _LOADED.pop(next(iter(_LOADED)), None)
    return body


def _load_file(path):
    try:
        if path.is_symlink():
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.get("version") != 1:
            return None
        body = {key: value[key] for key in ("version", "listing", "listing_digest", "groups")}
        if value.get("digest") != _digest(body) or body["listing_digest"] != _digest(body["listing"]):
            return None
        listing, groups = body["listing"], body["groups"]
        if not isinstance(listing, dict) or not isinstance(groups, dict):
            return None
        if any(not isinstance(name, str) or Path(name).name != name
               or not name.endswith(".json") or name in _CACHE_NAMES
               or type(inode) is not int for name, inode in listing.items()):
            return None
        if any(not isinstance(key, str) or not isinstance(names, list)
               or any(not isinstance(name, str) or name not in listing for name in names)
               or names != sorted(set(names)) for key, names in groups.items()):
            return None
        return body
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _save(path, listing, groups):
    """Best effort, atomic, and preserve a foreign symlink at the cache name."""
    temporary = None
    try:
        if path.is_symlink():
            return
        body = {"version": 1, "listing": listing, "listing_digest": _digest(listing), "groups": groups}
        data = json.dumps(dict(body, digest=_digest(body)), ensure_ascii=True, separators=(",", ":")) + "\n"
        fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(data)
        if not path.is_symlink():
            os.replace(temporary, path)
            temporary = None
    except OSError:
        pass
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def _read(directory, keys, listing, held, classify, read_json):
    """Return ``(rows, groups, complete)``, or None when a read contradicts ``held``.

    An entry ``held`` lists under the same name and inode keeps its
    classification unread unless ``keys`` select it.
    """
    if held is not None and held["listing"] == listing:
        unchanged, groups = listing.keys(), dict(held["groups"])
    else:
        unchanged = set() if held is None else {
            name for name, inode in listing.items() if held["listing"].get(name) == inode}
        groups = {}
        for key, members in (held["groups"].items() if unchanged else ()):
            kept = [name for name in members if name in unchanged]
            if kept:
                groups[key] = kept
    selected = {name for key in keys for name in groups.get(key, [])}
    rows, complete = [], True
    for name in sorted((set(listing) - unchanged) | selected):
        value = read_json(directory / name)
        if value is None:
            complete = False
        actual = set(classify(name, value))
        if name in unchanged:
            if actual != {key for key, members in held["groups"].items() if name in members}:
                return None
        else:
            for key in actual:
                groups.setdefault(key, []).append(name)
        if keys & actual:
            rows.append(value)
    return rows, {key: sorted(members) for key, members in groups.items()}, complete


def select(directory, keys, *, kind, classify, read_json, ignored=()):
    """Read records whose current classification intersects ``keys``.

    A concurrent publication invalidates the listing binding. Only new, replaced
    and selected records are read then; a missing, broken or contradicted index
    reads every record. There is no retry loop or obligation on the caller.
    """
    directory = Path(directory)
    keys = set(keys)
    before = _listing(directory, ignored)
    path = _path(directory, kind)
    held = _load(path)
    if held is not None and held["listing"] == before:
        found = _read(directory, keys, before, held, classify, read_json)
        if found is None:
            held = None
        elif _listing(directory, ignored) == before:
            return found[0]
        before = _listing(directory, ignored)
    found = _read(directory, keys, before, held, classify, read_json)
    if found is None:
        before = _listing(directory, ignored)
        found = _read(directory, keys, before, None, classify, read_json)
    rows, groups, complete = found
    if complete and _listing(directory, ignored) == before:
        _save(path, before, groups)
    return rows


def published(path, value, *, kind, classify, ignored=()):
    """Maintain a complete existing index after an ordinary record publication.

    Omit a cold or concurrently changed index; the next lookup rebuilds it.
    No writer reads unrelated record payloads, and a failed update changes no
    publication result.
    """
    try:
        path = Path(path)
        cache = _path(path.parent, kind)
        held = _load(cache)
        if held is None:
            return
        listing = _listing(path.parent, ignored)
        if path.name not in listing or ({name: inode for name, inode in held["listing"].items() if name != path.name}
                                        != {name: inode for name, inode in listing.items() if name != path.name}):
            return
        groups = {key: [name for name in names if name != path.name]
                  for key, names in held["groups"].items()}
        for key in classify(path.name, value):
            groups.setdefault(key, []).append(path.name)
        groups = {key: sorted(set(names)) for key, names in groups.items() if names}
        if _listing(path.parent, ignored) == listing:
            _save(cache, listing, groups)
    except (OSError, ValueError, TypeError):
        pass
