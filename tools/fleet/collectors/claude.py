"""Claude Code enrichment — passive, read-only (01_tap_mechanics.md §1).

Two on-disk sources per session:
  1. ~/.claude/sessions/<pid>.json  — native claude file: sessionId, status(idle/shell/busy),
     name, cwd. No model/tokens/rate-limit here.
  2. ~/.claude/.statusline/<sid>.json — per-session statusline tap (§5, written by
     statusline.sh). Session telemetry: model, effort, context%, cost. Account
     quota comes only from the current-credential usage cache.
     Absent until §5 has run for that session → those cells stay '—' (graceful).

Current identity joins the native registry/tap, exact foreground pane and recorded
continuity before loading any telemetry. Liveness reads only that identity's transcript,
falling back to the matching registry's statusUpdatedAt.
"""
import datetime
import json
import math
import os
import re
import sys

from . import procscan
from .. import session_registry
from ..model import ContextEvidence, SubAgent
from . import shell_jobs

# The one projects-dir encoder lives in the harness utilities/, which the
# dispatch collector already puts on sys.path the same way.
_UTILITIES = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "..", "utilities")
if os.path.normpath(_UTILITIES) not in map(os.path.normpath, sys.path):
    sys.path.insert(0, os.path.normpath(_UTILITIES))
from claude_project_dir import encode_project_dir  # noqa: E402
from claude_process_identity import tap_claim_index, tap_sids_by_pid  # noqa: E402


def _home():
    """Runtime config home (projects/sessions/.statusline) — Claude Code config dir."""
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")


def _enc_cwd(cwd):
    return encode_project_dir(cwd)


def _mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def _newest_transcript_path(home, cwd, sid):
    """Transcript path for liveness/title extraction: `<sid>.jsonl` when the session id
    is known; absent identity never borrows a neighbor in the project dir. Shared by
    mtime and ai-title lookups so both use the same exact path.

    A known sid whose transcript is MISSING returns None instead of falling back:
    borrowing the newest neighbor .jsonl stamps another same-cwd session's fresh
    mtime/title onto this row (observed 2026-07-15: a 33h-old orphaned Orca-relay
    session rendered as just-active with a stolen title). mtime then degrades to
    the session file's statusUpdatedAt in enrich()."""
    if not cwd:
        return None
    proj = os.path.join(home, "projects", _enc_cwd(cwd))
    if sid:
        p = os.path.join(proj, sid + ".jsonl")
        if _mtime(p) is not None:
            return p
        # A resumed session can work elsewhere than the process launch directory.
        # Only its exact, unique transcript may supply the directory/telemetry.
        if isinstance(sid, str) and os.path.basename(sid) == sid:
            import glob
            paths = glob.glob(os.path.join(home, "projects", "*", glob.escape(sid) + ".jsonl"))
            return paths[0] if len(paths) == 1 else None
    return None


def ai_title_for_session(sid, home=None):
    """The transcript's own `ai-title` for one session id, or ``None``.

    The board's title ladder is: fresh sidecar → this → registry name → slug
    (`enrich` steps 3a/3b). The herdr pane header used to stop at the sidecar, so a
    session whose title worker had failed showed a full title on the board and NOTHING in
    its pane — two ladders for one value (measured 2026-09-10: `[6b]`/`[15]` had
    `summary_failures: 3` and an empty sidecar title while the board read their titles
    straight out of the transcript). `_tail_ai_title` stays the one definition of what an
    ai-title is; this only locates the file for a caller that has an id and no cwd.

    Located by globbing `<sid>.jsonl` rather than deriving the project directory from a
    cwd: the filename IS the session id, so there is nothing to guess and no neighbor
    transcript to borrow by accident.
    """
    if not sid or not isinstance(sid, str):
        return None
    import glob as _glob
    base = home or _home()
    for path in _glob.glob(os.path.join(base, "projects", "*", sid + ".jsonl")):
        title = _tail_ai_title(path)
        if title:
            return title
    return None


def _newest_transcript_mtime(home, cwd, sid):
    path = _newest_transcript_path(home, cwd, sid)
    return _mtime(path) if path else None


_TITLE_JUNK_RE = re.compile(r"^(new session\b|\d{4}-\d{2}-\d{2}[t ]\d{2}:\d{2})", re.IGNORECASE)


def _file_identity(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


_TAIL_BOUNDARY_BYTES = 4096


class _TailCursor:
    """Where a line-by-line read of an append-only transcript stopped, so the next read takes
    only the appended bytes. ``identity`` is the exact stat identity (dev, ino, size, mtime_ns,
    ctime_ns) of the file read, ``boundary`` the consumed bytes just before ``offset``."""
    __slots__ = ("identity", "offset", "boundary")

    def __init__(self, identity, offset=0, boundary=b""):
        self.identity, self.offset, self.boundary = identity, offset, boundary

    @classmethod
    def resume(cls, f, prior):
        """At ``prior``'s offset when the open file only grew since, else at the start: another
        file, a shrunk one, a same-size rewrite, or other bytes before the offset. A rewrite
        further back that also grew the file is outside the append-only contract."""
        identity = _file_identity(os.fstat(f.fileno()))
        if prior and identity[:2] == prior.identity[:2] and identity[2] > prior.identity[2]:
            f.seek(prior.offset - len(prior.boundary))
            if f.read(len(prior.boundary)) == prior.boundary:
                return cls(identity, prior.offset, prior.boundary)
        return cls(identity)

    def lines(self, f):
        """Raw complete lines from the offset on; an unfinished last line waits for the next read."""
        f.seek(self.offset)
        for line in f:
            if not line.endswith(b"\n"):
                return
            self.offset += len(line)
            self.boundary = (self.boundary + line)[-_TAIL_BOUNDARY_BYTES:]
            yield line


_TITLE_CACHE = {}   # path -> (_TailCursor, title) — an unchanged transcript is not read again


def _tail_ai_title(path, chunk=8192):
    """Last `ai-title` line's aiTitle value. The first read scans backward from EOF in growing
    windows (chunk, ×8 each step) until an ai-title line is seen or the whole file
    is covered. Long sessions keep appending messages after the title lines, so a
    fixed tail window misses them (observed titles can sit 31–100KB before EOF) —
    the growing scan keeps short-session cost at one small read while still
    reaching early titles. Later reads take only the appended lines. A transcript can
    carry several ai-title lines appended over the session's life (renamed/refined) —
    the last one wins. tolerant: malformed json lines are skipped, a
    missing/empty/placeholder ("New session …", bare ISO timestamp) title → None so
    the caller falls back to slug."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    prior, title = _TITLE_CACHE.get(path) or (None, None)
    if prior and prior.identity == _file_identity(st):
        return title
    try:
        with open(path, "rb") as f:
            cursor = _TailCursor.resume(f, prior)
            size, window, found_line = cursor.identity[2], chunk, False
            resumed = cursor.offset > 0
            if not resumed:
                title = None
            while True:
                if not resumed:
                    cursor = _TailCursor(cursor.identity)
                    if window < size:
                        f.seek(size - window)
                        f.readline()                # drop the partial first line
                        cursor.offset = f.tell()
                for ln in cursor.lines(f):
                    if b'"ai-title"' not in ln:
                        continue
                    try:
                        d = json.loads(ln.decode("utf-8", "replace"))
                    except Exception:
                        continue
                    if not isinstance(d, dict) or "aiTitle" not in d:
                        continue
                    found_line = True
                    t = d.get("aiTitle")
                    title = t.strip() if isinstance(t, str) and t.strip() else None
                if resumed or found_line or window >= size:
                    break
                window *= 8
    except OSError:
        return None
    if title and _TITLE_JUNK_RE.match(title):
        title = None
    _TITLE_CACHE[path] = (cursor, title)
    return title


# path -> (identity, [SubAgent,...], _TailCursor, _SubagentPairs) — separate from _TITLE_CACHE;
# independent invalidation. A rewrite that restores size and mtime still moves ctime, so the
# exact identity never answers for it. A bounded scan is another question about the same file:
# it is kept under (path, max_scan) -> (identity, [SubAgent,...]).
_SUBAGENT_CACHE = {}

# Async Agent lifecycle markers (see _tail_subagents docstring). The ack text and the
# notification tag are harness-emitted fixed phrases; ids are compared verbatim.
_ASYNC_LAUNCH_MARK = "Async agent launched successfully"
_ASYNC_AGENT_ID_RE = re.compile(r"agentId:\s*([A-Za-z0-9_-]+)")
_TASK_NOTIF_ID_RE = re.compile(r"<task-id>([A-Za-z0-9_-]+)</task-id>")


def _ts_to_epoch(ts):
    if not isinstance(ts, str):
        return None
    try:
        return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


_SUBAGENT_LINE_MARKS = (b"tool_use", b"tool_result", b"task-notification")


class _SubagentPairs:
    """Task/Agent calls and what answered them, taken line by line in file order."""
    __slots__ = ("calls", "ended", "async_ids", "notified")

    def __init__(self, prior=None):
        # A copy: a slower read in another thread may still be going through ``prior``.
        self.calls = dict(prior.calls) if prior else {}          # tool_use_id -> (agent_type, started_at)
        self.ended = dict(prior.ended) if prior else {}          # tool_use_id -> epoch of the resolving
                                                                 # tool_result (완료 시각) or None
        self.async_ids = dict(prior.async_ids) if prior else {}  # tool_use_id -> background agentId
                                                                 # (launch ack seen, not completion)
        self.notified = dict(prior.notified) if prior else {}    # agentId -> epoch of its stop
                                                                 # notification or None

    def feed(self, ln):
        if "task-notification" in ln and "<task-id>" in ln:
            ids = _TASK_NOTIF_ID_RE.findall(ln)
            if ids:
                try:
                    ts = _ts_to_epoch(json.loads(ln).get("timestamp"))
                except Exception:
                    ts = None
                for aid in ids:
                    self.notified[aid] = ts or self.notified.get(aid)
        if "tool_use" not in ln and "tool_result" not in ln:
            return
        try:
            d = json.loads(ln)
        except Exception:
            return
        msg = d.get("message") if isinstance(d, dict) else None
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            return
        for c in content:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use" and c.get("name") in ("Task", "Agent"):
                tid = c.get("id")
                if not tid or tid in self.calls:
                    continue
                inp = c.get("input") if isinstance(c.get("input"), dict) else {}
                self.calls[tid] = (inp.get("subagent_type"), _ts_to_epoch(d.get("timestamp")))
            elif c.get("type") == "tool_result":
                tid = c.get("tool_use_id")
                if not tid:
                    continue
                blob = c.get("content")
                text = blob if isinstance(blob, str) else (json.dumps(blob) if blob else "")
                if _ASYNC_LAUNCH_MARK in text:
                    m = _ASYNC_AGENT_ID_RE.search(text)
                    if m:
                        self.async_ids[tid] = m.group(1)   # launch ack ≠ completion
                        continue
                    # marker without a parseable id: untrackable — fall through to the
                    # pre-async pairing (completed) rather than showing active forever.
                self.ended[tid] = _ts_to_epoch(d.get("timestamp")) or self.ended.get(tid)

    def rows(self, path):
        """New SubAgent rows on every call: a caller may relabel the ones it was given."""
        subs = {}
        for tid, (agent_type, started_at) in self.calls.items():
            sa = subs[tid] = SubAgent(agent_type=agent_type, active=True, started_at=started_at,
                                      source="claude-sidechain")
            aid = self.async_ids.get(tid)
            if aid is not None:
                sa.active = aid not in self.notified
                sa.ended_at = self.notified.get(aid)
            elif tid in self.ended:
                sa.active = False
                sa.ended_at = self.ended[tid]
        _join_subagent_budget(path, subs)
        return sorted(subs.values(), key=lambda sa: sa.started_at or 0, reverse=True)


def _tail_subagents(path, chunk=8192, max_scan=None):
    """Sub-agent rows from Task/Agent tool_use/tool_result pairing (prd.md:292 Claude source,
    `isSidechain: true` marks the spawned sub-agent's own turns; the pairing itself lives
    on the tool_use/tool_result pair in the PARENT thread — current runtimes emit the
    tool_use name as "Agent"; "Task" is kept for older transcript compatibility).

    The whole file is read once, line by line, and after that only what was appended
    (`_TailCursor`): a live session's transcript reaches 1GB and changes on every tick, and
    reading it whole each time took 8GB of memory. A line still being written is left for
    the next read.

    ``max_scan`` bounds the read to the file's last bytes instead and keeps no cursor; it
    grows backward in windows (chunk, ×8 each step). Same guarantee there (R3-1): if a
    tool_use is inside the scanned window, any tool_result answering it is necessarily ALSO
    inside it (an append-only log only grows forward), so "unpaired tool_use" found here is
    structurally ACTIVE, never a scan-window artifact. The converse (a tool_result whose
    tool_use fell outside the window) is silently dropped — that pairing describes a COMPLETED
    sub-agent, which is hidden by default anyway (prd.md:293), so missing it costs nothing.

    ASYNC agents (user 2026-07-16: the active ● state never showed live): a background
    Agent launch answers its tool_use IMMEDIATELY with a launch acknowledgment
    ("Async agent launched successfully … agentId: <id>") while the agent keeps running —
    that ack is NOT completion. Such a call stays ACTIVE until a `<task-notification>`
    carrying the same id as `<task-id>` appears later in the transcript (the harness
    injects it when the agent stops). The R3-1 window guarantee carries over: the
    notification can only appear AFTER the tool_use, so it is inside any window that
    contains the tool_use.

    Tolerant by contract (F-3): any malformed line is skipped. Returns None only when the
    file itself cannot be read (honest "no source", prd.md:292 — never a guess).
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = path if max_scan is None else (path, max_scan)
    cached = _SUBAGENT_CACHE.get(key)
    if cached and cached[0] == _file_identity(st):
        return cached[1]
    try:
        with open(path, "rb") as f:
            if max_scan is None:
                cursor = _TailCursor.resume(f, cached and cached[2])
                pairs = _SubagentPairs(cached[3] if cursor.offset else None)
                for raw in cursor.lines(f):
                    if any(mark in raw for mark in _SUBAGENT_LINE_MARKS):
                        pairs.feed(raw.decode("utf-8", "replace"))
                entry = (cursor.identity, pairs.rows(path), cursor, pairs)
            else:
                pairs = _SubagentPairs()
                limit = min(st.st_size, max_scan)
                window = chunk
                while True:
                    start = max(0, st.st_size - window)
                    f.seek(start)
                    lines = f.read().decode("utf-8", "replace").splitlines()
                    for ln in lines[1:] if start > 0 else lines:    # drop the partial first line
                        pairs.feed(ln)
                    if window >= limit:
                        break
                    window = min(window * 8, limit)
                entry = (_file_identity(st), pairs.rows(path))
    except OSError:
        return None
    _SUBAGENT_CACHE[key] = entry
    return entry[1]


_SUBAGENT_BUDGET_CACHE = {}   # subagent jsonl path -> (mtime, size, (model, effort, last_ts))
_LAST_REPLY_CACHE = {}        # session transcript path -> ((mtime_ns, size), (model, effort, epoch))


def _subagent_budget(jsonl_path, chunk=65536):
    """Last assistant (model, effort, last-activity epoch) from one sub-agent
    transcript tail.

    The per-turn `effort` field and `message.model` sit on every assistant
    record, so the newest one in the tail window is the current budget. The
    third element is the transcript's mtime — its last activity, used as the
    completion-time fallback when the parent transcript carries no resolving
    timestamp. Any read/parse failure returns (None, None, None) — honest gap,
    never a guess."""
    try:
        st = os.stat(jsonl_path)
    except OSError:
        return (None, None, None)
    cached = _SUBAGENT_BUDGET_CACHE.get(jsonl_path)
    if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
        return cached[2]
    detail = (None, None, st.st_mtime)
    try:
        with open(jsonl_path, "rb") as f:
            f.seek(max(0, st.st_size - chunk))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return (None, None, None)
    for ln in reversed(lines):
        if '"assistant"' not in ln:
            continue
        try:
            d = json.loads(ln)
        except Exception:
            continue
        if not isinstance(d, dict) or d.get("type") != "assistant":
            continue
        msg = d.get("message")
        if isinstance(msg, dict) and msg.get("model"):
            eff = d.get("effort")
            detail = (msg.get("model"), eff if isinstance(eff, str) else None,
                      st.st_mtime)
            break
    _SUBAGENT_BUDGET_CACHE[jsonl_path] = (st.st_mtime, st.st_size, detail)
    return detail


def _join_subagent_budget(path, calls):
    """Join `<session>/subagents/agent-*.meta.json` onto the tool_use pairing.

    meta.json carries the exact `toolUseId` of the spawning Agent/Task call, so
    the join is by identity, never inference. The sibling `.jsonl` supplies the
    resolved model and observed effort; the meta `model` alias is only a
    fallback when the transcript has no assistant turn yet. A missing
    subagents/ dir (older runtimes, no spawns) leaves every field None."""
    if not path.endswith(".jsonl"):
        return
    sub_dir = os.path.join(path[:-len(".jsonl")], "subagents")
    try:
        names = os.listdir(sub_dir)
    except OSError:
        return
    for name in names:
        if not name.endswith(".meta.json"):
            continue
        mpath = os.path.join(sub_dir, name)
        try:
            with open(mpath, encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        sa = calls.get(meta.get("toolUseId"))
        if sa is None:
            continue
        model, effort, last_ts = _subagent_budget(mpath[:-len(".meta.json")] + ".jsonl")
        raw_alias = meta.get("model")
        sa.model = model or (raw_alias if isinstance(raw_alias, str) else None)
        sa.effort = effort
        if not sa.active and sa.ended_at is None and last_ts:
            sa.ended_at = last_ts     # 완료 시각 폴백: 자기 transcript의 마지막 활동


def _last_reply(path):
    """(model id, effort, epoch) of the newest real reply in the transcript's last 64 KiB:
    a `<synthetic>` notice or a side-chain turn is not this session's model answering."""
    try:
        st = os.stat(path)
        if _LAST_REPLY_CACHE.get(path, (None,))[0] == (st.st_mtime_ns, st.st_size):
            return _LAST_REPLY_CACHE[path][1]
        with open(path, "rb") as f:
            f.seek(max(0, st.st_size - 65536))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return (None, None, None)
    reply = (None, None, None)
    for ln in reversed(lines):
        try:
            d = json.loads(ln) if '"assistant"' in ln else {}
            model = d["message"]["model"] if d.get("type") == "assistant" and not d.get("isSidechain") else None
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
        if isinstance(model, str) and model not in ("", "<synthetic>"):
            reply = (model, d["effort"] if isinstance(d.get("effort"), str) else None, _ts_to_epoch(d.get("timestamp")))
            break
    _LAST_REPLY_CACHE[path] = ((st.st_mtime_ns, st.st_size), reply)
    return reply


def _apply_statusline(sess, d, transcript=None, tap_path=None):
    if not isinstance(d, dict) or d.get("session_id") not in (None, sess.session_id):
        return
    m = d.get("model") or {}
    m = m if isinstance(m, dict) else {}
    sess.model = m.get("display_name") or m.get("id") or sess.model
    eff = (d.get("effort") or {}).get("level")
    if eff:
        sess.effort = eff
    # A last reply newer than this tap, by another model, wins: the tap was not rewritten
    # after `/model`. The reply's own time, not the file's, so a later prompt keeps the tap.
    tap_at = _mtime(tap_path) if transcript and tap_path else None
    if tap_at is not None and (_mtime(transcript) or 0) > tap_at:
        model, effort, at = _last_reply(transcript)
        from ..render_cells import _short_model_id as short
        if model and at and at > tap_at and short(model.lower()) != short(str(m.get("id") or "").split("[")[0].lower()):
            sess.model, sess.effort = short(model), effort
    cw = d.get("context_window") or {}
    cw = cw if isinstance(cw, dict) else {}
    up = cw.get("used_percentage")
    from ..native_display import percentage
    raw_percentage = percentage(up)
    sess.ctx_pct = None
    sess.active_context_tokens = None
    sess.context_window_tokens = None
    current = cw.get("current_usage") or {}
    def count(value):
        if type(value) is int and value >= 0:
            return value
        if isinstance(value, float) and math.isfinite(value) and value >= 0:
            return int(value)
        return None
    if isinstance(current, dict):
        active_parts = [count(current.get(key)) for key in (
            "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")]
        if any(value is not None for value in active_parts):
            sess.active_context_tokens = sum(value or 0 for value in active_parts)
    window = count(cw.get("context_window_size"))
    if window is not None and window > 0:
        sess.context_window_tokens = window
    ti, to = cw.get("total_input_tokens"), cw.get("total_output_tokens")
    ti, to = count(ti), count(to)
    if ti is not None or to is not None:
        sess.tokens = (ti or 0) + (to or 0)
        sess.session_input_tokens = ti
        sess.session_output_tokens = to
        sess.session_total_tokens = sess.tokens
    from ..context_policy import claude_applied_policy
    from ..token_budget import context_policy_snapshot, context_policy_used_pct
    request = d.get("hearting_context_request")
    version = d.get("version") if isinstance(d.get("version"), str) else None
    if isinstance(request, dict):
        policy = claude_applied_policy(
            runtime_version=version, model_id=m.get("id") if isinstance(m.get("id"), str) else None,
            raw_window_tokens=window, request=request, session_id=sess.session_id)
    else:
        policy = context_policy_snapshot(
            source="claude-statusline", runtime_version=version, session_id=sess.session_id,
            reason="statusline-tap-has-no-compaction-request")
    policy["raw_percentage"] = raw_percentage
    sess.context_policy = policy
    sess.context_display_window_tokens = (
        policy["applied_trigger_tokens"] if policy["state"] == "applied" else None)
    sess.ctx_pct = context_policy_used_pct(sess.active_context_tokens, policy)
    # Native taps identify a session, not the currently selected credential.
    # Reusing their quota after account switching can resurrect another account.
    # Only the credential-bound usage cache supplies account quota.
    sess.rl_5h = sess.rl_7d = sess.rl_ms = sess.rl_rs = sess.rl_windows = None
    cost = d.get("cost") or {}
    cv = cost.get("total_cost_usd") if isinstance(cost, dict) else None
    if isinstance(cv, (int, float)):
        sess.cost = cv


def read_registry(pid, home=None, extra=()):
    """~/.claude/sessions/<pid>.json → dict, or None.

    F-26 promotes this file from an incidental status lookup to a first-class tier-1
    source: it is the runtime declaring its own identity, name, and activity window.
    Tolerant by contract — a session file written milliseconds ago may not carry
    `status`/`updatedAt` yet, and a missing/corrupt file is simply silence (None).

    F-26b: delegates to the harness-neutral ``session_registry`` module (Claude stays
    the read-only "runtime-native" harness there). Behavior is unchanged — the returned
    dict still answers every ``.get()`` call the same way, just normalized to the
    shared field set instead of raw file contents.
    """
    return session_registry.read("claude", pid, home=home, extra=extra)


def _apply_registry(sess, sj):
    """Load every tier-1 registry field onto the Session. Each key is independently
    optional: a fresh row carrying only pid/sessionId must not lose the ones it has.

    F-26b: delegates to ``session_registry.apply_to_session`` (the shared definition
    every harness now uses)."""
    session_registry.apply_to_session(sess, sj, "claude")


def _tap_sids_by_pid(home, pid, proc_start):
    """Exact PID/start claims; modification time cannot choose a conversation."""
    if pid is None or not proc_start:
        return set()
    from ..pass_scope import cached
    index = cached(("claude:tap-claims", os.fspath(home)), lambda: tap_claim_index(home))
    return tap_sids_by_pid(home, pid, proc_start, index=index)


def _tap_sid_by_pid(home, pid, proc_start):
    ids = _tap_sids_by_pid(home, pid, proc_start)
    return next(iter(ids)) if len(ids) == 1 else None


_CONTINUATION_CACHE = {}


def _continued_sessions(home, cwd, ids):
    """Read native continued-in edges from exact transcripts, bounded and cached."""
    successors, pending, seen = {}, list(ids), set()
    while pending and len(seen) < 64:
        sid = pending.pop()
        if sid in seen or not isinstance(sid, str) or os.path.basename(sid) != sid:
            continue
        seen.add(sid)
        path = _newest_transcript_path(home, cwd, sid)
        if not path:
            continue
        try:
            st = os.stat(path)
            key = (st.st_mtime_ns, st.st_size)
            cached = _CONTINUATION_CACHE.get(path)
            if cached and cached[0] == key:
                linked = cached[1]
            else:
                linked = set()
                with open(path, encoding="utf-8") as handle:
                    for line in handle:
                        # Avoid decoding ordinary messages in large transcripts.
                        if '"continued-in"' not in line:
                            continue
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        target = row.get("continuedInSessionId")
                        if (row.get("type") == "continued-in" and row.get("sessionId") == sid
                                and isinstance(target, str) and target and os.path.basename(target) == target):
                            linked.add(target)
                _CONTINUATION_CACHE[path] = (key, linked)
            successors[sid] = linked
            pending.extend(linked)
        except OSError:
            continue
    return successors




def _current_identity(sess, home, record, pane_claim=None):
    from ..process_identity import resolve_session_claims
    claims = {}
    record_sid = (record or {}).get("sessionId")
    claimed_start = (record or {}).get("procStart")
    if record_sid and (claimed_start is None or procscan.same_start(str(claimed_start), str(sess.proc_start))):
        claims["registry"] = record_sid
    for sid in _tap_sids_by_pid(home, sess.pid, sess.proc_start):
        claims["tap:" + sid] = sid
    if sess.session_id:
        claims["session"] = sess.session_id
    native_current = bool(record_sid and sess.proc_start and claimed_start is not None
                          and procscan.same_start(str(claimed_start), str(sess.proc_start))
                          and str((record or {}).get("pid")) == str(sess.pid))
    pane_sid, pane = None, None
    if (pane_claim and pane_claim.get("proc_start") == sess.proc_start
            and procscan.read_proc_start(sess.pid) == sess.proc_start):
        # A pane that could not be read now stays unknown. A Herdr version that has no such
        # read never tells more, so there, as under tmux, Claude's own complete record decides.
        if (pane_claim.get("verdict") == "unobserved"
                and not (pane_claim.get("unsupported") and native_current)):
            return None, {"verdict": "unobserved", "claims": claims, "session_id": None,
                          "pid": sess.pid, "proc_start": sess.proc_start, "pane": None}
        pane_sid, pane = pane_claim.get("session_id"), pane_claim.get("pane")
        if pane_sid:
            claims["pane"] = pane_sid
    cwd = (record or {}).get("cwd") if native_current else None
    cwd = cwd or sess.cwd
    successors = (_continued_sessions(home, cwd, claims.values())
                  if not native_current and len(set(claims.values())) > 1 else {})
    if not native_current and pane_sid and pane:
        from ..process_identity import pane_session_successors
        try:
            for older, newer in pane_session_successors("claude", pane, cwd,
                                                        claims=set(claims.values())).items():
                successors.setdefault(older, set()).update(newer)
        except (OSError, ValueError, TypeError):
            pass
    sid, evidence = resolve_session_claims(claims, successors,
                                          current_source="registry" if native_current else None)
    evidence.update(pid=sess.pid, proc_start=sess.proc_start, pane=pane)
    return sid, evidence


# Native callbacks are one-shot processes: let their first exact pane snapshot
# finish within the shared observation bound. Fleet collectors keep list_panes'
# nonblocking default for their fast initial publication.
_STANDALONE_IDENTITY_WAIT_S = 0.75


def _herdr_hosted(pid):
    """Whether Herdr is this Claude process's host: its launch lineage or its own environment says so.

    The caller's own Herdr variables count too (a hook runs inside the pane it reports)."""
    if procscan.provenance(pid) == "herdr":
        return True
    own = procscan.read_environ(pid)
    return any(env.get(name) for env in (own, os.environ)
               for name in ("HERDR_PANE_ID", "HERDR_SOCKET_PATH", "HERDR_ENV"))


def session_id_of_process(pid, home=None):
    """The same current identity used by Fleet and the pane reporting guard."""
    from ..model import Session
    home = home or _home()
    start = procscan.read_proc_start(pid)
    record = read_registry(pid, home)
    cwd = (record or {}).get("cwd") or procscan._read_cwd(pid)[0]
    sess = Session(harness="claude", pid=pid, proc_start=start, cwd=cwd)
    # Guards walk every ancestor, including shells and other runtimes. Their
    # own native registry/tap can prove a fixture or hook parent; a pane lookup
    # is only meaningful for a live Claude process, not those other ancestors.
    if procscan._comm_of(pid) != "claude":
        return _current_identity(sess, home, record)[0]
    # Standalone hook callers need only their own pane. Fleet reuses its already
    # collected foreground observation instead of calling this probe per row.
    from . import herdr
    from ..process_identity import pane_process_claims
    if not _herdr_hosted(pid):
        # Under tmux or a bare terminal there is no Herdr pane to observe;
        # the registry and statusline taps already name the native identity.
        return _current_identity(sess, home, record)[0]
    panes = herdr.list_panes(wait_timeout=_STANDALONE_IDENTITY_WAIT_S)
    if panes is None:
        sess.herdr_attached = True if procscan.provenance(pid) == "herdr" else None
    selected = [p for p in panes or [] if p.get("agent") == "claude"
                and p.get("cwd") == cwd]
    bindings = {}
    observation = herdr.pane_evidence(selected, bindings=bindings) if panes is not None else None
    claims = pane_process_claims([sess], selected if panes is not None else None, bindings,
                                 complete=observation is not None and getattr(observation, "complete", True),
                                 unsupported=herdr.observation_unsupported() if panes is None else None)
    return _current_identity(sess, home, record, claims.get(pid))[0]


def fill_subagents(sess):
    """Read the sub-agent tail that `enrich(defer_subagents=True)` left for after a scoped filter."""
    path = getattr(sess, "_transcript_path", None)
    if path:
        subs = _tail_subagents(path)
        if subs is not None:
            sess.subagents = subs


def enrich(sess, tick=None, *, defer_subagents=False):
    home = _home()
    sj = read_registry(sess.pid, home)
    # Identity is settled before any identity-dependent name, state or telemetry.
    sid, evidence = _current_identity(sess, home, sj, (tick or {}).get(sess.pid))
    sess.session_id = sid
    sess.session_identity_evidence = evidence
    if sj is not None and sid and sid == sj.get("sessionId"):
        _apply_registry(sess, sj)
    else:
        # The derived handle identifies the continuing seat, not the old task.
        # Preserve just that handle after a resolved continuation, never its name/status.
        if sj is not None and sid and sj.get("nameSource") == "derived":
            from ..session_handle import derived_tag
            sess.session_tag = derived_tag(sj.get("name") or "")
        sj = None

    # 2) per-session statusline tap (§5) — telemetry; absent → '—'
    sid = sess.session_id
    # F-99a ② — the hearting-owned session-name registry outranks the F-95 fallback
    # chain even when ① (nameSource) had nothing to offer.
    if sid and not sess.runtime_name:
        try:
            from fleet.session_handle import resolve_display_inputs
            sess.runtime_name = resolve_display_inputs("claude", sid).get("runtime_name")
        except Exception:
            pass
    # F-100a — snapshot the derived tag on first sight; after a user rename the runtime
    # record carries only the new name, so the remembered tag is the fallback.
    if sid:
        try:
            from fleet import titles as _tag_store    # deferred like the sidecar import below
            if sess.session_tag:
                _tag_store.remember_tag(sid, sess.session_tag, harness="claude")
            else:
                sess.session_tag = _tag_store.read_tag(sid, harness="claude")
        except Exception:
            pass
    path = _newest_transcript_path(home, sess.cwd, sid)
    if sid:
        try:
            with open(os.path.join(home, ".statusline", sid + ".json")) as f:
                tj = json.load(f)
            if isinstance(tj, dict):
                _apply_statusline(sess, tj, path, f.name)
        except Exception:
            pass

    # 3) Liveness mtime and title. Priority: fresh sidecar, AI title, then slug.
    if path and sid:
        source_key = ("claude", os.path.abspath(path), sid, sess.attempt_id)
        if getattr(sess, "_fast_first", False):
            sess.shell_jobs = []
            sess.shell_job_observation = {"state": "unobserved",
                                         "reason": "detail-refresh-deferred"}
        else:
            jobs = shell_jobs.read_claude_jobs(
                path, session_id=sid, attempt_id=sess.attempt_id)
            sess.shell_jobs = shell_jobs.observe_jobs(
                jobs, parent_pid=sess.pid, parent_start=sess.proc_start,
                attempt_id=sess.attempt_id, tree=getattr(sess, "_proc_tree", None),
                kids=getattr(sess, "_proc_kids", None))
            sess.shell_job_observation = shell_jobs.source_status(path, source_key)
    else:
        sess.shell_jobs = []
        sess.shell_job_observation = {
            "state": "unavailable",
            "reason": "exact-transcript-unavailable" if sid else "exact-session-id-unresolved",
        }
    if sid:
        from .. import session_cwd
        native_cwd = (sj or {}).get("cwd") if evidence.get("current_source") == "registry" else None
        observed_cwd = session_cwd.valid_cwd(native_cwd) or session_cwd.jsonl_cwd(path, "claude", sid)
        session_cwd.observe(sess, observed_cwd, sid)
    if path:
        sess._transcript_path = path              # ephemeral: live title scheduler, not --json
        sess._refresh_source = {"kind": "transcript", "harness": "claude",
                                "session_id": sid, "path": path,
                                "cursor_kind": "byte-offset-v1"}
    # Transcript presence is the §2.2 `unused` refinement input: a session that has NEVER
    # been prompted has no transcript at all. Ephemeral (leading underscore) — evidence for
    # the classifier, not a --json field.
    sess._has_transcript = bool(path)
    if path and not defer_subagents:
        subs = _tail_subagents(path)
        if subs is not None:
            sess.subagents = subs
    m = _mtime(path) if path else None
    if m is None and isinstance(sj, dict):
        su = sj.get("statusUpdatedAt") or sj.get("updatedAt")
        if isinstance(su, (int, float)):
            m = su / 1000.0                        # ms → s
            # This mtime is the registry's own clock, not real activity — a tier-3 stand-in.
            sess._mtime_from_registry = True
    sess.mtime = m
    if path and sess.ctx_pct is not None:
        try:
            st = os.stat(path)
            sequence = (st.st_mtime_ns, st.st_size)
            sess._context_evidence = ContextEvidence(
                used_pct=sess.ctx_pct, source="claude-transcript",
                sequence=sequence, source_head_sequence=sequence,
                observed_at=st.st_mtime, fresh_until=st.st_mtime + 900)
        except OSError:
            pass
    # The Fleet producer owns the subject; stale success survives refresh failures.
    from fleet import titles                      # Deferred import; no cycle, standard library only.
    st = titles.last_title(sid, harness="claude") if sid else None
    # 3a') Exact-attempt fallback: a registered dispatch session (depth-1 owner or
    # depth-2 worker) runs no statusline producer, so its runtime sid has no
    # sidecar — the SD-95 dispatch summary owner writes under the attempt sid
    # instead. attempt_id is exact env/registry identity, never a cwd/pid guess.
    attempt_sid = titles.attempt_sid(sess.attempt_id)
    if not st and attempt_sid:
        st = titles.last_title(attempt_sid, harness="claude")
    sess.title = st
    # 3c) F-16/F-17 merge — live one-sentence subtitle from the same sidecar/haiku call.
    sess.summary, sess.summary_ts = (
        titles.fresh_summary_with_ts(sid, harness="claude") if sid else (None, None))
    if sess.summary is None and attempt_sid:
        sess.summary, sess.summary_ts = titles.fresh_summary_with_ts(
            attempt_sid, harness="claude")

    # 4) provenance (F-26) — resolved LAST, and only for a session that has no title. A titled
    # session already says what it is; "who launched this?" is only an open question for a row
    # with no self-description (the never-prompted ghost being the motivating case). Gating on
    # title also keeps the tag off every ordinary row, where it would just eat the name zone.
    # Best-effort by contract: any failure leaves None and renders no tag (PRD F-26 —
    # misattribution is worse than absence).
    if sess.provenance is None and not sess.title:
        try:
            sess.provenance = procscan.provenance(sess.pid)
        except Exception:
            sess.provenance = None
