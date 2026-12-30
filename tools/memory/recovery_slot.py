"""The Herdr recovery records' place: one overwritten file per device, outside the operation log (memory-system D-120).

A record only matters while it is the latest one, so it is not an operation. Each device keeps, per source
(``identity/endpoint``), its current record and the last record of each earlier boot, and publishes that one file on
its own exchange branch. This device's file and the ones received from other devices are rows of one local table.
The boot marker stands beside the record, never inside it. What a record may hold is decided by the recovery tool's
own ``validate_record``, on writing, on receiving and on reading.
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path
import re
import sys

SCHEMA_PREFIX = "hearting-memory-recovery/"
VERSION = 1
SCHEMA = f"{SCHEMA_PREFIX}{VERSION}"
MAX_BYTES = 16 * 1024 * 1024
MAX_SOURCES = 32
EARLIER = 3                  # earlier boots kept per source: two reboots in a row must not push out the one needed
OWN = ""                     # the row this device writes; received rows are keyed by replica id
TABLE = "recovery_slot"
_SCHEMA_SQL = (f"CREATE TABLE IF NOT EXISTS {TABLE} (replica TEXT PRIMARY KEY, data BLOB NOT NULL, tip TEXT, "
               "changed_at TEXT NOT NULL, confirmed BLOB, confirmed_at TEXT)")
_BOOT = re.compile(r"[A-Za-z0-9._:-]{0,64}")


class SlotError(Exception):
    """A record or a received file has the wrong size or shape."""


def _rules():
    """The recovery tool (`tools/install/herdr_recovery.py`) of this same release."""
    folder = str(Path(__file__).resolve().parents[1] / "install")
    if folder not in sys.path:
        sys.path.append(folder)
    import herdr_recovery
    return herdr_recovery


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _record(rules, body) -> dict:
    try:
        return rules.validate_record(body)
    except (rules.RecoveryError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise SlotError(getattr(exc, "code", "record-malformed")) from exc


def _order(record: dict, now: str | None = None) -> tuple[bool, str, str]:
    """How new a record is. One dated ahead of the clock was taken while a clock was wrong, so it is older than
    any that is not; then the later capture, then the later generation."""
    return record["captured_at"] <= (now or _now()), record["captured_at"], record["generation"]


def version(data: bytes) -> int:
    try:
        schema = json.loads(data)["schema"]
        if not schema.startswith(SCHEMA_PREFIX):
            raise SlotError("not a recovery file")
        return int(schema[len(SCHEMA_PREFIX):])
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise SlotError("not a recovery file") from exc


def parse(data: bytes, *, strict=True) -> dict:
    """``{source: [(boot, body, record), ...]}``, current first. ``strict`` refuses the whole file for one bad entry
    (a received file); otherwise the bad entry is left out (a row this store already holds)."""
    if len(data) > MAX_BYTES:
        raise SlotError("recovery file exceeds the byte limit")
    try:
        doc = json.loads(data)
    except (ValueError, RecursionError) as exc:
        raise SlotError("recovery file is not JSON") from exc
    if (not isinstance(doc, dict) or set(doc) != {"schema", "sources"} or doc["schema"] != SCHEMA
            or not isinstance(doc["sources"], dict) or len(doc["sources"]) > MAX_SOURCES):
        raise SlotError("unexpected recovery file shape")
    rules, out = _rules(), {}
    for source, entries in doc["sources"].items():
        if not isinstance(entries, list) or not 1 <= len(entries) <= 1 + EARLIER:
            raise SlotError("unexpected recovery entry list")
        held = []
        for entry in entries:
            try:
                if (not isinstance(entry, dict) or set(entry) != {"boot", "record"}
                        or not isinstance(entry["boot"], str) or not _BOOT.fullmatch(entry["boot"])
                        or not isinstance(entry["record"], str)):
                    raise SlotError("unexpected recovery entry")
                record = _record(rules, entry["record"])
                if record["source"] != source:
                    raise SlotError("record belongs to another source")
                held.append((entry["boot"], entry["record"], record))
            except SlotError:
                if strict:
                    raise
        if held:
            out[source] = held
    return out


def dump(sources: dict) -> bytes:
    return json.dumps(
        {"schema": SCHEMA, "sources": {name: [{"boot": boot, "record": body} for boot, body, _record_ in entries]
                                       for name, entries in sources.items()}},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _held(con) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone() is not None


def _own_sources(data) -> dict:
    try:
        return parse(bytes(data), strict=False) if data is not None else {}
    except SlotError:
        return {}          # written by a newer release, or unreadable: start again from this write


def _put(con, sources: dict, keep=None) -> None:
    """Store this device's row; ``keep`` is the source just written."""
    while len(sources) > MAX_SOURCES:
        del sources[min((name for name in sources if name != keep), key=lambda name: _order(sources[name][0][2]))]
    data = dump(sources)
    if len(data) > MAX_BYTES:
        raise SlotError("recovery file exceeds the byte limit")
    con.execute(f"INSERT INTO {TABLE} (replica, data, changed_at) VALUES (?,?,?) ON CONFLICT(replica) DO UPDATE "
                "SET data=excluded.data, changed_at=excluded.changed_at", (OWN, data, _now()))


def write(con, body: str, boot: str) -> str:
    """Put this device's current record. ``written`` | ``unchanged`` | ``stale`` (older than the one held).

    A record of another boot keeps the held one as that boot's last; an unknown boot (``""``) is a mark like any
    other."""
    record = _record(_rules(), body)
    boot = boot if _BOOT.fullmatch(boot or "") else ""
    entry, source = (boot, body, record), record["source"]
    with con:
        con.execute("BEGIN IMMEDIATE")
        con.execute(_SCHEMA_SQL)
        row = con.execute(f"SELECT data FROM {TABLE} WHERE replica=?", (OWN,)).fetchone()
        sources = _own_sources(row[0] if row else None)
        held = sources.get(source, [])
        if held:
            if held[0][:2] == entry[:2]:
                return "unchanged"
            now = max(_now(), record["captured_at"])          # what is being written is from now
            if _order(record, now) < _order(held[0][2], now):
                return "stale"
        earlier = held[1:]
        if held and held[0][0] != boot:
            earlier = [held[0], *earlier]
        sources[source] = [entry, *[old for old in earlier if old[0] != boot][:EARLIER]]
        _put(con, sources, source)
    return "written"


def own_data(con) -> bytes | None:
    row = con.execute(f"SELECT data FROM {TABLE} WHERE replica=?", (OWN,)).fetchone() if _held(con) else None
    return bytes(row[0]) if row else None


def take_back(con, data: bytes) -> None:
    """Before this device's file on the remote is replaced: keep what it holds and this store does not.

    It is normally what this store sent last, and nothing happens. A store put back from an older copy has forgotten
    what it sent since, and that file is the only place left with it. Per source and boot the newer record stays."""
    with con:
        con.execute("BEGIN IMMEDIATE")
        con.execute(_SCHEMA_SQL)
        row = con.execute(f"SELECT data, confirmed FROM {TABLE} WHERE replica=?", (OWN,)).fetchone()
        if row and row[1] is not None and bytes(row[1]) == data:
            return
        held = _own_sources(row[0] if row else None)
        sources = dict(held)
        for source, entries in _own_sources(data).items():
            boots: dict[str, tuple] = {}
            for entry in sorted([*held.get(source, []), *entries], key=lambda item: _order(item[2]), reverse=True):
                boots.setdefault(entry[0], entry)
            sources[source] = list(boots.values())[:1 + EARLIER]
        if sources != held:
            _put(con, sources)


def sent(con, data: bytes) -> None:
    """Note that ``data`` is on this device's branch of the remote."""
    with con:
        con.execute(f"UPDATE {TABLE} SET confirmed=?, confirmed_at=? WHERE replica=? AND confirmed IS NOT ?",
                    (data, _now(), OWN, data))


def tips(con) -> dict:
    if not _held(con):
        return {}
    return dict(con.execute(f"SELECT replica, tip FROM {TABLE} WHERE replica<>?", (OWN,)))


def receive(con, replica: str, tip: str, data: bytes) -> None:
    """Take another device's file. A bad one raises and leaves what was received from that device before; one of a
    newer format does the same, noted as processed."""
    newer = version(data) > VERSION
    if not newer:
        parse(data)
    with con:
        con.execute("BEGIN IMMEDIATE")
        con.execute(_SCHEMA_SQL)
        if newer:
            con.execute(f"UPDATE {TABLE} SET tip=? WHERE replica=?", (tip, replica))
        else:
            con.execute(f"INSERT INTO {TABLE} (replica, data, tip, changed_at) VALUES (?,?,?,?) "
                        "ON CONFLICT(replica) DO UPDATE SET data=excluded.data, tip=excluded.tip, "
                        "changed_at=excluded.changed_at", (replica, data, tip, _now()))


def forget(con, live_replicas) -> None:
    gone = [(replica,) for replica in tips(con) if replica not in live_replicas]
    if gone:
        with con:
            con.executemany(f"DELETE FROM {TABLE} WHERE replica=?", gone)


def view(con) -> dict:
    """Per source, the newest current record of any device and the last record of each earlier boot."""
    if not _held(con):
        return {}
    found: dict[str, tuple[list, list]] = {}
    for replica, data, changed_at, confirmed, confirmed_at in con.execute(
            f"SELECT replica, data, changed_at, confirmed, confirmed_at FROM {TABLE}"):
        sent_sources = _own_sources(confirmed)
        for source, entries in _own_sources(data).items():
            currents, earlier = found.setdefault(source, ([], []))
            if replica == OWN:
                confirmed_here = source in sent_sources and sent_sources[source][0][1] == entries[0][1]
                exchange = {"origin": "local", "outbox_state": "confirmed" if confirmed_here else "queued",
                            "confirmed_at": confirmed_at if confirmed_here else None, "queued_at": changed_at}
            else:
                exchange = {"origin": "remote", "applied_at": changed_at}
            currents.append((entries[0], replica == OWN, exchange, changed_at))
            earlier.extend(entries[1:])
    out = {}
    for source, (currents, earlier) in found.items():
        currents.sort(key=lambda item: (_order(item[0][2]), item[1]), reverse=True)
        (entry, _own, exchange, changed_at), boot = currents[0], currents[0][0][0]
        # Another device's (an earlier store's) current record of another boot is an earlier one too.
        others = [item[0] for item in currents[1:] if item[0][0] != boot]
        kept, boots = [], {boot}
        for old in sorted(earlier + others, key=lambda item: _order(item[2]), reverse=True):
            if old[0] not in boots and len(kept) < EARLIER:
                kept.append(old)
                boots.add(old[0])
        out[source] = {"body": entry[1], "order": _order(entry[2]), "earlier": [old[1] for old in kept],
                       "exchange": exchange, "updated": changed_at}
    return out


def merge_rows(con, rows: list[dict]) -> list[dict]:
    """``rows`` of the memory records (`recovery-records`) with this place read along: per source the newer one
    (``_order``). One record in each place is the ordinary mixed-release state, never two records."""
    held = view(con)
    if not held:
        return rows
    rules, known = _rules(), {}
    for index, row in enumerate(rows):
        try:
            record = _record(rules, row["body"])
        except SlotError:
            continue          # stays listed, so the reader reports it
        if row["source"] == f"herdr-recovery:{record['source'].replace('/', ':')}":
            known.setdefault(record["source"], []).append((index, _order(record)))
    dropped, added = set(), []
    for source, entry in sorted(held.items()):
        older = known.get(source, [])
        if any(order > entry["order"] for _index, order in older):
            for index, _order_ in older:      # an earlier release wrote later than this place holds
                rows[index]["earlier"] = entry["earlier"]
            continue
        dropped.update(index for index, _order_ in older)
        key = f"herdr-recovery:{source.replace('/', ':')}"
        added.append({"id": f"recovery-slot:{source}", "source": key, "status": "active",
                      "store_updated": entry["updated"], "body": entry["body"], "exchange": entry["exchange"],
                      "earlier": entry["earlier"]})
    return [row for index, row in enumerate(rows) if index not in dropped] + added
