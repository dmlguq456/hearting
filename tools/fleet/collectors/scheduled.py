"""Scheduled work a session left behind, read-only (12-14, the person's 12-11 ask).

Rows for systemd user timers (persistent units and transient ``systemd-run``
ones) — the only reservation kind the panel shows. Nothing here creates,
changes or runs a timer: every source is read, and the tests drive it with
fake ``systemctl``/``journalctl`` output only. A unit's description is never
shown (its text can carry anything); the row name is always the unit name,
and the description is read only to lift out a ``[tag]`` attribution marker.

State words are evidence-bound: a fired transient unit is gone from systemd, so
its row survives on this collector's snapshot (24h) plus its journal lines;
``ran`` needs the service's success result (or a journal ``Finished`` line),
never a mere start. A unit that vanishes before its elapse is only
"취소로 보임" (cancelled-suspected), and a failed read keeps the previous
state instead of flipping anything. A reservation row is evidence a run was
attempted, never that the underlying work finished.

Package/system units (fragment under /usr, /etc or /lib) are not sessions'
reservations and produce no row anywhere; a unit whose properties could not
be read is likewise withheld rather than guessed at.
"""
from __future__ import annotations

import os
import re
import subprocess
import time

from .shell_jobs import transcript_unit_owners

RETENTION_S = 24 * 3600
CACHE_S = 20.0
JOURNAL_BUDGET = 5
STATES = ("scheduled", "ran", "failed", "cancelled", "unknown")
_SYSTEM_FRAGMENTS = ("/usr/", "/etc/", "/lib/")

_MARKER = re.compile(r"\[([A-Za-z0-9_-]{1,16})\]")
_TIMER_LINE = re.compile(r"([A-Za-z0-9_.@-]+\.timer)\s+([A-Za-z0-9_.@-]+\.service)\s*$")
_FAIL_STATUS = re.compile(r"status=(\d+)/")
# unit -> {"next_elapse", "service", "name", "tag", "seen_at", "row", "gone_future"}
_SNAPSHOT = {}
_CACHE = {"at": 0.0, "rows": []}
_JOURNAL_CURSOR = 0


def _reset_for_tests():
    global _JOURNAL_CURSOR
    _SNAPSHOT.clear()
    _CACHE.update(at=0.0, rows=[])
    _JOURNAL_CURSOR = 0
    try:
        from .shell_jobs import _reset_transcript_reservations
        _reset_transcript_reservations()
    except Exception:
        pass


def _run(argv, runner=None):
    """Command output, or None when the read itself failed (distinct from an
    empty-but-successful answer, so failures never masquerade as absence)."""
    fake_output = runner  # the test seam returns text; it starts no child process
    if fake_output is not None:
        return fake_output(argv)
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _stamp(text):
    """A systemd timestamp ("Fri 2026-12-11 04:00:05 KST" or "-") to epoch, local."""
    text = (text or "").strip()
    if not text or text == "-":
        return None
    parts = text.rsplit(" ", 1)
    if len(parts) == 2 and parts[1].isalpha():
        text = parts[0]
    try:
        return time.mktime(time.strptime(text, "%a %Y-%m-%d %H:%M:%S"))
    except (ValueError, OverflowError):
        return None


def _label(text, fallback):
    """(row name, tag): the name is always the (truncated) unit base name —
    never description text, which can carry anything. The description is read
    only to lift out a ``[tag]`` attribution marker; it is not stored."""
    tag = None
    match = _MARKER.search(text or "")
    if match:
        tag = match.group(1)
    return fallback[:48], tag


def _show(units, props, runner):
    """One ``systemctl show`` for many units -> {unit: {prop: value{}}}, {} on failure."""
    if not units:
        return {}
    out = _run(["systemctl", "--user", "show", *units,
                *(f"-p{p}" for p in props), "--no-pager"], runner)
    if out is None:
        return {}
    blocks, current = {}, None
    for line in out.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key == "Id":
            current = value.strip()
            blocks[current] = {}
        if current is not None:
            blocks[current][key] = value.strip()
    return blocks


def _journal_outcome(service, since_epoch, runner):
    """ran / failed / unknown for a vanished transient unit, from its journal.
    A start line alone proves an attempt, not an outcome."""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(max(0, since_epoch - 300)))
    out = _run(["journalctl", "--user", "-u", service, "--since", stamp,
                "--no-pager", "-n", "60"], runner)
    if out is None:
        return "unknown"
    finished = failed = False
    for line in out.splitlines():
        if f"Finished {service}" in line:
            finished = True
        if "Failed with result" in line or "Main process exited" in line:
            bad = _FAIL_STATUS.search(line)
            if "Failed with result" in line or (bad and int(bad.group(1)) != 0):
                failed = True
    if failed:
        return "failed"
    return "ran" if finished else "unknown"


def _row(rid, name, state, at, tag, source, evidence, owner=None):
    return {"id": rid, "name": name, "state": state, "at": at, "tag": tag,
            "owner": owner, "source": source, "evidence": evidence,
            "failed": state == "failed"}


def _service_state(props):
    """ran only on Result=success with ExecMainStatus 0; failed on a reported
    failure; anything unread stays unknown."""
    result, status = props.get("Result"), props.get("ExecMainStatus")
    if result == "success" and status == "0":
        return "ran"
    if result not in (None, "", "success") or status not in (None, "", "0"):
        return "failed"
    return "unknown"


def _systemd_rows(now, runner):
    """(rows, read_ok). On a failed list read, (None, False): the caller keeps
    the previous rows instead of classifying anything from an absence."""
    timers_text = _run(["systemctl", "--user", "list-timers", "--all", "--plain",
                        "--no-pager"], runner)
    if timers_text is None:
        return None, False
    units, line_next, line_last = [], {}, {}
    for line in timers_text.splitlines():
        match = _TIMER_LINE.search(line)
        if not match or match.group(1) in units:
            continue
        units.append(match.group(1))
        # NEXT and LAST lead the line as wall-clock stamps (each "-" when none):
        # monotonic timers carry no wall-clock NextElapseUSec, and a show reply
        # can omit LastTriggerUSec, so the listing's own stamps are the fallback.
        stamps = re.findall(r"[A-Z][a-z]{2} \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [A-Z]+",
                            line[:match.start()])
        first = line[:match.start()].strip().split()[:1]
        if first and first[0] != "-":
            if stamps:
                line_next[match.group(1)] = _stamp(stamps[0])
            if len(stamps) > 1:
                line_last[match.group(1)] = _stamp(stamps[1])
        elif stamps:
            line_last[match.group(1)] = _stamp(stamps[0])
    props = _show(units, ("Id", "Description", "Unit", "LastTriggerUSec", "NextElapseUSec",
                          "FragmentPath"), runner)
    fired_services = [p["Unit"] for u, p in props.items()
                      if p.get("Unit") and _stamp(p.get("LastTriggerUSec"))]
    svc_props = _show(sorted(set(fired_services)), ("Id", "Result", "ExecMainStatus"), runner)
    rows = []
    for unit in units:
        found = props.get(unit)
        if found is None or "FragmentPath" not in found:
            continue        # unreadable classification this pass: withhold the row
        fragment = found.get("FragmentPath") or ""
        if fragment.startswith(_SYSTEM_FRAGMENTS):
            _SNAPSHOT.pop(unit, None)
            continue        # a package/system unit is no session's reservation
        service = found.get("Unit") or (unit[:-len(".timer")] + ".service")
        description = found.get("Description") or ""
        base = unit[:-len(".timer")] if unit.endswith(".timer") else unit
        name, tag = _label("" if description == unit else description, base)
        nxt = _stamp(found.get("NextElapseUSec")) or line_next.get(unit)
        last = _stamp(found.get("LastTriggerUSec")) or line_last.get(unit)
        # A unit standing in the listing again is present, whatever its earlier
        # disappearance recorded: the gone-future suspicion is cleared.
        _SNAPSHOT[unit] = {"next_elapse": nxt, "service": service, "name": name,
                           "tag": tag, "seen_at": now, "gone_future": False}
        row = None
        if nxt is not None and nxt > now:
            row = _row(unit, name, "scheduled", nxt, tag, "systemd",
                       "systemd 타이머 · 다음 실행 대기")
        elif last is not None and now - last <= RETENTION_S:
            state = _service_state(svc_props.get(service) or {})
            row = _row(unit, name, state, last, tag, "systemd",
                       "systemd 서비스 결과")
        elif nxt is not None and nxt <= now:
            row = _row(unit, name, "unknown", nxt, tag, "systemd",
                       "시각은 지났으나 실행 기록 없음")
        elif last is None and nxt is None:
            row = _row(unit, name, "unknown", None, tag, "systemd",
                       "다음 실행을 읽지 못함")
        if row is not None:
            _SNAPSHOT[unit]["row"] = row
            rows.append(row)
    # Vanished units the snapshot knew: fired, cancelled-suspected, or unknown.
    # Only a successful list read reaches here, so absence is real evidence.
    # Each emitted row is also stored as the unit's last row, so a later failed
    # read replays the state actually last shown (never an older scheduled).
    vanished = []
    for unit, snap in list(_SNAPSHOT.items()):
        if unit in units:
            continue
        nxt = snap.get("next_elapse")
        if nxt is None or now - nxt > RETENTION_S:
            _SNAPSHOT.pop(unit, None)
            continue
        vanished.append((unit, snap))
    # A journal lookup is spent only on a unit whose outcome is still open: a
    # ran/failed already read stays as read (R4 review: rotating lookups over
    # settled units turned them back to unknown). The open ones rotate across
    # passes, so the units past this pass's five are first in line next time.
    global _JOURNAL_CURSOR
    open_units = [unit for unit, snap in vanished
                  if not snap.get("gone_future") and snap["next_elapse"] <= now
                  and (snap.get("row") or {}).get("state") not in ("ran", "failed")]
    lookups = set()
    if open_units:
        start = _JOURNAL_CURSOR % len(open_units)
        lookups = set((open_units[start:] + open_units[:start])[:JOURNAL_BUDGET])
        _JOURNAL_CURSOR += JOURNAL_BUDGET
    for unit, snap in vanished:
        nxt = snap["next_elapse"]
        previous = snap.get("row") or {}
        if snap.get("gone_future") or nxt > now:
            # Seen gone while its elapse was still future: it stays cancelled-suspected
            # even after that elapse passes with no journal trace.
            snap["gone_future"] = True
            row = _row(unit, snap["name"], "cancelled", nxt, snap.get("tag"),
                       "systemd", "예정으로 본 뒤 사라짐(취소로 보임)")
        elif previous.get("state") in ("ran", "failed"):
            row = previous
        else:
            state = (_journal_outcome(snap.get("service") or "", nxt, runner)
                     if unit in lookups else "unknown")
            row = _row(unit, snap["name"], state, nxt, snap.get("tag"), "systemd",
                       "journal에서 종료 확인" if state == "ran"
                       else "journal 실패 확인" if state == "failed"
                       else "시각은 지났으나 실행 결과 미확인")
        snap["row"] = row
        rows.append(dict(row))
    return rows, True


def collect(now=None, runner=None):
    """Every scheduled row now visible. ``runner`` is the test seam; in
    production a 20-second in-process cache bounds the systemctl calls
    (an empty result is cached too)."""
    now = time.time() if now is None else now
    if runner is None and now - _CACHE["at"] < CACHE_S:
        return [dict(row) for row in _CACHE["rows"]]
    rows = []
    try:
        sys_rows, read_ok = _systemd_rows(now, runner)
    except Exception:
        sys_rows, read_ok = None, False
    if read_ok:
        rows += sys_rows
    else:
        # The list read failed: keep the previous systemd rows as they stood.
        rows += [dict(snap["row"]) for snap in _SNAPSHOT.values() if snap.get("row")]
    # Transcript evidence (12-14 R2): a markerless systemd timer whose creating
    # `systemd-run` command succeeded in exactly one session's transcript
    # belongs to that session; two sessions naming the same unit leave it
    # unattributed.
    try:
        unit_owners = transcript_unit_owners()
    except Exception:
        unit_owners = {}
    for row in rows:
        if row["source"] == "systemd" and not row.get("owner") and not row.get("tag"):
            owners = unit_owners.get(row["id"]) or ()
            if len(owners) == 1:
                row["owner"] = next(iter(owners))
                row["evidence"] = row["evidence"] + " · transcript systemd-run"
    # Upcoming first by elapse, then what already fired or failed, newest first;
    # a row whose time could not be read sorts last within its state, never
    # breaking the comparison for the others.
    rank = {"scheduled": 0, "cancelled": 1, "ran": 2, "failed": 2, "unknown": 3}

    def sort_key(r):
        rk = rank.get(r["state"], 3)
        at = r.get("at")
        return (rk, at is None, (at or 0) if rk < 2 else -(at or 0), r["name"])

    rows.sort(key=sort_key)
    if runner is None:
        _CACHE.update(at=now, rows=[dict(row) for row in rows])
    return rows


def unattributed(rows, known_tags=()):
    """Rows no producer could tie to a session (no owner, tag unknown/absent)."""
    known = set(known_tags)
    return [row for row in rows if not row.get("owner") and row.get("tag") not in known]
