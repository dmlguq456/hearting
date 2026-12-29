"""Read-only view of the sync wrappers' shared ``<job>.status`` copies.

The OneDrive wrappers (``bisync-guard.sh``, ``artifact-backup.sh``) write one ``key=value`` file per
job into a shared directory. This collector only reads it: it never writes, deletes or calls a
remote. The jobs judged are the scheduled jobs of the setting joined with the files found, so a
scheduled job whose file never appeared is still shown (``unobserved``) instead of vanishing --
the silence that let a stalled backup go unseen for weeks.
"""
import os
import stat
import time

MAX_BYTES = 64 * 1024
MAX_JOBS = 32
BUDGET_SECONDS = 1.0  # the whole collection; what is not read in time shows as unreadable, never as fine
DETAIL_LIMIT = 200
GRACE_SECONDS = 300
DEFAULT_INTERVAL_SECONDS = 3600  # a switched-off job with no interval is judged "recent" within 2x this + grace
_KEYS = ("job", "state", "run_id", "started_at", "updated_at", "last_success_at",
         "consecutive_skips", "stale", "alert", "long_run", "recovered", "alert_file", "detail")
_STATES = ("running", "ok", "failed", "alert-failed", "unknown")
# Worst first: the one pinned warning is the first of these that any job has.
SEVERITY = ("alert", "unobserved", "unreadable", "gap", "warn")


def _epoch(value):
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _read_file(path):
    """The ``key=value`` fields of one regular, non-linked, small file; ValueError otherwise."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ValueError("unreadable") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            raise ValueError("not a small regular file")
        raw = os.read(fd, MAX_BYTES + 1)
    except OSError as exc:
        raise ValueError("unreadable") from exc
    finally:
        os.close(fd)
    if len(raw) > MAX_BYTES:
        raise ValueError("too large")
    try:
        text = raw.decode("utf-8")
    except UnicodeError as exc:
        raise ValueError("not text") from exc
    fields = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in _KEYS:
            fields[key] = value.strip()
    if not fields.get("state") or fields["state"] not in _STATES:
        raise ValueError("no valid state")
    return fields


def _judge(name, fields, spec, now, *, unreadable=False, reason=None):
    """One job's row. ``fields`` is None when no file exists; the first rule that fits decides."""
    spec = spec or {}
    scheduled = spec.get("scheduled", True) if spec else None
    interval = spec.get("interval_seconds")
    fields = fields or {}
    updated = _epoch(fields.get("updated_at"))
    row = {"job": name, "level": "none", "state": fields.get("state"),
           "alert": fields.get("alert"), "alert_file": fields.get("alert_file"),
           "detail": (fields.get("detail") or "")[:DETAIL_LIMIT],
           "started_at": _epoch(fields.get("started_at")), "last_observed_at": updated,
           "last_success_at": _epoch(fields.get("last_success_at")),
           "scheduled": scheduled, "interval_seconds": interval,
           "stale": fields.get("stale") == "1", "recovered": fields.get("recovered") == "1"}
    if reason:
        row["reason"] = reason
    switched_off = bool(spec) and spec.get("scheduled") is False
    if switched_off and fields and not unreadable and updated is not None \
            and now - updated <= 2 * (interval or DEFAULT_INTERVAL_SECONDS) + GRACE_SECONDS:
        # Switched off in the setting but its status file is still being refreshed: it is really
        # running, so it must not read as "paused". The normal rules below judge it.
        row["scheduled_mismatch"] = True
        switched_off = False
    # A switched-off job is not expected to run, so silence (no file, unreadable, a gap) stays
    # "paused"; a failure, stall or uncleared remote alert written in its file still warns.
    if unreadable:
        row["level"] = "paused" if switched_off else "unreadable"
    elif not fields:
        row["level"] = "paused" if switched_off else "unobserved"
    elif row["stale"] or fields.get("state") in ("failed", "alert-failed", "unknown"):
        row["level"] = "alert"
    elif not switched_off and interval and updated is not None and now - updated > 2 * interval + GRACE_SECONDS:
        row["level"] = "gap"
    elif fields.get("state") == "ok" and fields.get("alert") == "clear-failed":
        row["level"] = "warn"
    elif switched_off:
        row["level"] = "paused"
    elif fields.get("state") == "running":
        row["level"] = "running"
    return row


def collect(setting, now, *, clock=time.monotonic, budget=BUDGET_SECONDS):
    """``{"state", "jobs", "observed_at"}`` for a sync setting; ``state`` is ``success``,
    ``failed`` (the directory could not be read in time), ``unconfigured`` or ``invalid``.
    ``truncated`` counts job names left out past ``MAX_JOBS``. The whole collection has one time
    budget (``clock`` is injectable for tests); work left when it ends is ``unreadable``
    with reason ``time-budget``."""
    state = (setting or {}).get("state")
    if state != "configured":
        out = {"state": state if state in ("unconfigured", "invalid") else "invalid",
               "jobs": [], "observed_at": now}
        if (setting or {}).get("reason"):
            out["reason"] = setting["reason"]
        return out
    specs = setting.get("jobs") or {}
    directory = setting["dir"]
    deadline = clock() + budget
    try:
        found = []
        with os.scandir(directory) as entries:
            for entry in entries:
                if clock() > deadline:
                    jobs = [_judge(name, None, spec, now, unreadable=True, reason="time-budget")
                            for name, spec in sorted(specs.items())]
                    return {"state": "failed", "jobs": jobs, "observed_at": now, "reason": "time-budget"}
                if entry.name.endswith(".status") and len(entry.name) > len(".status"):
                    found.append(entry.name[:-len(".status")])
        found.sort()
    except OSError as exc:
        # The directory itself cannot be read: every scheduled job is unread, none is called fine.
        jobs = [_judge(name, None, spec, now, unreadable=True) for name, spec in sorted(specs.items())]
        return {"state": "failed", "jobs": jobs, "observed_at": now, "reason": type(exc).__name__}
    every = sorted(set(specs) | set(found))
    names = every[:MAX_JOBS]
    jobs = []
    for name in names:
        spec = specs.get(name)
        if clock() > deadline:
            jobs.append(_judge(name, None, spec, now, unreadable=True, reason="time-budget"))
            continue
        if name not in found:
            jobs.append(_judge(name, None, spec, now))
            continue
        try:
            fields = _read_file(os.path.join(directory, name + ".status"))
        except ValueError:
            jobs.append(_judge(name, None, spec, now, unreadable=True))
            continue
        jobs.append(_judge(name, fields, spec, now))
    out = {"state": "success", "jobs": jobs, "observed_at": now}
    if len(every) > len(names):
        out["truncated"] = len(every) - len(names)
    return out


def summarize(jobs):
    """Counts by what the SYSTEM row shows: ok, running, warn (every warning level), unobserved, paused."""
    counts = {"ok": 0, "running": 0, "warn": 0, "unobserved": 0, "paused": 0}
    for job in jobs or ():
        level = job.get("level")
        if level == "none":
            counts["ok"] += 1
        elif level == "running":
            counts["running"] += 1
        elif level == "unobserved":
            counts["unobserved"] += 1
        elif level == "paused":
            counts["paused"] += 1
        elif level in SEVERITY:
            counts["warn"] += 1
    return counts


def worst(jobs):
    """``(job, others)``: the most severe warning row and how many other warning rows exist."""
    warned = [job for job in jobs or () if job.get("level") in SEVERITY]
    if not warned:
        return None, 0
    warned.sort(key=lambda job: (SEVERITY.index(job["level"]), job.get("job") or ""))
    return warned[0], len(warned) - 1
