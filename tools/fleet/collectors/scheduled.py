"""Scheduled work a session left behind, read-only (12-14, the person's 12-11 ask).

Rows for systemd user timers (persistent units and transient ``systemd-run``
ones), ``at`` spool jobs, crontab comment lines and hearting's own peer watches.
Nothing here creates, changes or runs a timer: every source is read, and the
tests drive it with fake ``systemctl``/``journalctl`` output only.

State words are evidence-bound: a fired transient unit is gone from systemd, so
its row survives on this collector's snapshot (24h) plus its journal lines; a
unit that vanishes before its elapse is only "취소로 보임" (cancelled-suspected),
never a claimed cancel. A reservation row is evidence a run was attempted,
never that the underlying work finished.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path

from .shell_jobs import command_summary, transcript_reservations

RETENTION_S = 24 * 3600
CACHE_S = 20.0
STATES = ("scheduled", "ran", "failed", "cancelled", "unknown")

_MARKER = re.compile(r"\[([A-Za-z0-9_-]{1,16})\]")
_TIMER_LINE = re.compile(r"([A-Za-z0-9_.@-]+\.timer)\s+([A-Za-z0-9_.@-]+\.service)\s*$")
_FAIL_STATUS = re.compile(r"status=(\d+)/")
_MONTHS = {name: i + 1 for i, name in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"))}
_DOWS = {name: i for i, name in enumerate(("SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"))}

# unit -> {"next_elapse", "service", "name", "tag", "source", "seen_at"}
_SNAPSHOT = {}
_CACHE = {"at": 0.0, "rows": []}


def _reset_for_tests():
    _SNAPSHOT.clear()
    _CACHE.update(at=0.0, rows=[])
    try:
        from .shell_jobs import _reset_transcript_reservations
        _reset_transcript_reservations()
    except Exception:
        pass


def _run(argv, runner=None):
    if runner is not None:
        return runner(argv)
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout or ""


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
    """The display name: the description through the shell redaction, marker
    stripped (the tag travels in its own field), else the unit base name."""
    tag = None
    match = _MARKER.search(text or "")
    if match:
        tag = match.group(1)
        text = (text[:match.start()] + text[match.end():]).strip(" ·:-")
    name = command_summary(text) if text else None
    return (name or fallback), tag


def _show(units, props, runner):
    """One ``systemctl show`` for many units -> {unit: {prop: value}}."""
    if not units:
        return {}
    out = _run(["systemctl", "--user", "show", *units,
                *(f"-p{p}" for p in props), "--no-pager"], runner)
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
    """ran / failed / unknown for a vanished transient unit, from its journal."""
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(max(0, since_epoch - 300)))
    out = _run(["journalctl", "--user", "-u", service, "--since", stamp,
                "--no-pager", "-n", "60"], runner)
    started = failed = False
    for line in out.splitlines():
        if "Started " in line or "Starting " in line:
            started = True
        if "Failed with result" in line or "Main process exited" in line:
            bad = _FAIL_STATUS.search(line)
            if "Failed with result" in line or (bad and int(bad.group(1)) != 0):
                failed = True
    if failed:
        return "failed"
    return "ran" if started else "unknown"


def _systemd_rows(now, runner):
    timers_text = _run(["systemctl", "--user", "list-timers", "--all", "--plain",
                        "--no-pager"], runner)
    units, line_next = [], {}
    for line in timers_text.splitlines():
        match = _TIMER_LINE.search(line)
        if not match or match.group(1) in units:
            continue
        units.append(match.group(1))
        prefix = line[:match.start()].strip().split()
        # NEXT leads the line ("Mon 2026-12-14 08:00:00 KST ...", or "-" when none):
        # monotonic timers carry no wall-clock NextElapseUSec, so this is their elapse.
        if prefix and prefix[0] != "-":
            line_next[match.group(1)] = _stamp(" ".join(prefix[:4]))
    props = _show(units, ("Id", "Description", "Unit", "LastTriggerUSec", "NextElapseUSec",
                          "FragmentPath"), runner)
    fired_services = [p["Unit"] for u, p in props.items()
                      if p.get("Unit") and _stamp(p.get("LastTriggerUSec"))]
    svc_props = _show(sorted(set(fired_services)), ("Id", "Result", "ExecMainStatus"), runner)
    rows = []
    for unit in units:
        found = props.get(unit) or {}
        # A package/system unit (its fragment lives under /usr, /etc or /lib) is no
        # session's reservation: it shows nowhere. User units and transient units
        # (no fragment, or under the runtime dir) are the only ones handled.
        fragment = found.get("FragmentPath") or ""
        if fragment.startswith(("/usr/", "/etc/", "/lib/")):
            _SNAPSHOT.pop(unit, None)
            continue
        service = found.get("Unit") or (unit[:-len(".timer")] + ".service")
        description = found.get("Description") or ""
        base = unit[:-len(".timer")] if unit.endswith(".timer") else unit
        name, tag = _label("" if description == unit else description, base)
        nxt = _stamp(found.get("NextElapseUSec")) or line_next.get(unit)
        last = _stamp(found.get("LastTriggerUSec"))
        _SNAPSHOT[unit] = {"next_elapse": nxt, "service": service, "name": name,
                           "tag": tag, "seen_at": now}
        if nxt is not None and nxt > now:
            rows.append(_row(unit, name, "scheduled", nxt, tag, "systemd",
                             "systemd 타이머 · 다음 실행 대기"))
        elif last is not None and now - last <= RETENTION_S:
            svc = svc_props.get(service) or {}
            failed = svc.get("Result") not in (None, "", "success")
            rows.append(_row(unit, name, "failed" if failed else "ran", last, tag,
                             "systemd", "systemd 서비스 결과" + (f" ({svc.get('Result')})" if failed else "")))
    # Vanished units the snapshot knew: fired, cancelled-suspected, or unknown.
    for unit, snap in list(_SNAPSHOT.items()):
        if unit in units:
            continue
        nxt = snap.get("next_elapse")
        if nxt is None:
            _SNAPSHOT.pop(unit, None)
            continue
        if now - nxt > RETENTION_S:
            _SNAPSHOT.pop(unit, None)
            continue
        if snap.get("gone_future") or nxt > now:
            # Seen gone while its elapse was still future: it stays cancelled-suspected
            # even after that elapse passes with no journal trace.
            snap["gone_future"] = True
            rows.append(_row(unit, snap["name"], "cancelled", nxt, snap.get("tag"),
                             "systemd", "예정으로 본 뒤 사라짐(취소로 보임)"))
        else:
            state = _journal_outcome(snap.get("service") or "", nxt, runner)
            rows.append(_row(unit, snap["name"], state, nxt, snap.get("tag"), "systemd",
                             "journal에서 실행 확인" if state != "unknown"
                             else "시각은 지났으나 journal 증거 없음"))
    return rows


def _row(rid, name, state, at, tag, source, evidence, owner=None):
    return {"id": rid, "name": name, "state": state, "at": at, "tag": tag,
            "owner": owner, "source": source, "evidence": evidence,
            "failed": state == "failed"}


def _cron_row(observed, now):
    """A transcript-observed Claude cron/wakeup reservation as a panel row."""
    if observed.get("kind") == "cron":
        at = _cron_next(observed.get("spec") or "", now)
        evidence = "Claude CronCreate (transcript)"
        state = "scheduled"
    else:
        at = observed.get("at")
        state = "scheduled" if at is None or at > now else "ran"
        evidence = "Claude ScheduleWakeup (transcript)"
    return _row(f"cron:{observed.get('key')}", observed.get("name") or "CronCreate",
                state, at, None, "cron", evidence, owner=observed.get("owner"))


def _cron_field(spec, lo, hi, names=None):
    values = set()
    for part in spec.split(","):
        part = part.upper()
        if names:
            for known, number in names.items():
                part = part.replace(known, str(number))
        step = 1
        if "/" in part:
            part, raw_step = part.split("/", 1)
            try:
                step = max(1, int(raw_step))
            except ValueError:
                return None
        if part == "*":
            start, stop = lo, hi
        elif "-" in part:
            try:
                start, stop = (int(x) for x in part.split("-", 1))
            except ValueError:
                return None
        else:
            try:
                start = stop = int(part)
            except ValueError:
                return None
        if start < lo or stop > hi or start > stop:
            return None
        values.update(range(start, stop + 1, step))
    return values or None


def _cron_next(spec, now):
    """Next elapse of a 5-field cron spec within 8 days, or None if unparsed."""
    fields = spec.split()
    if len(fields) != 5:
        return None
    minute = _cron_field(fields[0], 0, 59)
    hour = _cron_field(fields[1], 0, 23)
    dom = _cron_field(fields[2], 1, 31)
    month = _cron_field(fields[3], 1, 12, _MONTHS)
    dow = _cron_field(fields[4], 0, 7, _DOWS)
    if None in (minute, hour, dom, month, dow):
        return None
    dow = {d % 7 for d in dow}
    dom_open, dow_open = len(dom) >= 31, len(dow) >= 7
    start = int(now // 60 * 60) + 60
    for epoch in range(start, start + 8 * 86400, 60):
        t = time.localtime(epoch)
        if t.tm_min not in minute or t.tm_hour not in hour or t.tm_mon not in month:
            continue
        dom_hit, dow_hit = t.tm_mday in dom, (t.tm_wday + 1) % 7 in dow
        if dom_open and dow_open:
            day_hit = True
        elif dom_open:
            day_hit = dow_hit
        elif dow_open:
            day_hit = dom_hit
        else:                                   # both restricted: either matches (cron rule)
            day_hit = dom_hit or dow_hit
        if day_hit:
            return float(epoch)
    return None


def _crontab_rows(now, text):
    if text is None:
        return []
    rows, pending = [], []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            pending.append(stripped[1:].strip())
            continue
        if not stripped:
            continue
        if re.match(r"[A-Za-z_][A-Za-z0-9_]*=", stripped):
            continue                            # an env assignment: the comment above still names the next job
        spec = " ".join(stripped.split()[:5])
        # Only a commented job is a row: a bare crontab line is the user's system
        # schedule, not a session's reservation, and its command is never read.
        if len(spec.split()) == 5 and pending:
            label = " ".join(pending)
            name, tag = _label(label, "crontab")
            rows.append(_row(f"crontab:{len(rows)}", name, "scheduled",
                             _cron_next(spec, now), tag, "crontab",
                             "crontab 주석 · 명령은 읽지 않음"))
        pending = []
    return rows


def _at_rows(now, at_dir):
    rows = []
    base = Path(at_dir) if at_dir else None
    if base is None or not base.is_dir():
        return rows
    for entry in sorted(base.iterdir()):
        if not entry.is_file():
            continue
        try:
            first = entry.read_text(encoding="utf-8", errors="replace").splitlines()[:1]
            at = float(first[0]) if first else None
        except (OSError, ValueError):
            at = None
        rows.append(_row(f"at:{entry.name}", f"at {entry.name}", "scheduled",
                         at, None, "at", "at spool · 소유 세션 근거 없음"))
    return rows


def _watch_root_default():
    env = os.environ.get("HEARTING_PEER_WATCH_ROOT")
    if env:
        return Path(env)
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    for candidate in (state / "hearting" / "dispatch" / "peer-watches",
                      state / "hearting" / "peer-watches"):
        if candidate.is_dir():
            return candidate
    return state / "hearting" / "dispatch" / "peer-watches"


def _watch_rows(root, now=None):
    now = time.time() if now is None else now
    rows = []
    base = Path(root) if root else _watch_root_default()
    if not base.is_dir():
        return rows
    for arm_path in sorted(base.glob("*.json")):
        stem = arm_path.name[:-len(".json")]
        if stem.endswith((".receipt", ".ack", ".observation")):
            continue
        try:
            arm = json.loads(arm_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(arm, dict):
            continue
        steward = arm.get("steward") if isinstance(arm.get("steward"), dict) else {}
        harness, sid = steward.get("harness"), steward.get("session_id")
        owner = (harness, sid) if isinstance(harness, str) and isinstance(sid, str) and sid else None
        target = arm.get("target") if isinstance(arm.get("target"), str) else ""
        if not target:
            agent = arm.get("agent") if isinstance(arm.get("agent"), dict) else {}
            target = agent.get("name") or ""
        name = command_summary(f"peer 감시 · {target}") if target else "peer 감시"
        receipt_state, at = None, None
        receipt_path = base / f"{stem}.receipt.json"
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            receipt_state = receipt.get("state") if isinstance(receipt, dict) else None
            at = receipt_path.stat().st_mtime
        except (OSError, ValueError):
            pass
        if at is None:
            try:
                at = arm_path.stat().st_mtime
            except OSError:
                at = None
        if at is not None and now - at > RETENTION_S:
            continue        # an old arm file is history, not a standing watch
        done = receipt_state in ("idle", "done", "blocked")
        rows.append(_row(f"watch:{stem}", name or "peer 감시",
                         "ran" if done else "scheduled", at, None, "watch",
                         "peer watch 통지됨" if done else "peer watch 감시 중",
                         owner=owner))
    return rows


def collect(now=None, runner=None, watch_root=None, crontab=False, at_dir=None):
    """Every scheduled row now visible. ``runner``/texts are the test seam; in
    production a 20-second in-process cache bounds the systemctl calls."""
    now = time.time() if now is None else now
    if runner is None and now - _CACHE["at"] < CACHE_S and _CACHE["rows"]:
        return [dict(row) for row in _CACHE["rows"]]
    rows = []
    try:
        rows += _systemd_rows(now, runner)
    except Exception:
        pass
    try:
        text = None
        if crontab is True:
            text = _run(["crontab", "-l"], runner) or None
        elif isinstance(crontab, str):
            text = crontab
        rows += _crontab_rows(now, text)
    except Exception:
        pass
    try:
        rows += _at_rows(now, at_dir if at_dir is not None
                         else f"/var/spool/cron/atjobs/{os.environ.get('USER') or ''}")
    except Exception:
        pass
    try:
        rows += _watch_rows(watch_root, now)
    except Exception:
        pass
    # Transcript evidence (12-14 R2): a markerless systemd timer whose creating
    # `systemd-run` command sits in exactly one session's transcript belongs to
    # that session; two sessions naming the same unit leave it unattributed.
    # CronCreate/ScheduleWakeup rows observed in transcripts join directly.
    try:
        unit_owners, cron_rows = transcript_reservations(now)
    except Exception:
        unit_owners, cron_rows = {}, []
    for row in rows:
        if row["source"] == "systemd" and not row.get("owner") and not row.get("tag"):
            owners = unit_owners.get(row["id"]) or ()
            if len(owners) == 1:
                row["owner"] = next(iter(owners))
                row["evidence"] = row["evidence"] + " · transcript systemd-run"
    for observed in cron_rows:
        rows.append(_cron_row(observed, now))
    # Upcoming first by elapse, then what already fired or failed, newest first.
    rank = {"scheduled": 0, "cancelled": 1, "ran": 2, "failed": 2, "unknown": 3}
    rows.sort(key=lambda r: (rank.get(r["state"], 3),
                             r["at"] if rank.get(r["state"], 3) < 2 else -(r["at"] or 0),
                             r["name"]))
    if runner is None:
        _CACHE.update(at=now, rows=[dict(row) for row in rows])
    return rows


def unattributed(rows, known_tags=()):
    """Rows no producer could tie to a session (no owner, tag unknown/absent)."""
    known = set(known_tags)
    return [row for row in rows if not row.get("owner") and row.get("tag") not in known]
