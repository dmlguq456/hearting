#!/usr/bin/env python3
"""Human-readable campaign/cycle locators and their rebuildable path cache.

Stable IDs remain record data. Directory names are display values only; this
module discovers IDs by reading ``campaign.json``/``manifest.json`` (or an open
producer side record), never by parsing a locator name.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import (Any, Callable, Dict, Iterable, Iterator, List, Mapping, Optional,
                     Sequence, Set, Tuple)


INDEX_JSON = "INDEX.json"
INDEX_MD = "INDEX.md"
CYCLE_BINDING = ".cycle.json"
CAMPAIGN_EVENTS_DIR = "campaign.events"
CAMPAIGN_RECORDS_DIR = "records"   # the generated record pages beside `campaign.md`: not a cycle folder
MAX_SLUG_LENGTH = 48

# id -> {title, started, status, campaign, path}, the row shape both the full
# scan and every incremental recompute produce -- sharing this shape (and the
# `scan_campaign` function that fills it) is what makes the two byte-identical
# by construction rather than by convention.
Rows = Dict[str, Dict[str, str]]
_NON_SLUG = re.compile(r"[^a-z0-9]+")
_DATE_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}")
_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
_CAMPAIGN_ID = re.compile(r"^camp_[0-9a-f]{32}$")
_CYCLE_ID = re.compile(r"^cyc_[0-9a-f]{32}$")
_RFC3339 = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_BINDING_REQUIRED = frozenset({"schema_version", "kind", "campaign_id", "cycle_id"})
# `started_on` is display data (D-88: the date prefix shows `cycle.started_on`);
# the binding carries the full timestamp so same-day cycles stay orderable
# from the folder alone. Bindings written before it existed omit it. A cycle
# whose work predates the producer (W7G resplit, W7H residue) knows only the
# work's date, so a date-only value is allowed and means exactly that.
_BINDING_OPTIONAL = frozenset({"started_on"})


def _exact_cycle_manifest_path(root: Path, campaign: Path, cycle: Path) -> Optional[Path]:
    """`<cycle>/manifest.json` when it is the exact, regular control record, else None."""
    import artifact_manifest

    path = Path(cycle) / "manifest.json"
    try:
        observed = os.lstat(path)
        if stat.S_ISLNK(observed.st_mode) or not stat.S_ISREG(observed.st_mode):
            return None
        campaign_rel = Path(campaign).relative_to(root).as_posix()
        cycle_rel = Path(cycle).relative_to(root).as_posix()
        path_rel = path.relative_to(root).as_posix()
    except (OSError, ValueError):
        return None
    result = artifact_manifest.classify_artifact_path(
        str(root), campaign_rel, cycle_rel, "control", path_rel, "regular",
    )
    return path if result.allowed else None


def _exact_cycle_manifest(root: Path, campaign: Path, cycle: Path) -> Optional[Dict[str, Any]]:
    """Read only the exact, regular `<cycle>/manifest.json` control record."""
    path = _exact_cycle_manifest_path(root, campaign, cycle)
    return _read_json(path) if path is not None else None


class NotRegularFile(Exception):
    """`read_sealed_head` was pointed at an unsupported file kind or size."""


class _HeadDigest:
    def __init__(self, limit: Optional[int]) -> None:
        self.hasher = hashlib.sha256()
        self.size = 0
        self.limit = limit

    def update(self, data: bytes) -> None:
        self.size += len(data)
        if self.limit is not None and self.size > self.limit:
            raise NotRegularFile("manifest exceeds the read limit")
        self.hasher.update(data)


def read_sealed_head(path: Path, names: Sequence[str] = (), *,
                     limit: Optional[int] = None) -> Tuple[Optional[str], Optional[Dict[str, Any]], int]:
    """`(digest, fields, size)` of a regular file read once (never followed through a link).

    `digest` is `sha256:<hex>` of the bytes, or None when the file changed while it was read.  `fields` are the
    named top-level values of the document (see `artifact_manifest.top_fields`): a file of at most
    `TOP_FIELDS_PARSE_LIMIT` bytes is read whole and parsed, a larger one is read a chunk at a time and only the
    wanted values are parsed, so no more than the limit and the wanted values are in memory, however large the file
    is.  With no names `fields` is None and the file is only hashed.  The fields are only as trustworthy as the
    bytes: a caller that has not already shown the digest is the recorded one must be ready for a file that is not
    what it looks like. For a compressed copy the size, optional limit and digest all refer to the document bytes."""
    import artifact_manifest
    import artifact_manifest_copies

    path = Path(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stored:
        before = os.fstat(stored.fileno())
        packed = artifact_manifest_copies.is_packed(path)
        if not stat.S_ISREG(before.st_mode) or (not packed and limit is not None and before.st_size > limit):
            raise NotRegularFile(str(path))
        digest = _HeadDigest(limit)
        fields = None
        parse_limit = artifact_manifest.TOP_FIELDS_PARSE_LIMIT
        with artifact_manifest_copies.open_document(path, stored) as stream:
            whole = names and (packed or before.st_size <= parse_limit)
            if whole:
                probe = parse_limit if packed else before.st_size
                probe = probe if limit is None else min(probe, limit)
                data = stream.read(probe + 1)
                if limit is not None and len(data) > limit:
                    raise NotRegularFile(str(path))
                if len(data) > probe:
                    whole = False
                    stream.seek(0)
                else:
                    digest.update(data)
                    fields = artifact_manifest.top_fields(data, names)
            if names and not whole:
                fields = artifact_manifest.scan_top_fields(stream, names, hasher=digest)
            for chunk in iter(lambda: stream.read(1 << 20), b""):
                digest.update(chunk)
        after = os.fstat(stored.fileno())
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
        return None, None, after.st_size
    return "sha256:" + digest.hasher.hexdigest(), fields, digest.size


def started_on_is_valid(value: Any) -> bool:
    return isinstance(value, str) and (_RFC3339.fullmatch(value) is not None
                                       or _DATE_ONLY.fullmatch(value) is not None)


# Kept back from a start's time: the lock wait between it and the reads it stands for, and the clocks of the
# hosts and the file server.
START_MARGIN_S = 3600.0


def time_before_start(started_on: Any) -> float:
    """A file time (seconds) surely before this start, or 0 when it proves none: a start with no time of day,
    one on no calendar date, or one ahead of this host's clock."""
    if not isinstance(started_on, str) or _RFC3339.fullmatch(started_on) is None:
        return 0.0
    try:
        started = datetime.fromisoformat(started_on.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0
    return started - START_MARGIN_S if started <= time.time() else 0.0


def display_started_on(record: Optional[Mapping[str, Any]],
                       manifest: Optional[Mapping[str, Any]] = None) -> Optional[str]:
    """The start a reader wants: the work's date for a resplit cycle (D-79
    ``resplit_started_on``, which is also what the folder name shows), else the
    record's own ``started_on``, else the sealed manifest's. Same order as
    ``artifact_relayout._cycle_date``; never a path date or an mtime."""
    record = record or {}
    # A time recovered from the pre-migration backup (original file mtimes,
    # `cycle-time-recovery`) is the best evidence there is; it comes first.
    if started_on_is_valid(record.get("recovered_started_on")):
        return record["recovered_started_on"]
    cycle = (manifest or {}).get("cycle") if isinstance(manifest, Mapping) else None
    # A W7G/W7H cycle whose date came from a folder name, an mtime or its
    # origin cycle stores that date as midnight; the clock is a placeholder,
    # so the reader gets the date alone rather than a time nobody recorded.
    date_derived = bool(record.get("derived_from_cycle_id") or record.get("started_on_source"))
    for candidate in (record.get("resplit_started_on"), record.get("started_on"),
                      cycle.get("started_on") if isinstance(cycle, Mapping) else None):
        if started_on_is_valid(candidate):
            if date_derived and candidate.endswith("T00:00:00Z"):
                return candidate[:10]
            return candidate
    return None


class LocatorError(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code if not detail else f"{code}: {detail}")
        self.code = code
        self.detail = detail


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    return value if isinstance(value, dict) else None


def slugify(value: str, *, fallback: Optional[str] = None) -> Tuple[str, bool]:
    """Return the D-88 ASCII slug and whether its 48-character cap truncated it."""

    raw = _NON_SLUG.sub("-", str(value).lower()).strip("-")
    if not raw:
        if fallback is None:
            raise LocatorError("slug-empty")
        raw = _NON_SLUG.sub("-", str(fallback).lower()).strip("-") or "unnamed"
    truncated = len(raw) > MAX_SLUG_LENGTH
    return raw[:MAX_SLUG_LENGTH].rstrip("-"), truncated


def date_part(timestamp: str) -> str:
    match = _DATE_PREFIX.match(str(timestamp))
    if match is None:
        raise LocatorError("locator-date-invalid", str(timestamp))
    return match.group(0)


def strip_leading_date(slug: str) -> str:
    """Drop a date a freshly named slug carries, since the locator adds one.

    Otherwise the name may contain duplicate or conflicting dates, making its
    displayed date disagree with its sort order.

    Only route compilation calls this -- the one place a new slug is named.
    A migration locator legitimately
    carries two dates -- the locator date is when the content moved and the
    slug date is when the content was made (``core/CORE.md`` W7H relocation
    table, e.g. ``2026-09-05_2026-08-24-artifact-knowledge-index-w7/``) --
    so ``locator_base`` stays neutral and relayout/residue/resplit keep both.
    A slug that is nothing but a date keeps its own text.
    """

    remainder = _DATE_PREFIX.sub("", str(slug), count=1).lstrip("-_ ")
    return remainder or str(slug)


def locator_base(timestamp: str, slug: str) -> str:
    normalized, _truncated = slugify(slug)
    return f"{date_part(timestamp)}_{normalized}"


def validate_component(value: Any) -> str:
    """Validate one persisted display locator before using it in a join."""

    if (
        not isinstance(value, str)
        or value in {"", ".", ".."}
        or _SAFE_COMPONENT.fullmatch(value) is None
    ):
        raise LocatorError("locator-invalid-component", str(value))
    return value


def safe_child(root: Path, parent: Path, component: Any) -> Path:
    """Join one record locator and reject path or existing-symlink escape."""

    root_resolved = Path(root).resolve(strict=False)
    candidate = Path(parent) / validate_component(component)
    try:
        candidate.resolve(strict=False).relative_to(root_resolved)
    except (OSError, RuntimeError, ValueError) as exc:
        raise LocatorError("locator-outside-artifact-root", str(candidate)) from exc
    return candidate


def allocate_locator(parent: Path, timestamp: str, slug: str) -> Tuple[str, str]:
    """Choose the smallest unused suffix once: ``""``, ``-2``, ``-3`` ..."""

    base = locator_base(timestamp, slug)
    suffix = ""
    ordinal = 1
    while True:
        candidate = Path(parent) / f"{base}{suffix}"
        try:
            candidate.lstat()
            occupied = True
        except FileNotFoundError:
            occupied = False
        if not occupied:
            break
        ordinal += 1
        suffix = f"-{ordinal}"
    return f"{base}{suffix}", suffix


def campaigns_dir(root: Path) -> Path:
    return Path(root) / "campaigns"


def _read_many(read: Callable[[Any], Any], items: Iterable[Any]) -> List[Any]:
    """The producer store's reader of many small files: several at a time, answers in order."""
    import artifact_producer_store
    return artifact_producer_store._read_many(read, items)


def _answer(read: Callable[..., Any], *arguments: Any) -> Tuple[Any, Optional[Exception]]:
    """What a read gave or raised: read together with others, its refusal is raised at its own turn."""
    try:
        return read(*arguments), None
    except Exception as exc:  # noqa: BLE001 - raised by the caller, in order
        return None, exc


def iter_campaign_dirs(root: Path) -> Iterator[Path]:
    import artifact_manifest

    base = campaigns_dir(root)
    if not base.is_dir() or base.is_symlink():
        return

    def holds_a_campaign(entry: Path) -> bool:
        if entry.is_symlink() or not entry.is_dir():
            return False
        record_path = entry / "campaign.json"
        try:
            mode = os.lstat(record_path).st_mode
        except OSError:
            mode = 0
        record_control = (stat.S_ISREG(mode) and not stat.S_ISLNK(mode)
                          and artifact_manifest.classify_artifact_path(
                              str(root), entry.relative_to(root).as_posix(), None,
                              "control", record_path.relative_to(root).as_posix(), "regular",
                          ).allowed)
        return record_control or _campaign_from_manifests(entry) is not None

    # Each folder waits for the file server a few times; hundreds of them are looked at together.
    entries = sorted((entry for entry in base.iterdir() if not entry.name.startswith(".")), key=lambda p: p.name)
    for entry, (held, refused) in zip(entries, _read_many(partial(_answer, holds_a_campaign), entries)):
        if refused is not None:
            raise refused
        if held:
            yield entry


# A folder as the index scan reads it (`_folder_place`), and the places one scan read:
# each opened folder -> (the same read again, what it returned). A place that was only
# looked for (`artifact_request.has_execution_folder`) answers with a bool.
Place = Tuple[Any, ...]
Places = Dict[Path, Tuple[Callable[[], Any], Any]]
# id -> its cycle record: `read_cycle_record`, or one scan's memory of what it already read.
RecordOf = Callable[[str], Optional[Dict[str, Any]]]
_NOT_CYCLE_DIRS = frozenset({"cycles", "journals", CAMPAIGN_EVENTS_DIR, CAMPAIGN_RECORDS_DIR})


def _cycle_dir_name(name: str) -> bool:
    return name not in _NOT_CYCLE_DIRS


def _any_name(_name: str) -> bool:
    return True


def _listing(path: Path) -> List[Tuple[Path, int]]:
    """The children ``path.iterdir()`` lists, each with the inode the same listing gives."""
    with os.scandir(path) as entries:
        return [(path / entry.name, entry.inode()) for entry in entries]


def _folder_place(path: Path, wanted: Callable[[str], Any]) -> Place:
    """One folder the index scan opens, judged by the walk's own calls in their
    order: ``is_dir()`` (which follows a link, so a link whose target cannot be
    reached raises as it always has) before ``is_symlink()``, for the folder and
    for each listed non-hidden name ``wanted`` keeps. ``("dir", ((name, inode),
    ...))`` holds the sub-folders the walk takes; ``("absent",)`` / ``("link",)``
    walk nothing. A begin's reuse check calls this same read again
    (`_seen_place`), so both judge a folder alike and raise alike."""

    if not path.is_dir():
        return ("absent",)
    if path.is_symlink():
        return ("link",)
    return ("dir", tuple(sorted((child.name, inode) for child, inode in _listing(path)
                                if not child.name.startswith(".") and wanted(child.name)
                                and child.is_dir() and not child.is_symlink())))


def _seen_place(seen: Optional[Places], path: Path, read: Callable[[], Any]) -> Any:
    place = read()
    if seen is not None:
        seen[path] = (read, place)
    return place


def iter_cycle_dirs(campaign: Path, *, skip_without_executions: bool = False,
                    _seen: Optional[Places] = None) -> Iterator[Tuple[Path, str]]:
    """Yield new direct children and legacy ``cycles/*`` children.

    ``_seen`` (in process only) receives every folder this walk opens -- the
    campaign, ``cycles`` and each request's execution folder -- with the read
    that judged it, so a begin can read the same places alike again.

    ``skip_without_executions`` leaves a folder with no execution folder
    unopened instead of reading its marker and record to learn it holds no
    member; the paths yielded are the same, only a damaged marker there is not
    refused. With ``_seen`` that absence is a place too: an execution folder
    that appears before the begin looks again is seen then."""

    campaign = Path(campaign)
    direct = _seen_place(_seen, campaign, partial(_folder_place, campaign, _cycle_dir_name))
    if direct[0] != "dir":
        return
    rows = [(campaign / name, "readable") for name, _inode in direct[1]]
    legacy = _seen_place(_seen, campaign / "cycles", partial(_folder_place, campaign / "cycles", _any_name))
    if legacy[0] == "dir":
        rows += [(campaign / "cycles" / name, "legacy-id") for name, _inode in legacy[1]]
    rows.sort(key=lambda item: item[0].as_posix())
    import artifact_request
    # One look per folder waits for the file server once per folder; they are taken together.
    looks = iter(_read_many(artifact_request.has_execution_folder, [path for path, _layout in rows])
                 if skip_without_executions else ())
    for row in rows:
        yield row
        if skip_without_executions:
            found = next(looks)
            if _seen is not None:
                _seen[row[0] / Path(*artifact_request.EXECUTIONS)] = (
                    partial(artifact_request.has_execution_folder, row[0]), found)
            if not found:
                continue
        for member in artifact_request.members(campaign.parent.parent, row[0], _seen=_seen):
            yield member, "request-execution"


def _cycle_record_path(root: Path, cycle_id: str) -> Path:
    if not isinstance(cycle_id, str) or _CYCLE_ID.fullmatch(cycle_id) is None:
        raise LocatorError("locator-cycle-id-invalid", str(cycle_id))
    parent = Path(root) / ".runtime" / "artifact-producer" / "v1" / "cycles"
    return safe_child(root, parent, f"{cycle_id}.json")


def read_cycle_record(root: Path, cycle_id: str) -> Optional[Dict[str, Any]]:
    try:
        return _read_json(_cycle_record_path(root, cycle_id))
    except LocatorError:
        return None


def _manifest_cycle_id(root: Path, campaign: Path, path: Path,
                       binding: Optional[Mapping[str, Any]] = None,
                       record_of: Optional[RecordOf] = None) -> Optional[str]:
    manifest_path = _exact_cycle_manifest_path(root, campaign, path)
    if manifest_path is None:
        return None
    value: Any = None
    head = _sealed_cycle_head(root, binding, manifest_path, record_of)
    if head is not None:
        value = head.get("cycle_id")
    else:
        manifest = _read_json(manifest_path)
        cycle = manifest.get("cycle") if manifest else None
        value = cycle.get("cycle_id") if isinstance(cycle, dict) else None
    if value is None:
        return None
    if not isinstance(value, str) or _CYCLE_ID.fullmatch(value) is None:
        raise LocatorError("locator-cycle-id-invalid", str(value))
    return value


def _sealed_cycle_head(root: Path, binding: Optional[Mapping[str, Any]], manifest_path: Path,
                       record_of: Optional[RecordOf] = None) -> Optional[Dict[str, Any]]:
    """The manifest's `cycle` value read as a stream, when the bytes are the ones the folder's record sealed
    (their digest is the record's `manifest_digest`), else None and the caller reads the document: a big sealed
    manifest costs a hash here, not a parse.  A manifest small enough to parse whole (`TOP_FIELDS_PARSE_LIMIT`) is
    not read here at all: the caller reads the document as it always did, which costs less than the record and the
    hash this would ask for, and a root of thousands of small cycles is scanned as fast as before."""
    try:
        import artifact_manifest
        if os.lstat(manifest_path).st_size <= artifact_manifest.TOP_FIELDS_PARSE_LIMIT:
            return None
        record = (record_of or partial(read_cycle_record, root))(binding["cycle_id"]) if binding else None
        recorded = record.get("manifest_digest") if record else None
        if not isinstance(recorded, str):
            return None
        digest, fields, _size = read_sealed_head(manifest_path, ("cycle",))
    except (OSError, NotRegularFile, ValueError, KeyError, LocatorError):
        return None
    if digest != recorded or not fields or not isinstance(fields.get("cycle"), dict):
        return None
    return fields["cycle"]


def cycle_binding_bytes(campaign_id: str, cycle_id: str, *, started_on: Optional[str] = None) -> bytes:
    if _CAMPAIGN_ID.fullmatch(str(campaign_id)) is None:
        raise LocatorError("locator-campaign-id-invalid", str(campaign_id))
    if _CYCLE_ID.fullmatch(str(cycle_id)) is None:
        raise LocatorError("locator-cycle-id-invalid", str(cycle_id))
    payload: Dict[str, Any] = {
        "schema_version": 1,
        "kind": "artifact-cycle-binding",
        "campaign_id": campaign_id,
        "cycle_id": cycle_id,
    }
    if started_on is not None:
        if not started_on_is_valid(started_on):
            raise LocatorError("locator-cycle-started-on-invalid", str(started_on))
        payload["started_on"] = started_on
    return (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def read_cycle_binding(path: Path) -> Optional[Dict[str, Any]]:
    marker = Path(path) / CYCLE_BINDING
    if not marker.exists() and not marker.is_symlink():
        return None
    binding = _read_json(marker)
    if (binding is None or not _BINDING_REQUIRED <= set(binding)
            or set(binding) - _BINDING_REQUIRED - _BINDING_OPTIONAL):
        raise LocatorError("locator-cycle-binding-invalid", marker.as_posix())
    if binding.get("schema_version") != 1 or binding.get("kind") != "artifact-cycle-binding":
        raise LocatorError("locator-cycle-binding-invalid", marker.as_posix())
    if "started_on" in binding and not started_on_is_valid(binding["started_on"]):
        raise LocatorError("locator-cycle-binding-invalid", marker.as_posix())
    if _CAMPAIGN_ID.fullmatch(str(binding.get("campaign_id"))) is None:
        raise LocatorError("locator-campaign-id-invalid", str(binding.get("campaign_id")))
    if _CYCLE_ID.fullmatch(str(binding.get("cycle_id"))) is None:
        raise LocatorError("locator-cycle-id-invalid", str(binding.get("cycle_id")))
    return binding


def _campaign_from_manifests(path: Path) -> Optional[Dict[str, Any]]:
    """Recover a campaign record view for legacy admission-only folders.

    Historical ``artifact_admission`` transactions published sealed manifests
    without a mutable campaign.json. Those folders remain readable; their IDs
    come from manifest records, never directory names.
    """

    campaign_rows = []
    cycle_ids = []
    for cycle_path, _layout in iter_cycle_dirs(path):
        manifest = _exact_cycle_manifest(path.parent.parent, path, cycle_path)
        campaign = manifest.get("campaign") if manifest else None
        cycle = manifest.get("cycle") if manifest else None
        campaign_id = campaign.get("campaign_id") if isinstance(campaign, dict) else None
        cycle_id = cycle.get("cycle_id") if isinstance(cycle, dict) else None
        if campaign_id is not None and (
            not isinstance(campaign_id, str) or _CAMPAIGN_ID.fullmatch(campaign_id) is None
        ):
            raise LocatorError("locator-campaign-id-invalid", str(campaign_id))
        if not isinstance(campaign_id, str):
            continue
        campaign_rows.append(dict(campaign))
        if cycle_id is not None and (
            not isinstance(cycle_id, str) or _CYCLE_ID.fullmatch(cycle_id) is None
        ):
            raise LocatorError("locator-cycle-id-invalid", str(cycle_id))
        if isinstance(cycle_id, str):
            cycle_ids.append(cycle_id)
    if not campaign_rows:
        return None
    identifiers = {row["campaign_id"] for row in campaign_rows}
    if len(identifiers) != 1:
        raise LocatorError("locator-campaign-id-conflict", path.as_posix())
    result = campaign_rows[0]
    result["cycles"] = sorted(set(cycle_ids))
    return result


def _cycle_id_for_open_dir(campaign: Mapping[str, Any], path: Path, layout: str,
                           record_of: RecordOf) -> Optional[str]:
    campaign_id = campaign.get("campaign_id")
    cycle_ids = campaign.get("cycles", []) if isinstance(campaign.get("cycles"), list) else []
    for cycle_id in cycle_ids:
        if not isinstance(cycle_id, str):
            continue
        record = record_of(cycle_id)
        if not record or record.get("campaign_id") != campaign_id:
            continue
        if layout == "readable" and record.get("locator") == path.name:
            return cycle_id
        # Compatibility only: old directories were created with the recorded
        # ID as their locator. The ID comes from records, never from the path.
        if layout == "legacy-id" and path.name == cycle_id:
            return cycle_id
    return None


def _campaign_view(root: Path, campaign_path: Path) -> Optional[Dict[str, Any]]:
    """Fold ``campaign.json`` (or recover a manifest-only view) into one dict.

    Returns ``None`` when the directory carries no usable campaign record.
    A present campaign record owns the containing folder; a cycle moved into
    it may still name its earlier campaign in the historical manifest.
    """

    campaign = _read_json(campaign_path / "campaign.json")
    if campaign is not None:
        from artifact_campaign import CampaignError, fold_campaign
        try:
            campaign = fold_campaign(root, campaign_path / "campaign.json", campaign)
        except CampaignError as exc:
            raise LocatorError(exc.code, exc.detail) from exc
    if campaign is None:
        campaign = _campaign_from_manifests(campaign_path)
    if campaign is None:
        return None
    campaign_id = campaign.get("campaign_id")
    if not isinstance(campaign_id, str) or _CAMPAIGN_ID.fullmatch(campaign_id) is None:
        return None
    return campaign


def _cycle_entry_id(root: Path, campaign: Mapping[str, Any], campaign_id: str,
                     cycle_path: Path, layout: str,
                     record_of: Optional[RecordOf] = None) -> Optional[str]:
    """The verified id for one cycle directory, or ``None`` if unresolved.

    Binding and manifest agree on the cycle ID. Campaign membership follows
    the containing folder, including before a hand move is reconciled.
    ``record_of`` is a scan's memory of the records it read (`scan_campaign`).
    """

    record_of = record_of or partial(read_cycle_record, root)
    binding = read_cycle_binding(cycle_path) if layout in {"readable", "request-execution"} else None
    # An ordinary cross-campaign rename leaves the old campaign in the
    # binding/manifest until the runtime observes it. The containing campaign
    # is the current location; the stable cycle ID still has to agree.
    campaign_path = (cycle_path.parents[3] if layout == "request-execution" else
                     cycle_path.parent.parent if cycle_path.parent.name == "cycles" else cycle_path.parent)
    cycle_id = _manifest_cycle_id(root, campaign_path, cycle_path, binding, record_of)
    if binding is not None and binding.get("campaign_id") != campaign_id:
        record = record_of(binding["cycle_id"]) or {}
        manifest = _exact_cycle_manifest(root, campaign_path, cycle_path) or {}
        old_campaign = (manifest.get("campaign") or {}).get("campaign_id")
        if binding["campaign_id"] not in (record.get("campaign_id"), old_campaign):
            raise LocatorError("locator-cycle-binding-campaign-mismatch", cycle_path.as_posix())
    if cycle_id is not None and binding is not None and binding.get("cycle_id") != cycle_id:
        raise LocatorError("locator-cycle-binding-id-mismatch", cycle_path.as_posix())
    if cycle_id is None and binding is not None:
        bound_id = binding["cycle_id"]
        bound_record = record_of(bound_id)
        if bound_record is None:
            raise LocatorError("locator-cycle-binding-unverified", cycle_path.as_posix())
        cycle_id = bound_id
    if cycle_id is None:
        cycle_id = _cycle_id_for_open_dir(campaign, cycle_path, layout, record_of)
    return cycle_id


def _row_adder(root: Path, rows: Rows, campaign_id: str) -> Callable[..., None]:
    """The one row writer `scan_campaign` and its reuse (`_rows_after_own_cycle`) share."""

    def add(identifier: str, path: Path, *, title: str, started: str, status: str) -> None:
        rel = path.resolve().relative_to(root).as_posix()
        previous = rows.get(identifier)
        if previous is not None and previous["path"] != rel:
            raise LocatorError("locator-index-duplicate-id", identifier)
        rows[identifier] = {
            "title": title,
            "started": started,
            "status": status,
            "campaign": campaign_id,
            "path": rel,
        }

    return add


def _campaign_title(campaign: Mapping[str, Any]) -> str:
    return str(campaign.get("title") or campaign.get("slug") or "unnamed")


def _add_campaign_row(add: Callable[..., None], campaign: Mapping[str, Any], campaign_path: Path) -> None:
    add(
        campaign["campaign_id"],
        campaign_path,
        title=_campaign_title(campaign),
        started=str(campaign.get("created_on") or ""),
        status=str(campaign.get("state") or "unknown"),
    )


def _add_cycle_row(root: Path, add: Callable[..., None], campaign_path: Path, cycle_id: str,
                   cycle_path: Path, campaign_title: str, record_of: Optional[RecordOf] = None) -> None:
    record = (record_of or partial(read_cycle_record, root))(cycle_id) or {}
    add(
        cycle_id,
        cycle_path,
        title=str(record.get("title") or record.get("slug") or campaign_title),
        started=display_started_on(record) or "",
        status=str(record.get("state") or ("sealed" if _manifest_cycle_id(root, campaign_path, cycle_path) else "open")),
    )


def _settle_campaign_start(rows: Rows, campaign_id: str) -> None:
    # A campaign begins with its first cycle. A producer-born campaign's
    # `created_on` already is that; a W7G resplit campaign's is the resplit
    # run, so the earliest cycle start (possibly recovered) is shown instead.
    cycle_starts = [row["started"] for key, row in rows.items() if key != campaign_id and row.get("started")]
    if cycle_starts and rows[campaign_id]["started"] and min(cycle_starts) < rows[campaign_id]["started"]:
        rows[campaign_id]["started"] = min(cycle_starts)


# (inode, size, mtime_ns) of a cycle record file, or None when there is none.
Stamp = Optional[Tuple[int, int, int]]


def _record_stamp(root: Path, cycle_id: str, *, before: Optional[float] = None) -> Stamp:
    """``before``: also None when the record changed at that time or later."""
    try:
        info = os.lstat(os.path.join(str(root), ".runtime", "artifact-producer", "v1", "cycles", f"{cycle_id}.json"))
    except (OSError, ValueError):
        return None
    if before is not None and info.st_ctime >= before:
        return None
    return (info.st_ino, info.st_size, info.st_mtime_ns)


def rows_read_at(rows: Rows) -> Dict[str, float]:
    """campaign id -> a file time by which its published rows were read from disk.

    A start reads its whole campaign and publishes those rows with its own cycle among them, so a campaign's
    latest start is a time all of its rows were read; a later update reads again what changed since.  A file
    changed after that time (`st_ctime`, which no writer sets) may say something else than its row."""
    read_at: Dict[str, float] = {}
    for identifier, row in rows.items():
        if _CYCLE_ID.fullmatch(identifier) is not None:
            read_at[row["campaign"]] = max(read_at.get(row["campaign"], 0.0), time_before_start(row["started"]))
    return read_at


def _standing_rows(root: Path, campaign: Mapping[str, Any], published: Rows, stamps: Dict[str, Stamp]) -> Dict[str, str]:
    """path -> cycle id of this campaign's ``published`` rows a scan would write again: nothing they are read
    from -- the folder, its `.cycle.json` and manifest, the record -- changed since they were read."""
    campaign_id = campaign["campaign_id"]
    if (published.get(campaign_id) or {}).get("title") != _campaign_title(campaign):
        return {}   # a cycle with no title of its own shows the campaign's
    before = rows_read_at(published).get(campaign_id, 0.0)
    standing: Dict[str, str] = {}
    for identifier, row in published.items():
        stamp = _record_stamp(root, identifier, before=before) if identifier != campaign_id else None
        folder = os.path.join(str(root), row["path"])
        try:
            if stamp is None or os.lstat(folder).st_ctime >= before:
                continue
            for name in (CYCLE_BINDING, "manifest.json"):
                try:
                    info = os.lstat(os.path.join(folder, name))
                except FileNotFoundError:
                    continue   # taking one away changes the folder
                if not stat.S_ISREG(info.st_mode) or info.st_ctime >= before:
                    break
            else:
                standing[row["path"]] = identifier
                stamps[identifier] = stamp
        except OSError:
            continue
    return standing


@dataclass
class _ScanReads:
    """What one `scan_campaign` read (in process only): its campaign view and the
    folders it opened (`iter_cycle_dirs`' ``_seen``).  With ``stamps`` set, each
    record it read is stamped (`_record_stamp`) just before the read.  ``published``
    (with ``stamps``) lets it keep this campaign's published rows that still stand."""
    view: Optional[Dict[str, Any]] = None
    places: Places = field(default_factory=dict)
    stamps: Optional[Dict[str, Stamp]] = None
    published: Rows = field(default_factory=dict)


def scan_campaign(root: Path, campaign_path: Path, *,
                  _reads: Optional[_ScanReads] = None) -> Optional[Rows]:
    """Row computation for exactly one campaign directory.

    This is the loop body a full `scan_index` merges over every campaign, and
    the same function an incremental update calls for just the touched or
    drifted ones. Sharing it is the whole equivalence proof: full and
    incremental output cannot diverge in row *content* because both compute a
    campaign's rows the same way; they can only diverge in which campaigns get
    recomputed, and `_merge_rows` treats every recomputed campaign identically
    regardless of who called it.

    ``_reads`` (in process only) receives the campaign view and the folders
    this scan read, so a precheck can hand its scan to the same caller's update.
    """

    root = Path(root).resolve()
    campaign = _campaign_view(root, campaign_path)
    if _reads is not None:
        _reads.view = campaign
    if campaign is None:
        return None
    campaign_id = campaign["campaign_id"]
    rows: Rows = {}
    add = _row_adder(root, rows, campaign_id)
    campaign_title = _campaign_title(campaign)
    _add_campaign_row(add, campaign, campaign_path)
    unresolved = []
    assigned_ids = set()
    records: Dict[str, Dict[str, Any]] = {}

    def record_of(cycle_id: str) -> Optional[Dict[str, Any]]:
        """Each record is opened once a scan: a folder with no identity file is matched against all of them.
        One that was not there is looked for again, as it always was."""
        if cycle_id not in records:
            if _reads is not None and _reads.stamps is not None:
                _reads.stamps.setdefault(cycle_id, _record_stamp(root, cycle_id))
            record = read_cycle_record(root, cycle_id)
            if record is None:
                return None
            records[cycle_id] = record
        return records[cycle_id]

    standing = _standing_rows(root, campaign, _reads.published, _reads.stamps) if _reads and _reads.published else {}
    others = campaign
    if standing:   # a folder with no identity file is matched against the records of the other cycles
        held = set(standing.values())
        others = dict(campaign, cycles=[item for item in campaign.get("cycles") or [] if item not in held])
    # On a network share each folder below costs a few round trips and a campaign holds hundreds of
    # folders: they are read several at a time, then judged one by one in the order listed.
    folders: List[Tuple[Path, str]] = []
    _none, stopped = _answer(folders.extend, iter_cycle_dirs(
        campaign_path, skip_without_executions=True, _seen=_reads.places if _reads is not None else None))
    listed = others.get("cycles") if isinstance(others.get("cycles"), list) else []
    _read_many(partial(_answer, record_of), [item for item in listed if isinstance(item, str)])
    held_ids = [standing.get(path.relative_to(root).as_posix()) if standing else None for path, _layout in folders]
    looks = iter(_read_many(
        lambda row: _answer(_cycle_entry_id, root, others, campaign_id, *row, record_of),
        [row for row, held_id in zip(folders, held_ids) if held_id is None]))
    for (cycle_path, layout), cycle_id in zip(folders, held_ids):
        if cycle_id is not None:
            row = _reads.published[cycle_id]
            if rows.setdefault(cycle_id, dict(row))["path"] != row["path"]:
                raise LocatorError("locator-index-duplicate-id", cycle_id)
            assigned_ids.add(cycle_id)
            continue
        cycle_id, refused = next(looks)
        if refused is not None:
            raise refused
        if cycle_id is None:
            if layout == "readable" and (cycle_path / "artifacts").is_dir():
                unresolved.append(cycle_path)
            continue
        assigned_ids.add(cycle_id)
        _add_cycle_row(root, add, campaign_path, cycle_id, cycle_path, campaign_title, record_of)
    if stopped is not None:
        raise stopped
    # A manual rename changes only the display locator. For an open cycle
    # there is no manifest yet, so bind the sole remaining record to the
    # sole remaining direct cycle directory. Ambiguity stays unresolved;
    # a path name is never used as an ID seed or guessed among peers.
    remaining_records = []
    cycle_ids = campaign.get("cycles", []) if isinstance(campaign.get("cycles"), list) else []
    for cycle_id in cycle_ids:
        if not isinstance(cycle_id, str) or cycle_id in assigned_ids:
            continue
        record = record_of(cycle_id)
        if (
            record
            and record.get("campaign_id") == campaign_id
            and record.get("state") == "open"
        ):
            remaining_records.append((cycle_id, record))
    if len(unresolved) == 1 and len(remaining_records) == 1:
        cycle_path = unresolved[0]
        cycle_id, record = remaining_records[0]
        add(
            cycle_id,
            cycle_path,
            title=str(record.get("title") or record.get("slug") or campaign_title),
            started=display_started_on(record) or "",
            status="open",
        )
    _settle_campaign_start(rows, campaign_id)
    return rows


IndexBytes = Tuple[Optional[bytes], Optional[bytes]]   # the published (`INDEX.json`, `INDEX.md`)


@dataclass(frozen=True)
class _PlanScans:
    """A scan of the one campaign a begin or a close touches, kept in process
    for that caller's `update_indexes` (never persisted)."""
    rel: str               # the campaign folder name
    view: Dict[str, Any]   # the campaign record that scan read
    rows: Rows             # its rows
    places: Places         # every folder that scan opened, with the read that judged it
    index: IndexBytes      # the published index that scan was read against
    lines: Rows            # that index's lines for this campaign
    stamps: Dict[str, Stamp] = field(default_factory=dict)   # a close's: the records it read


def _campaign_lines(published: Rows, rel: str) -> Rows:
    return {identifier: published[identifier] for identifier in _rel_prefix_rows(published, f"campaigns/{rel}")}


def _scan_to_hand_over(root: Path, campaign_path: Path, rel: str, index: IndexBytes, published: Rows,
                       *, close: bool = False) -> Tuple[Optional[Rows], Optional[_PlanScans]]:
    """`scan_campaign` of the caller's own campaign, with what its update needs to
    reuse it: the folders that scan opened, as it read each of them.  A ``close`` stamps the
    records and keeps the published rows that still stand; a start reads them all."""

    lines = _campaign_lines(published, rel)
    reads = _ScanReads(stamps={}, published=lines) if close else _ScanReads()
    part = scan_campaign(root, campaign_path, _reads=reads)
    if reads.view is None or part is None:
        return part, None
    return part, _PlanScans(rel, reads.view, part, reads.places, index, lines, reads.stamps or {})


def scan_before_lock(root: Path, campaign_id: str) -> Optional[_PlanScans]:
    """A close's scan of its campaign, read with no lock held: `prepare_index_update`
    takes it as ``prior`` under the lock and reads only what changed since.  Its cycles
    unchanged since the campaign's last start keep their published rows unopened.  None when
    there is nothing to carry (no trusted index, or the campaign has no line in it)."""

    root = Path(root).resolve()
    index = _published_index(root)
    published = _load_published_rows(root, index)
    row = (published or {}).get(campaign_id)
    parts = row["path"].split("/") if row else []
    if len(parts) != 2 or parts[0] != "campaigns":
        return None
    return _scan_to_hand_over(root, campaigns_dir(root) / parts[1], parts[1], index, published, close=True)[1]


def _accept_published(root: Path, prior: _PlanScans, index: IndexBytes, published: Rows,
                      added: Optional[Path]) -> Optional[_PlanScans]:
    """``prior`` carried over what other writers did since it was read, or None: scan again.

    Only this campaign's published lines matter; another campaign's are not this scan's.  A
    changed line, or a stamped record that changed, has its cycle read again from disk, and a
    changed line must then be what was published.  A folder the campaign gained must be exactly
    one of those cycles; every other folder reads as before (`_rows_after_own_cycle` checks).
    ``added`` is the caller's own new cycle folder, left for that check.  Anything else --
    a line or folder gone, a campaign record change, an unexplained folder -- is None."""

    lines = _campaign_lines(published, prior.rel)
    if prior.lines.keys() - lines.keys():
        return None
    moved = {identifier for identifier, row in lines.items() if prior.lines.get(identifier) != row}
    stale = {identifier for identifier, stamp in prior.stamps.items() if _record_stamp(root, identifier) != stamp}
    if not moved and not stale:
        return replace(prior, index=index, lines=lines)

    campaign_path = campaigns_dir(root) / prior.rel
    view = _campaign_view(root, campaign_path)
    if view is None or ({key: value for key, value in view.items() if key != "cycles"}
                        != {key: value for key, value in prior.view.items() if key != "cycles"}):
        return None
    cycles, before = view.get("cycles"), prior.view.get("cycles")
    if not isinstance(cycles, list) or not isinstance(before, list):
        return None
    if added is not None:
        cycles = cycles[:-1]
    if cycles[:len(before)] != before:
        return None
    appended = set(cycles[len(before):])

    campaign_id = view["campaign_id"]
    again = (moved | stale) - {campaign_id}
    if stale - prior.rows.keys():
        return None   # a record the scan read without giving it a row
    places = dict(prior.places)
    listed: Set[str] = set()
    grown: Set[str] = set()
    for path, (read, then) in prior.places.items():
        now = read()
        if path == campaign_path and then[0] == "dir" and now[0] == "dir":
            if added is not None:
                now = ("dir", tuple(entry for entry in now[1] if entry[0] != added.name))
            if not set(then[1]) <= set(now[1]):
                return None
            listed = {name for name, _inode in then[1]}
            grown = {name for name, _inode in set(now[1]) - set(then[1])}
            places[path] = (read, now)
        elif now != then:
            return None

    rows: Rows = {}
    add = _row_adder(root, rows, campaign_id)
    _add_campaign_row(add, view, campaign_path)
    for identifier, row in prior.rows.items():
        if identifier != campaign_id and identifier not in again:
            rows[identifier] = dict(row)
    direct: Set[str] = set()
    for identifier in sorted(again):
        path = root / (lines.get(identifier) or prior.rows[identifier])["path"]
        layout = ("readable" if path.parent == campaign_path else
                  "legacy-id" if path.parent == campaign_path / "cycles" else "request-execution")
        if _cycle_entry_id(root, view, campaign_id, path, layout) != identifier:
            return None
        _add_cycle_row(root, add, campaign_path, identifier, path, _campaign_title(view))
        if layout == "readable":
            direct.add(path.name)
    if grown != direct - listed:
        return None
    import artifact_request
    for name in grown:
        folder = campaign_path / name
        if artifact_request.has_execution_folder(folder):
            return None
        places[folder / Path(*artifact_request.EXECUTIONS)] = (
            partial(artifact_request.has_execution_folder, folder), False)
    legacy = places.get(campaign_path / "cycles", (None, ("absent",)))[1]
    if appended - rows.keys() or (legacy[0] == "dir" and appended & {name for name, _inode in legacy[1]}):
        return None
    _settle_campaign_start(rows, campaign_id)
    if any(rows.get(identifier) != lines[identifier] for identifier in moved):
        return None
    return replace(prior, view=dict(view, cycles=cycles), rows=rows, places=places, index=index,
                   lines=lines, stamps={})


def _grew_by_one(then: Place, now: Place, name: str) -> bool:
    if then[0] != "dir" or now[0] != "dir":
        return False
    grown = set(now[1]) - set(then[1])
    return len(now[1]) == len(then[1]) + 1 and len(grown) == 1 and next(iter(grown))[0] == name


def _rows_after_own_cycle(root: Path, campaign_path: Path, prior: _PlanScans,
                          added: Optional[Path], changed: Optional[Path] = None) -> Optional[Rows]:
    """``scan_campaign(root, campaign_path)``, answered from the begin's own
    precheck scan of this campaign plus the one cycle folder it added since,
    or ``None`` when that cannot be shown; the caller then scans as before
    and raises or answers exactly as main.

    Reuse needs the campaign record unchanged, except that its cycle list may
    end with exactly the cycle bound in ``added``, and every folder that scan
    opened -- the campaign, ``cycles``, each request's execution folder --
    read again the same way to the same answer (link or folder or absent,
    each sub-folder's name and inode), except that the campaign may also hold
    ``added``. A folder moved, copied, swapped, removed, linked or restored by
    hand, or renamed by residue dating, is scanned again. A write inside an
    existing cycle (its record, `.cycle.json` or manifest) is not looked for:
    the begin reads none of them after its precheck, so the rows written are
    the ones main writes when that write lands just after the update. Once
    another writer has published such a write, the index bytes differ from
    the precheck's in this campaign's lines, and `_accept_published` reads that
    cycle again (or the campaign is scanned again).
    """

    def without_cycles(view: Mapping[str, Any]) -> Dict[str, Any]:
        return {key: value for key, value in view.items() if key != "cycles"}

    campaign = _campaign_view(root, campaign_path)  # raises like scan_campaign's first read
    if campaign is None or without_cycles(campaign) != without_cycles(prior.view):
        return None
    if added is not None and campaign_path not in prior.places:
        return None
    changed_path = Path(changed).resolve() if changed is not None else None
    try:
        for path, (read, then) in prior.places.items():   # the same reads the scan made, again
            if changed_path is not None and Path(path).resolve() == changed_path:
                continue  # the caller's own changed cycle folder: its row is re-read below
            now = read()
            if (not _grew_by_one(then, now, added.name) if added is not None and path == campaign_path
                    else now != then):
                return None
    except (OSError, ValueError, LocatorError):   # e.g. a request's `_internal` now a link: main refuses
        return None
    prior_cycles, cycles = prior.view.get("cycles"), campaign.get("cycles")
    if added is None:
        if cycles != prior_cycles:
            return None
        rows = {identifier: dict(row) for identifier, row in prior.rows.items()}
        if changed_path is None:
            return rows
        # The finalize shape: the caller sealed one existing cycle of this
        # campaign since the precheck. Re-read only that cycle's row (its
        # record and manifest now say sealed); every other row stands.
        campaign_id = campaign["campaign_id"]
        try:
            changed_rel = changed_path.relative_to(Path(root).resolve()).as_posix()
        except ValueError:
            return None
        matches = [identifier for identifier, row in rows.items()
                   if identifier != campaign_id and row.get("path") == changed_rel]
        if len(matches) != 1:
            return None
        changed_id = matches[0]
        if changed_path.parent == campaign_path:
            layout = "readable"
        elif changed_path.parent == campaign_path / "cycles":
            layout = "legacy-id"
        else:
            layout = "request-execution"
        try:
            if _cycle_entry_id(root, campaign, campaign_id, changed_path, layout) != changed_id:
                return None
            del rows[changed_id]
            _add_cycle_row(root, _row_adder(root, rows, campaign_id), campaign_path,
                           changed_id, changed_path, _campaign_title(campaign))
        except (LocatorError, OSError, ValueError):
            return None
        _settle_campaign_start(rows, campaign_id)
        return rows
    legacy = prior.places.get(campaign_path / "cycles", (None, ("absent",)))[1]   # read again unchanged
    if (added.parent != campaign_path
            or not isinstance(prior_cycles, list) or not isinstance(cycles, list)
            or len(cycles) != len(prior_cycles) + 1 or cycles[:-1] != prior_cycles):
        return None
    new_id = cycles[-1]
    campaign_id = campaign["campaign_id"]
    if (not isinstance(new_id, str) or _CYCLE_ID.fullmatch(new_id) is None or new_id in prior.rows
            # The open-folder rule could also give the new record to a legacy
            # `cycles/<id>` folder or a folder named like its locator.
            or (legacy[0] == "dir" and new_id in {name for name, _inode in legacy[1]})
            or (read_cycle_record(root, new_id) or {}).get("locator") != added.name):
        return None
    try:
        import artifact_request
        if any(True for _member in artifact_request.members(campaign_path.parent.parent, added)):
            return None
        if _cycle_entry_id(root, campaign, campaign_id, added, "readable") != new_id:
            return None
        rows: Rows = {}
        add = _row_adder(root, rows, campaign_id)
        _add_campaign_row(add, campaign, campaign_path)
        for identifier, row in prior.rows.items():
            if identifier != campaign_id:
                rows[identifier] = dict(row)
        _add_cycle_row(root, add, campaign_path, new_id, added, _campaign_title(campaign))
    except LocatorError:
        return None
    _settle_campaign_start(rows, campaign_id)
    return rows


def _merge_rows(into: Rows, part: Rows) -> None:
    """Add one campaign's rows into the accumulated set.

    A collision here is always cross-campaign: `scan_campaign` already raised
    on any collision *inside* a single campaign's own rows before returning.
    """

    for identifier, row in part.items():
        previous = into.get(identifier)
        if previous is not None and previous["path"] != row["path"]:
            raise LocatorError("locator-index-duplicate-id", identifier)
        into[identifier] = row


def scan_index(root: Path) -> Tuple[Dict[str, str], Rows]:
    """Scan records into ``id -> root-relative path`` plus display metadata."""

    root = Path(root).resolve()
    rows: Rows = {}
    for campaign_path in iter_campaign_dirs(root):
        part = scan_campaign(root, campaign_path)
        if part is None:
            continue
        _merge_rows(rows, part)
    mapping = {identifier: row["path"] for identifier, row in rows.items()}
    return dict(sorted(mapping.items())), rows


def _atomic_write(path: Path, data: bytes) -> None:
    temp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{os.urandom(4).hex()}")
    fd = os.open(str(temp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(temp), str(path))
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def _display_order(rows: Mapping[str, Mapping[str, str]]) -> Iterator[str]:
    """Campaigns oldest first, each followed by its cycles in start order.

    A human table sorted by ID interleaves the cycles of every campaign at
    random; several cycles share a date prefix, so the full ``started``
    timestamp is the order. Rows without a timestamp come last, by ID.
    """

    def key(identifier: str) -> Tuple[bool, str, str]:
        started = str(rows[identifier].get("started") or "")
        return (started == "", started, identifier)

    by_campaign: Dict[str, list] = {}
    for identifier, row in rows.items():
        by_campaign.setdefault(str(row.get("campaign") or ""), []).append(identifier)
    campaigns = sorted((c for c in by_campaign if c in rows), key=key)
    for campaign_id in campaigns:
        yield campaign_id
        for identifier in sorted((i for i in by_campaign[campaign_id] if i != campaign_id), key=key):
            yield identifier
    for campaign_id in sorted(c for c in by_campaign if c not in rows):
        for identifier in sorted(by_campaign[campaign_id], key=key):
            yield identifier


def _markdown(rows: Mapping[str, Mapping[str, str]]) -> bytes:
    def cell(value: str) -> str:
        return str(value).replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")

    lines = [
        "# Artifact campaigns index",
        "",
        "Derived cache; campaign and cycle records are authoritative.",
        "",
        "| ID | Title | Started | Status | Path |",
        "|---|---|---|---|---|",
    ]
    for identifier in _display_order(rows):
        row = rows[identifier]
        lines.append(
            "| {0} | {1} | {2} | {3} | {4} |".format(
                cell(identifier), cell(row["title"]), cell(row["started"]),
                cell(row["status"]), cell(row["path"]),
            )
        )
    return ("\n".join(lines) + "\n").encode("utf-8")


_MARKDOWN_HEADER: Tuple[str, ...] = (
    "# Artifact campaigns index",
    "",
    "Derived cache; campaign and cycle records are authoritative.",
    "",
    "| ID | Title | Started | Status | Path |",
    "|---|---|---|---|---|",
)


def _split_unescaped_pipes(line: str) -> Optional[List[str]]:
    """Escape-aware cell split: ``\\\\`` -> ``\\``, ``\\|`` -> ``|``, any other
    ``\\x`` is a parse failure. An unescaped ``|`` is the delimiter."""

    tokens: List[str] = []
    current: List[str] = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "\\":
            if i + 1 >= n:
                return None
            nxt = line[i + 1]
            if nxt == "\\":
                current.append("\\")
            elif nxt == "|":
                current.append("|")
            else:
                return None
            i += 2
            continue
        if ch == "|":
            tokens.append("".join(current))
            current = []
            i += 1
            continue
        current.append(ch)
        i += 1
    tokens.append("".join(current))
    return tokens


def _parse_row_line(line: str) -> Optional[List[str]]:
    if not (line.startswith("| ") and line.endswith(" |")):
        return None
    tokens = _split_unescaped_pipes(line)
    if tokens is None or len(tokens) != 7 or tokens[0] != "" or tokens[-1] != "":
        return None
    cells = []
    for raw in tokens[1:-1]:
        if len(raw) < 2 or not (raw.startswith(" ") and raw.endswith(" ")):
            return None
        cells.append(raw[1:-1])
    return cells


def parse_index_markdown(data: bytes) -> Optional[Rows]:
    """Strict inverse of `_markdown`. Any deviation -- header, cell count,
    escape, unknown id shape, an unresolvable `cyc_*` campaign reference,
    a duplicate id -- returns ``None`` rather than a best-effort guess; the
    caller falls back to a full rebuild on ``None`` (LE §4)."""

    try:
        text = data.decode("utf-8")
    except UnicodeError:
        return None
    if not text.endswith("\n"):
        return None
    lines = text[:-1].split("\n")
    if len(lines) < len(_MARKDOWN_HEADER) or tuple(lines[:len(_MARKDOWN_HEADER)]) != _MARKDOWN_HEADER:
        return None
    campaign_paths: Dict[str, str] = {}
    parsed: List[Tuple[str, Dict[str, str]]] = []
    for line in lines[len(_MARKDOWN_HEADER):]:
        cells = _parse_row_line(line)
        if cells is None:
            return None
        identifier, title, started, status, path = cells
        if _CAMPAIGN_ID.fullmatch(identifier) is not None:
            campaign_paths[path] = identifier
        parsed.append((identifier, {"title": title, "started": started, "status": status, "path": path}))
    rows: Rows = {}
    for identifier, partial in parsed:
        if identifier in rows:
            return None
        if _CAMPAIGN_ID.fullmatch(identifier) is not None:
            campaign_ref = identifier
        elif _CYCLE_ID.fullmatch(identifier) is not None:
            parts = partial["path"].split("/")
            if len(parts) < 2 or parts[0] != "campaigns":
                return None
            campaign_ref = campaign_paths.get("/".join(parts[:2]))
            if campaign_ref is None:
                return None
        else:
            return None
        rows[identifier] = dict(partial, campaign=campaign_ref)
    return rows


def _index_json_bytes(mapping: Mapping[str, str]) -> bytes:
    return (json.dumps(mapping, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _regular_bytes(path: Path) -> Optional[bytes]:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        return path.read_bytes()
    except OSError:
        return None


def _restore_file(path: Path, previous: Optional[bytes]) -> None:
    if previous is None:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    _atomic_write(path, previous)


def _published_index(root: Path) -> IndexBytes:
    return (_regular_bytes(campaigns_dir(root) / INDEX_JSON), _regular_bytes(campaigns_dir(root) / INDEX_MD))


def _load_published_rows(root: Path, index: Optional[IndexBytes] = None) -> Optional[Rows]:
    """The published rows, but only when both files round-trip byte-for-byte.

    Three checks, all required: both files are plain files; parsing then
    re-rendering `INDEX.md` reproduces it exactly; and the JSON side agrees
    with the parsed paths. Any miss returns ``None`` -- the incremental path's
    only legitimate answer is "I can't trust this cache", never a guess built
    from a partially-parsed file.
    """

    json_bytes, md_bytes = index if index is not None else _published_index(Path(root).resolve())
    if json_bytes is None or md_bytes is None:
        return None
    rows = parse_index_markdown(md_bytes)
    if rows is None or _markdown(rows) != md_bytes:
        return None
    mapping = {identifier: row["path"] for identifier, row in rows.items()}
    if _index_json_bytes(mapping) != json_bytes:
        return None
    return rows


def render_indexes(mapping: Mapping[str, str], rows: Rows) -> Tuple[bytes, bytes]:
    return _index_json_bytes(mapping), _markdown(rows)


def expected_index_bytes(root: Path) -> Tuple[bytes, bytes]:
    """The full-rebuild byte answer. Pure (no write); the equivalence oracle."""
    mapping, rows = scan_index(root)
    return render_indexes(mapping, rows)


def index_observation_baselines(root: Path) -> Dict[str, str]:
    """Last generated contents for history only; absence never gates a reader."""
    value = _read_json(Path(root) / ".runtime/artifact-locator/index-observation.json")
    if isinstance(value, dict) and set(value) == {INDEX_JSON, INDEX_MD}:
        return value
    import hashlib
    data = expected_index_bytes(root)
    return {name: "sha256:" + hashlib.sha256(raw).hexdigest()
            for name, raw in zip((INDEX_JSON, INDEX_MD), data)}


def _remember_generated_indexes(root: Path, json_bytes: bytes, md_bytes: bytes) -> None:
    import hashlib
    try:
        path = Path(root) / ".runtime/artifact-locator/index-observation.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(path, json.dumps({name: "sha256:" + hashlib.sha256(raw).hexdigest()
                      for name, raw in ((INDEX_JSON, json_bytes), (INDEX_MD, md_bytes))}, sort_keys=True).encode())
    except OSError:
        pass  # optional observation state cannot fail an ordinary cache write


def _write_index_pair(root: Path, json_bytes: bytes, md_bytes: bytes) -> bool:
    """Atomic two-file replace with rollback. Skips the write (returns False)
    when both files already hold these exact bytes."""

    root = Path(root).resolve()
    base = campaigns_dir(root)
    json_path = base / INDEX_JSON
    markdown_path = base / INDEX_MD
    previous_json = _regular_bytes(json_path)
    previous_markdown = _regular_bytes(markdown_path)
    if previous_json == json_bytes and previous_markdown == md_bytes:
        _remember_generated_indexes(root, json_bytes, md_bytes)
        return False
    base.mkdir(parents=True, exist_ok=True)
    try:
        _atomic_write(json_path, json_bytes)
        _atomic_write(markdown_path, md_bytes)
        _remember_generated_indexes(root, json_bytes, md_bytes)
    except OSError:
        # Two filenames cannot share one POSIX rename. Roll the first replace
        # back if the second fails; crash residue is detected and healed by
        # `locate`'s authoritative record scan on the next access.
        try:
            _restore_file(json_path, previous_json)
            _restore_file(markdown_path, previous_markdown)
        except OSError:
            pass
        raise
    return True


def rebuild_indexes(root: Path) -> Dict[str, str]:
    root = Path(root).resolve()
    base = campaigns_dir(root)
    if not base.is_dir() or base.is_symlink():
        return {}
    mapping, rows = scan_index(root)
    json_bytes, md_bytes = render_indexes(mapping, rows)
    _write_index_pair(root, json_bytes, md_bytes)
    return mapping


@dataclass(frozen=True)
class IndexUpdate:
    status: str                          # "unchanged" | "updated" | "rebuilt"
    rescanned: Tuple[str, ...]           # campaign rel paths recomputed
    skipped: Tuple[Dict[str, str], ...]  # unrelated problem campaigns: {"path", "code", "id"}
    scans: Optional[_PlanScans] = field(default=None, compare=False, repr=False)  # `hand_over` precheck only


def _rel_prefix_rows(rows: Rows, prefix: str) -> List[str]:
    return [identifier for identifier, row in rows.items()
            if row["path"] == prefix or row["path"].startswith(prefix + "/")]


def _is_campaign_dir(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink() and (
        (path / "campaign.json").is_file() or _campaign_from_manifests(path) is not None)


def _lenient_rebuild(root: Path, touched: Sequence[str]) -> Tuple[Rows, Dict[str, str], str,
                                                                    Tuple[str, ...], Tuple[Dict[str, str], ...]]:
    """Full scan, one campaign at a time, that never lets an unrelated
    campaign's defect or duplicate stop the touched campaign's write.

    Used only when the published `INDEX.md`/`INDEX.json` cannot be trusted
    (missing or failing round-trip); the common incremental path never reaches
    here.
    """

    root = Path(root).resolve()
    touched_set = set(touched)
    rows: Rows = {}
    skipped: List[Dict[str, str]] = []
    for campaign_path in iter_campaign_dirs(root):
        rel = campaign_path.name
        prefix = f"campaigns/{rel}"
        cid: Optional[str] = None
        try:
            view = _campaign_view(root, campaign_path)
            cid = view.get("campaign_id") if view else None
        except LocatorError:
            cid = None
        is_target = cid is not None and cid in touched_set
        try:
            part = scan_campaign(root, campaign_path)
        except LocatorError as exc:
            if is_target:
                raise
            skipped.append({"path": prefix, "code": exc.code, "id": exc.detail or ""})
            continue
        if part is None:
            continue
        trial = dict(rows)
        try:
            _merge_rows(trial, part)
        except LocatorError as exc:
            conflict_id = exc.detail
            if is_target or conflict_id in touched_set:
                raise
            existing = rows.get(conflict_id)
            if existing is not None:
                existing_parts = existing["path"].split("/")
                if len(existing_parts) >= 2:
                    existing_prefix = f"campaigns/{existing_parts[1]}"
                    for identifier in _rel_prefix_rows(rows, existing_prefix):
                        del rows[identifier]
                    skipped.append({"path": existing_prefix, "code": exc.code, "id": conflict_id})
            skipped.append({"path": prefix, "code": exc.code, "id": conflict_id})
            continue
        rows = trial
    mapping = {identifier: row["path"] for identifier, row in rows.items()}
    return rows, mapping, "rebuilt", tuple(), tuple(skipped)


def _plan_update(root: Path, campaign_ids: Iterable[str], *, prior: Optional[_PlanScans] = None,
                 added: Optional[Path] = None, changed: Optional[Path] = None, keep: bool = False,
                 ) -> Tuple[Rows, Dict[str, str], str, Tuple[str, ...], Tuple[Dict[str, str], ...],
                            Optional[_PlanScans]]:
    root = Path(root).resolve()
    touched = list(dict.fromkeys(campaign_ids))
    index = _published_index(root)
    published = _load_published_rows(root, index)
    if published is None:
        return (*_lenient_rebuild(root, touched), None)   # a lenient plan hands nothing over
    if prior is not None and (prior.index != index or prior.stamps):
        # Another writer published since the scan: what it published may already show a write the
        # handed-over scan did not see.  This campaign's changed cycles are read again.
        try:
            prior = _accept_published(root, prior, index, published, added)
        except (OSError, ValueError):   # e.g. a folder now a link: the scan below answers or refuses
            prior = None

    touched_set = set(touched)
    on_disk = set(_campaign_entries(root))
    indexed: Set[str] = set()
    for identifier, row in published.items():
        if _CAMPAIGN_ID.fullmatch(identifier) is not None:
            parts = row["path"].split("/")
            if len(parts) >= 2:
                indexed.add(parts[1])

    touched_rels: Set[str] = set()
    for campaign_id in touched:
        row = published.get(campaign_id)
        if row is None:
            continue
        parts = row["path"].split("/")
        if len(parts) >= 2 and parts[0] == "campaigns":
            touched_rels.add(parts[1])

    rescan_rels = touched_rels | (on_disk - indexed) | (indexed - on_disk)
    # Only the one campaign a begin touches is handed to its update; every
    # other campaign that update rescans is scanned again, as on main.
    keep_rel = next(iter(touched_rels)) if keep and len(touched_rels) == 1 else None
    kept: Optional[_PlanScans] = None
    rows: Rows = {identifier: dict(row) for identifier, row in published.items()}
    skipped: List[Dict[str, str]] = []
    rescanned: List[str] = []

    # Every rescanned campaign's published rows go first: a cycle that moved from one rescanned
    # campaign to another (§45 D-126) must not collide with its own earlier row.
    for rel in sorted(rescan_rels):
        for identifier in _rel_prefix_rows(rows, f"campaigns/{rel}"):
            del rows[identifier]
    for rel in sorted(rescan_rels):
        prefix = f"campaigns/{rel}"
        touches_target = rel in touched_rels
        campaign_path = campaigns_dir(root) / rel
        if not _is_campaign_dir(campaign_path):
            rescanned.append(rel)
            continue
        try:
            part = (_rows_after_own_cycle(root, campaign_path, prior, added, changed)
                    if prior is not None and rel == prior.rel else None)
            if part is None and rel == keep_rel:
                part, kept = _scan_to_hand_over(root, campaign_path, rel, index, published)
            elif part is None:
                part = scan_campaign(root, campaign_path)
            elif rel == keep_rel:   # checked here, under this lock: the records need no second look
                kept = replace(prior, rows={key: dict(row) for key, row in part.items()}, stamps={})
        except LocatorError as exc:
            if touches_target:
                raise
            skipped.append({"path": prefix, "code": exc.code, "id": exc.detail or ""})
            continue
        if part is None:
            rescanned.append(rel)
            continue
        trial = dict(rows)
        try:
            _merge_rows(trial, part)
        except LocatorError as exc:
            # "Touches the target" is about the *colliding id*, not which rel
            # happened to be rescanned first: a copy of the touched campaign
            # still names the touched campaign_id, so the touched operation
            # must refuse even when the untouched copy is the one just
            # rescanned (the campaign row -- always the first one
            # `scan_campaign` emits -- is what collides in that case).
            if touches_target or exc.detail in touched_set:
                raise
            # The copy that was never indexed is the interloper; the side
            # already published (the other rel) keeps its row untouched.
            skipped.append({"path": prefix, "code": exc.code, "id": exc.detail or ""})
            continue
        rows = trial
        rescanned.append(rel)

    mapping = {identifier: row["path"] for identifier, row in rows.items()}
    status = "updated" if rescanned or skipped else "unchanged"
    return rows, mapping, status, tuple(rescanned), tuple(skipped), kept


def prepare_index_update(root: Path, campaign_ids: Iterable[str], *, hand_over: bool = False,
                         prior: Optional[_PlanScans] = None) -> IndexUpdate:
    """Read-only precheck: identical computation to `update_indexes`, no
    write. Callers run this before their own first write so a duplicate-copy
    conflict on the touched campaign is refused before any byte changes.

    With ``hand_over`` (a begin or a close), the result also carries, in process
    only, its scan of the one touched campaign. A begin can prepare outside the
    admission lock, then recheck its selected campaign under the lock and pass
    the scan to `update_indexes`, which verifies the index and opened folders.
    A close passes its `scan_before_lock` as ``prior`` under the lock, so only
    what changed since is read there."""

    _rows, _mapping, status, rescanned, skipped, scans = _plan_update(
        root, campaign_ids, prior=prior, keep=hand_over)
    return IndexUpdate(status=status, rescanned=rescanned, skipped=skipped, scans=scans)


def update_indexes(root: Path, campaign_ids: Iterable[str], *, prepared: Optional[IndexUpdate] = None,
                   added: Optional[Path] = None, changed: Optional[Path] = None) -> IndexUpdate:
    """Recompute and persist just the touched campaigns' rows.

    Requires the caller to already hold the producer-admission flock for
    `root` -- this writes the shared index and must be serialized with every
    other writer, exactly like `rebuild_indexes`.

    ``prepared`` is this caller's own `prepare_index_update(hand_over=True)`
    result; ``added`` is the one cycle folder
    the caller created since, and ``changed`` the one existing cycle folder
    it sealed since. Together they let the campaign that precheck
    handed over be answered from it; whenever that cannot be shown equal to
    a fresh scan (`_rows_after_own_cycle`), the campaign is scanned again.
    """

    import artifact_admission
    import dispatch_lock_order

    root = Path(root).resolve()
    if not artifact_admission.holds_lock(root):
        raise LocatorError("locator-index-lock-not-held")
    dispatch_lock_order.assert_held("producer-admission", "locator-update-indexes")
    if added is not None:
        added = Path(added).parent.resolve() / Path(added).name
    if changed is not None:
        changed = Path(changed).parent.resolve() / Path(changed).name
    rows, mapping, status, rescanned, skipped, _scans = _plan_update(
        root, campaign_ids, prior=prepared.scans if prepared is not None else None, added=added,
        changed=changed)
    json_bytes, md_bytes = render_indexes(mapping, rows)
    wrote = _write_index_pair(root, json_bytes, md_bytes)
    if not wrote:
        status = "unchanged"
    return IndexUpdate(status=status, rescanned=rescanned, skipped=skipped)


def verify_indexes(root: Path, *, repair: bool) -> Dict[str, Any]:
    """A full, typed health check: ``current`` / ``rebuilt`` / ``stale`` / ``problems``.

    Never partially repairs: a defect anywhere makes the whole answer
    ``problems`` rather than a silently incomplete rewrite (LE §4 -- an
    unknown outcome is reported as unknown, not dressed up as success).
    """

    root = Path(root).resolve()
    try:
        mapping, rows = scan_index(root)
    except LocatorError as exc:
        return {"status": "problems", "code": exc.code, "detail": exc.detail}
    json_bytes, md_bytes = render_indexes(mapping, rows)
    current_json = _regular_bytes(campaigns_dir(root) / INDEX_JSON)
    current_md = _regular_bytes(campaigns_dir(root) / INDEX_MD)
    if current_json == json_bytes and current_md == md_bytes:
        return {"status": "current"}
    import artifact_admission
    if repair and artifact_admission.holds_lock(root):
        _write_index_pair(root, json_bytes, md_bytes)
        return {"status": "rebuilt"}
    return {"status": "stale"}


def _load_index(root: Path) -> Optional[Dict[str, str]]:
    payload = _read_json(campaigns_dir(root) / INDEX_JSON)
    if payload is None or any(not isinstance(key, str) or not isinstance(value, str)
                              for key, value in payload.items()):
        return None
    return dict(payload)


# Module-memoized `INDEX.json` reads: for each root's realpath, the last one read
# and the file identity that would change if anyone replaced it, (dev, ino, size,
# mtime_ns). Only the last, because a resident reader outlives many indexes. The
# pair is stored in one assignment, so threads never see one index's identity with
# another's rows. The memo is never trusted on its own -- every hit still goes
# through `_verify_candidate`'s record check -- so a stale entry can only ever cost
# a fallback scan, never a wrong answer.
_HINT_CACHE: Dict[str, Tuple[Optional[Tuple[int, ...]], Dict[str, str]]] = {}


def _hint_map(root: Path) -> Dict[str, str]:
    root = Path(root).resolve()
    json_path = campaigns_dir(root) / INDEX_JSON
    try:
        st = json_path.stat()
        identity: Optional[Tuple[int, ...]] = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        identity = None
    held = _HINT_CACHE.get(str(root))
    if held is not None and held[0] == identity:
        return held[1]
    loaded = _load_index(root) or {}
    _HINT_CACHE[str(root)] = (identity, loaded)
    return loaded


def indexed_campaign_folders(root: Path) -> Dict[str, str]:
    """campaign id -> its folder name under `campaigns/`, as `INDEX.json` lists it. A hint like
    every other row: the caller proves the folder it uses against that folder's own record."""

    folders: Dict[str, str] = {}
    for identifier, rel in _hint_map(root).items():
        base, _, name = rel.partition("/")
        if base == "campaigns" and name and "/" not in name and _CAMPAIGN_ID.fullmatch(identifier):
            folders[identifier] = name
    return folders


def _campaign_entries(root: Path) -> List[str]:
    """Directory names under `campaigns/` from one `scandir`, using `d_type`
    only (no per-name `stat`). Hidden names and non-directories are excluded.
    Does not check for `campaign.json` -- that is what makes this cheap enough
    to run on every incremental update and every 3a probe."""

    try:
        with os.scandir(campaigns_dir(Path(root).resolve())) as it:
            return [entry.name for entry in it
                    if not entry.name.startswith(".") and entry.is_dir(follow_symlinks=False)]
    except OSError:
        return []


def _verify_candidate(root: Path, path: Path, identifier: str) -> bool:
    """Prove one path names `identifier`, by the same record checks a full
    scan applies to that path shape -- except global uniqueness, which only a
    full scan or a campaign-scoped pre-check can establish. Any shape mismatch
    or `LocatorError`/`OSError` means "not proven", never a crash: the caller
    always has a fallback to try next."""

    root = Path(root).resolve()
    path = Path(path)
    try:
        if path.is_symlink() or not path.is_dir():
            return False
        base = campaigns_dir(root)
        if base.is_symlink():
            return False
        try:
            rel = path.resolve(strict=False).relative_to(root)
        except (OSError, ValueError):
            return False
        parts = rel.parts
        if len(parts) < 2 or parts[0] != "campaigns" or any(p.startswith(".") for p in parts):
            return False
        if len(parts) == 2:
            view = _campaign_view(root, path)
            return view is not None and view.get("campaign_id") == identifier
        if len(parts) == 6 and parts[3:5] == ("_internal", "executions"):
            import artifact_request
            record = read_cycle_record(root, identifier)
            if not record or artifact_request.execution_dir(root, record, anchor=path.parents[2]) != path:
                return False
            binding = read_cycle_binding(path)
            return bool(binding and binding["cycle_id"] == identifier
                        and binding["campaign_id"] == record["campaign_id"])
        if len(parts) == 3 and parts[2] != "cycles":
            campaign_path = path.parent
            campaign = _campaign_view(root, campaign_path)
            if campaign is None:
                return False
            campaign_id = campaign.get("campaign_id")
            if _cycle_entry_id(root, campaign, campaign_id, path, "readable") != identifier:
                return False
            manifest = _exact_cycle_manifest(root, campaign_path, path)
            if manifest is not None:
                manifest_campaign = manifest.get("campaign")
                if not isinstance(manifest_campaign, dict) or manifest_campaign.get("campaign_id") != campaign_id:
                    return False
            return True
        if len(parts) == 4 and parts[2] == "cycles":
            campaign_path = path.parent.parent
            campaign = _campaign_view(root, campaign_path)
            if campaign is None:
                return False
            campaign_id = campaign.get("campaign_id")
            manifest_cycle_id = _manifest_cycle_id(root, campaign_path, path)
            if manifest_cycle_id is not None:
                return manifest_cycle_id == identifier
            record = read_cycle_record(root, identifier)
            cycle_ids = campaign.get("cycles", []) if isinstance(campaign.get("cycles"), list) else []
            return bool(
                record
                and record.get("campaign_id") == campaign_id
                and identifier in cycle_ids
                and path.name == identifier
            )
        return False
    except (LocatorError, OSError, ValueError, KeyError):
        return False


def _campaign_dir_via_hint_or_candidates(
    root: Path, campaign_id: str, candidates: Optional[Callable[[], Iterable[Path]]]
) -> Optional[Path]:
    """The cheap half of finding a campaign directory: verify the INDEX hint,
    then verify any candidate paths the caller already knows. No directory
    walk here -- that is `_unindexed_campaign_probe`'s job, and it costs
    nothing on this path's many hits."""

    hints = _hint_map(root)
    hinted = hints.get(campaign_id)
    if hinted:
        candidate_path = root / hinted
        if _verify_candidate(root, candidate_path, campaign_id):
            return candidate_path
    if candidates is not None:
        for candidate_path in candidates():
            candidate_path = Path(candidate_path)
            if _verify_candidate(root, candidate_path, campaign_id):
                return candidate_path
    return None


def _unindexed_campaign_probe(root: Path, campaign_id: str) -> Optional[Path]:
    """Read every un-indexed directory's own campaign record once, looking
    for `campaign_id`. Zero cost on a healthy root (`on_disk - indexed` is
    normally empty); the only path that finds a hand-renamed or hand-copied
    campaign directory the index has never seen."""

    root = Path(root).resolve()
    hints = _hint_map(root)
    indexed: Set[str] = set()
    for rel in hints.values():
        parts = rel.split("/")
        if len(parts) >= 2 and parts[0] == "campaigns":
            indexed.add(parts[1])
    found: List[Path] = []
    for name in _campaign_entries(root):
        if name in indexed:
            continue
        candidate_path = campaigns_dir(root) / name
        try:
            view = _campaign_view(root, candidate_path)
        except LocatorError:
            continue
        if view is not None and view.get("campaign_id") == campaign_id:
            found.append(candidate_path)
    if len(found) > 1:
        raise LocatorError("locator-index-duplicate-id", campaign_id)
    return found[0] if found else None


def _locate_owner_campaign(
    root: Path, campaign_id: str, candidates: Optional[Callable[[], Iterable[Path]]]
) -> Optional[Path]:
    """Find campaign `campaign_id`'s directory on its own: hint, then
    candidates, then (only on miss) the un-indexed probe."""

    found = _campaign_dir_via_hint_or_candidates(root, campaign_id, candidates)
    if found is not None:
        return found
    return _unindexed_campaign_probe(root, campaign_id)


_UNRESOLVED_OWNER = object()  # sentinel: 3a made no determination -- fall through to the lenient scan


def _heal_via_lock(root: Path, write: Callable[[], None]) -> None:
    import artifact_admission

    if artifact_admission.holds_lock(root):
        write()
        return
    fd = artifact_admission.try_acquire_lock(root)
    if fd is None:
        return
    try:
        write()
    finally:
        artifact_admission._release_lock(root, fd)


def _locate_within_owner_campaign(
    root: Path, cycle_id: str, owner_campaign_id: str,
    owner_campaign_candidates: Optional[Callable[[], Iterable[Path]]],
    *, heal: bool = True,
) -> Any:
    """§3.5 3a: once a cycle's owning campaign is known, look there instead of
    the whole root. A miss here is a proof, not a guess (D-88: a cycle
    directory's only valid location is under its own campaign; a cycle folder
    moved elsewhere already fails a full scan with
    ``locator-cycle-binding-campaign-mismatch``, so finding it "elsewhere"
    would never be a valid answer anyway)."""

    root = Path(root).resolve()
    probed = False

    def probe() -> Optional[Path]:
        nonlocal probed
        probed = True
        return _unindexed_campaign_probe(root, owner_campaign_id)

    campaign_path = _campaign_dir_via_hint_or_candidates(root, owner_campaign_id, owner_campaign_candidates)
    if campaign_path is None:
        campaign_path = probe()
    if campaign_path is None:
        return _UNRESOLVED_OWNER

    part = scan_campaign(root, campaign_path)
    if part is not None and cycle_id in part:
        rel = part[cycle_id]["path"]
        hints = _hint_map(root)
        if heal and hints.get(cycle_id) != rel:
            _heal_via_lock(root, lambda: update_indexes(root, [owner_campaign_id]))
        return root / rel

    if not probed:
        duplicate_path = probe()
        if duplicate_path is not None and duplicate_path != campaign_path:
            raise LocatorError("locator-index-duplicate-id", owner_campaign_id)
    return None


def _scan_lenient(root: Path) -> Tuple[Dict[str, str], Rows, Set[str], Optional[LocatorError]]:
    """Gather rows from every campaign, never stopping at the first defect or
    duplicate. Returns the clean rows/mapping, the set of ids found in more
    than one place, and the first campaign-level defect encountered (if any) --
    the caller decides what to raise, since only it knows whether the id it
    actually wants was affected."""

    root = Path(root).resolve()
    rows: Rows = {}
    duplicates: Set[str] = set()
    defect: Optional[LocatorError] = None
    for campaign_path in iter_campaign_dirs(root):
        try:
            part = scan_campaign(root, campaign_path)
        except LocatorError as exc:
            if defect is None:
                defect = exc
            continue
        if part is None:
            continue
        for identifier, row in part.items():
            if identifier in duplicates:
                continue
            previous = rows.get(identifier)
            if previous is not None and previous["path"] != row["path"]:
                duplicates.add(identifier)
                del rows[identifier]
                continue
            rows[identifier] = row
    mapping = {identifier: row["path"] for identifier, row in rows.items()}
    return mapping, rows, duplicates, defect


def _heal_root(root: Path, mapping: Dict[str, str], rows: Rows) -> None:
    # `mapping`/`rows` come from a pre-lock scan; they are only a cheap filter
    # to skip taking the lock when nothing looks stale. The write itself must
    # recompute from a fresh scan taken *after* the lock is held, or a seal
    # that completes during this function's pre-lock scan gets its fresh
    # write clobbered by these stale bytes (lost update).
    json_bytes, md_bytes = render_indexes(mapping, rows)
    current_json = _regular_bytes(campaigns_dir(root) / INDEX_JSON)
    current_md = _regular_bytes(campaigns_dir(root) / INDEX_MD)
    if current_json == json_bytes and current_md == md_bytes:
        return

    def write() -> None:
        fresh_mapping, fresh_rows, duplicates, defect = _scan_lenient(root)
        if duplicates or defect is not None:
            return
        fresh_json, fresh_md = render_indexes(fresh_mapping, fresh_rows)
        _write_index_pair(root, fresh_json, fresh_md)

    _heal_via_lock(root, write)


def locate(
    root: Path, identifier: str, *,
    candidates: Optional[Callable[[], Iterable[Path]]] = None,
    owner_campaign_id: Optional[str] = None,
    owner_campaign_candidates: Optional[Callable[[], Iterable[Path]]] = None,
    heal: bool = True,
) -> Optional[Path]:
    """The one verified ID -> path lookup behind `find_path_by_id`,
    `resolve_path`, `campaign_dir`, `cycle_dir`, `read_campaign` and their
    peers. An INDEX hit is never trusted on its own -- `_verify_candidate`
    proves it against the record every time -- so a stale or missing index
    can only ever cost a fallback scan, never a wrong answer (D-89).

    `owner_campaign_id` only matters when `identifier` is a cycle id: it lets
    a cache miss scan just that one campaign instead of the whole root.
    `heal=False` skips only the index-heal write; scan, verify and duplicate
    decisions stay identical, so pure readers (status/list/export) observe
    without repairing.
    """

    root = Path(root).resolve()
    if str(identifier).startswith("cyc_"):
        record = read_cycle_record(root, identifier)
        if record and record.get("journal_migration"):
            from artifact_journal_migration import resolve_backup
            return resolve_backup(root, record)
    hints = _hint_map(root)
    hinted = hints.get(identifier)
    if hinted:
        candidate_path = root / hinted
        if _verify_candidate(root, candidate_path, identifier):
            return candidate_path
    if candidates is not None:
        for candidate_path in candidates():
            candidate_path = Path(candidate_path)
            if _verify_candidate(root, candidate_path, identifier):
                return candidate_path

    is_cycle = _CYCLE_ID.fullmatch(str(identifier)) is not None
    if is_cycle and owner_campaign_id is not None:
        result = _locate_within_owner_campaign(root, identifier, owner_campaign_id, owner_campaign_candidates,
                                               heal=heal)
        if result is not _UNRESOLVED_OWNER:
            return result

    mapping, rows, duplicates, defect = _scan_lenient(root)
    if heal and not duplicates and defect is None:
        _heal_root(root, mapping, rows)
    if identifier in duplicates:
        raise LocatorError("locator-index-duplicate-id", identifier)
    rel = mapping.get(identifier)
    if rel is not None:
        return root / rel
    if defect is not None:
        raise defect
    return None


def find_path_by_id(root: Path, identifier: str, *, heal: bool = True) -> Optional[Path]:
    return locate(root, identifier, heal=heal)


def resolve_path(root: Path, identifier: str) -> Optional[Path]:
    return locate(root, identifier)


def resolve_historical(root, identifier, *, max_hops=8):
    """Typed observational ID address. Never used by `locate` or writer helpers.

    Committed relocation provenance may cross roots; every landed binding is
    checked against the canonical ID. Source campaign IDs remain original IDs.
    """
    import artifact_cross_root_move as move
    root = Path(root).resolve()
    if str(identifier).startswith("cyc_"):
        record = read_cycle_record(root, identifier)
        if record and record.get("journal_migration"):
            from artifact_journal_migration import resolve_backup
            migration = record["journal_migration"]
            backup = resolve_backup(root, record)
            operation_path = backup.parent / "operation.json"
            operation = (_read_json(operation_path) or {}) if operation_path.stat().st_size <= 1024 * 1024 else {}
            state = operation.get("state", "unknown")
            return {"resolution": "journal", "migration_state": state,
                    "original": {"artifact_root": str(root), "campaign_id": record["campaign_id"],
                                 "cycle_id": identifier, "locator": migration["source"]},
                    "canonical": migration["entry"], "absolute": str(backup),
                    "provenance": [{"operation_id": migration["operation_id"], "state": state}],
                    "preserved_original": str(backup.parent / "retired") if state != "committed" else None}
    original = {"artifact_root": str(root), "campaign_id": None, "cycle_id": None, "locator": None}
    current, requested = root, identifier
    chain, seen = [], set()
    cycle = str(identifier).startswith("cyc_")
    for _ in range(max_hops):
        key = (str(current), requested)
        if key in seen:
            raise LocatorError("historical-relocation-loop", str(key))
        seen.add(key)
        match = None
        for path in sorted((current / move.JOURNALS).glob("*.json")):
            move._safe(current, path)
            journal = move._json(path)
            if journal.get("state") != "committed" or journal.get("source_root") != str(current):
                continue
            item = next((row for row in journal["cycles"] if row["cycle_id"] == requested), None) if cycle else None
            if item or (not cycle and journal.get("merge") and journal["source_campaign"] == requested):
                if match:
                    raise LocatorError("historical-relocation-ambiguous", requested)
                match = (journal, item)
        if match:
            journal, item = match
            if not chain:
                original.update(campaign_id=(item or {}).get("original_campaign_id", journal["source_campaign"]),
                    cycle_id=requested if cycle else None,
                    locator=item["source"] if item else str(Path(journal["source_campaign_path"]).parent))
            chain.append({"operation_id": journal["operation_id"], "state": "committed"})
            current = Path(journal["target_root"]).resolve()
            requested = requested if cycle else journal["target_campaign"]
            continue
        if cycle:
            record_path = current / ".runtime/artifact-producer/v1/cycles" / (requested + ".json")
            move._safe(current, record_path)
            record = move._json(record_path)
            campaign_path, campaign_record = move._campaign(current, record["campaign_id"])
            path = campaign_path.parent / record["locator"]
            if record.get("request_binding"):   # an execution sits inside its request folder
                import artifact_request
                path = path / Path(*artifact_request.EXECUTIONS) / requested
            path = move._safe(current, path)
            binding = read_cycle_binding(path)
            if not binding or binding.get("cycle_id") != requested or binding.get("campaign_id") != record["campaign_id"]:
                raise LocatorError("historical-binding-invalid", requested)
            canonical = {"artifact_root": str(current), "campaign_id": record["campaign_id"],
                         "cycle_id": requested, "locator": str(path.relative_to(current))}
        else:
            campaign_path, campaign_record = move._campaign(current, requested)
            canonical = {"artifact_root": str(current), "campaign_id": campaign_record["campaign_id"],
                         "cycle_id": None, "locator": str(campaign_path.parent.relative_to(current))}
        if not chain:
            original = dict(canonical)
        return {"resolution": "relocated" if chain else "present", "migration_state": "committed" if chain else None,
                "original": original, "canonical": canonical, "provenance": chain,
                "absolute": str(current / canonical["locator"])}
    raise LocatorError("historical-relocation-chain-limit", identifier)
