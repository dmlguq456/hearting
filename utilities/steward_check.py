#!/usr/bin/env python3
"""Periodic steward check: one ``steward-check`` duty per steward holder.

The duty lives in the shared obligation store and is advanced by the existing
obligation runner; there is no second process, timer or ledger. Once the
configured interval (``steward.check_interval_seconds``) has passed with no
undelivered notice, the duty sends ONE ordinary ``session_notice`` to the holder.
While that notice is undelivered nothing more is created, a long gap is never
caught up. While open work (the repository's ``fleet.session_work`` records that the
shared ``memory.open_stage`` classification keeps open) or a queued peer request
remains, the notice names concrete next actions; it repeats every interval only while
a target is still live and unfinished. Otherwise a role gets one notice per changed
state and then no further model turn while its state is unchanged, and a role with
nothing left gets one short release reminder. Only
``peer-steward steward check`` records ``last_checked``. A released role, a
changed holder or a proven-ended session retires the duty and its undelivered
notice, so nothing keeps retrying toward the old holder; choosing again retires a pending one.
"""
from __future__ import annotations

import contextlib
import contextvars
import copy
import hashlib
import importlib.util
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

_UTILITIES = Path(__file__).resolve().parent
if str(_UTILITIES) not in sys.path:
    sys.path.insert(0, str(_UTILITIES))

DUTY_KIND = "steward-check"
NOTICE_KEY_PREFIX = "steward-check:"
NOTIFIED_RECHECK_SECONDS = 60.0
DEFAULT_INTERVAL_SECONDS = 7200
_TERMINAL = frozenset({"complete", "cancelled"})
_OPEN_NOTICE_STATES = frozenset({"pending", "claimed", "sent-ambiguous"})
_MAX_NAMES = 5
_MAX_LAB_MEMORY = 1024

_POLICY = {"signature": None, "interval": DEFAULT_INTERVAL_SECONDS, "warnings": []}
_THROTTLE: dict[tuple[str, str], float] = {}
_MODULES: dict[str, object] = {}

TEXT_RELEASE_IF_IDLE = (
    "Steward check: no targets, peer requests or open work remain for you. Tidy finished "
    "sessions through the existing tidy path and release your flag with "
    "`peer-steward steward off`.")
TEXT_TIDY_AND_RELEASE = (
    "Steward check: all {count} of your targets look finished ({names}) and no open work "
    "or peer request remains. Tidy those sessions through the existing tidy path, then "
    "release your own flag with `peer-steward steward off`.")
TEXT_RUN_CHECK = (
    "Periodic steward check is due. Run `peer-steward steward check` now. Start a route "
    "for one-off work; give ongoing duties to waiting windows. Queued peer requests "
    "deliver on their own. An unchanged state does not mean nothing remains.")
TEXT_ASSIGN_NEXT = (
    "Steward check: work remains. Do these now: {actions}. Then run "
    "`peer-steward steward check`. A status line alone does not move the work.")
# Ends the notice while the holder's own questions stand on the panel: a record's words alone cannot
# tell which work waits for their answers, so no notice reads as telling it to start that.
TEXT_ASKED = " Start nothing that waits for the user's answer: {count} asked on the panel."

# Herdr states in which a live target is waiting for its next step.
_WAITING_STATES = frozenset({"idle", "done", "unused", "stale"})
_MAX_ACTIONS = 4
_MAX_HEADLINE = 70
# Headline or tag words that mark an open record as the user's decision, not a worker's.
_USER_DECISION_WORDS = ("사용자 결정", "user decision")
_USER_DECISION_TAGS = frozenset({"user-decision", "needs-user", "awaiting-user"})
# Record types that are one session's promise.
_OBLIGATION_TYPES = ("unresolved-obligation", "obligation")
# The sender delay notice's body (peer-steward ``_ensure_sender_delay_notice``):
# "[notice] Your peer message ref <ref> is still pending delivery; it was sent at …".
_SENDER_DELAY_NOTICE_RE = re.compile(r"\[notice\] Your peer message ref \S+ is still pending delivery")


# ---------------------------------------------------------------- seams / lazy modules

def _now() -> float:
    return time.time()


def _module(name: str, loader):
    if name not in _MODULES:
        _MODULES[name] = loader()
    return _MODULES[name]


def _defaults():
    def load():
        spec = importlib.util.spec_from_file_location(
            "_steward_check_dispatch_defaults", str(_UTILITIES / "dispatch-defaults.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    return _module("defaults", load)


def _collector():
    """Fleet's steward collector (role targets, repository and liveness), or None."""
    def load():
        tools = _UTILITIES.parent / "tools"
        if str(tools) not in sys.path:
            sys.path.insert(0, str(tools))
        from fleet.collectors import steward
        return steward
    try:
        return _module("collector", load)
    except Exception:  # noqa: BLE001 - the collector is optional evidence
        return None


def _store(store=None):
    if store is not None:
        return store
    import peer_obligations
    return peer_obligations.ObligationStore()


def duty_id(harness: str, session_id: str) -> str:
    import peer_obligations
    return peer_obligations.stable_duty_id(
        DUTY_KIND, {"harness": harness, "session_id": session_id})


def _identity_of(duty: dict) -> tuple[str, str]:
    identity = (duty.get("intent") or {}).get("identity") or {}
    return str(identity.get("harness") or ""), str(identity.get("session_id") or "")


def _active(duty) -> bool:
    return isinstance(duty, dict) and duty.get("state") not in _TERMINAL


# ---------------------------------------------------------------- policy

def interval_seconds() -> int:
    """The configured check interval; one ``os.stat`` per call while the file is unchanged."""
    try:
        defaults = _defaults()
        path = str(defaults.default_config_path())
        try:
            info = os.stat(path)
            signature = (path, info.st_mtime_ns, info.st_size)
        except OSError:
            signature = (path, None, None)  # no user file: the shipped default applies
        if _POLICY["signature"] != signature:
            if signature[1] is None:
                _POLICY.update(signature=signature, warnings=[],
                               interval=DEFAULT_INTERVAL_SECONDS)
            else:
                policy, warnings = defaults.load_steward_policy()
                _POLICY.update(signature=signature, warnings=list(warnings),
                               interval=int(policy["check_interval_seconds"]))
        return int(_POLICY["interval"])
    except Exception:  # noqa: BLE001 - the shipped default keeps the schedule alive
        return DEFAULT_INTERVAL_SECONDS


def policy_warnings() -> list[str]:
    interval_seconds()
    return list(_POLICY["warnings"])


# ---------------------------------------------------------------- observation seams

# One runner pass's resolved relations, keyed by the ledger generation they were read at.
_PASS_RELATIONS = contextvars.ContextVar("steward_check_pass_relations", default=None)


@contextlib.contextmanager
def relation_pass():
    """One runner pass: `_relations()` resolves once per ledger generation, again when it
    changes (the Fleet reader's stat key over markers, handover snapshots and seat ledgers)."""
    token = _PASS_RELATIONS.set({})
    try:
        yield
    finally:
        _PASS_RELATIONS.reset(token)


def _relations() -> list[dict]:
    import dispatch_seat_handover
    held = _PASS_RELATIONS.get()
    generation = None if held is None else getattr(_collector(), "_relations_generation", None)
    if generation is None:
        return dispatch_seat_handover.resolved_steward_relations(include_released=False)
    try:
        before = generation()
    except Exception:  # noqa: BLE001 - an unobservable generation is read fresh
        return dispatch_seat_handover.resolved_steward_relations(include_released=False)
    if "relations" in held and held["generation"] == before:
        return copy.deepcopy(held["relations"])
    relations = dispatch_seat_handover.resolved_steward_relations(include_released=False)
    with contextlib.suppress(Exception):
        # An empty answer can be an unreadable authority: never keep it for the pass.
        if relations and before == generation():
            held.update(generation=before, relations=copy.deepcopy(relations))
    return relations


def _role_held(harness: str, session_id: str) -> dict:
    """``{"held", "reason", "successor"}`` from the confirmed role relations (no herdr call); a held
    role also lists ``origins``, the sessions its relations were first chosen in."""
    try:
        relations = _relations()
    except Exception:  # noqa: BLE001 - unknown authority never retires a duty
        return {"held": True, "reason": None, "successor": None}
    held = [relation for relation in relations if relation.get("released") is not True and (
        (relation.get("holder") or {}).get("harness"),
        (relation.get("holder") or {}).get("sid")) == (harness, session_id)]
    if held:
        return {"held": True, "reason": None, "successor": None,
                "origins": [(relation.get("origin") or {}).get("sid") for relation in held]}
    for relation in relations:
        origin = relation.get("origin") or {}
        holder = relation.get("holder") or {}
        if (relation.get("released") is not True
                and (origin.get("harness"), origin.get("sid")) == (harness, session_id)
                and holder.get("harness") and holder.get("sid")):
            return {"held": False, "reason": "holder-changed",
                    "successor": (holder["harness"], holder["sid"])}
    return {"held": False, "reason": "role-released", "successor": None}


_ROLE_ROWS = contextvars.ContextVar("steward_check_role_rows", default=None)


def _role_rows(collector):
    """The native registry's rows (no Herdr read), each joined to the old IDs a person's /clear left in steward entries
    that name its row now (`join_old_ids`, 12-09): what the flag, its cause and the check read, made once per due
    pass. Unjoined, such an entry stays unresolved, as before."""
    memo = _ROLE_ROWS.get()
    if memo is not None and "rows" in memo:
        return memo["rows"]
    rows = collector._registry_sessions()
    with contextlib.suppress(Exception):
        rows = collector.join_old_ids(rows)
    if memo is not None:
        memo["rows"] = rows
    return rows


def _started_anchor_sid(target: dict, rows) -> str | None:
    """The session id a `start` anchor names now, else None.

    The anchor is exact: the pid must be alive with the recorded start tick
    (`process_identity_disposition` — a reused pid is a different process)
    and the registry row for that pid must carry the same start. No anchor,
    no proof, no fill: the entry stays unresolved."""
    if target.get("session_id"):
        return None
    anchor = target.get("start_process")
    if not (isinstance(anchor, (list, tuple)) and len(anchor) == 2
            and isinstance(anchor[0], int) and str(anchor[1] or "")):
        return None
    harness = str(target.get("harness") or "").lower()
    if harness not in ("claude", "codex", "opencode"):
        return None
    try:
        from dispatch_contract_process import process_identity_disposition, same_start
    except Exception:  # noqa: BLE001 - no proof available, nothing fills
        return None
    if process_identity_disposition(anchor[0], str(anchor[1])) != "live":
        return None
    sids = {row.session_id for row in rows
            if str(getattr(row, "harness", "") or "").lower() == harness
            and getattr(row, "pid", None) == anchor[0]
            and getattr(row, "session_id", None)
            and str(getattr(row, "proc_start", None) or "")
            and same_start(str(row.proc_start), str(anchor[1]))}
    return next(iter(sids)) if len(sids) == 1 else None


def _complete_started_targets(harness: str, session_id: str, rows) -> int:
    """Complete this holder's anchored id-less `start` targets, once each.

    The one fill path, on a pass that already read this holder's relations and
    the registry rows: the only new evidence is one /proc stat per anchored
    entry — never a ledger seat scan. A completed entry carries its id from
    then on, so later passes and every reader take the ordinary session_id
    path and this scan finds nothing to prove."""
    collector = _collector()
    if collector is None:
        return 0
    try:
        module = collector._peer_message_module()
        complete = getattr(module, "complete_started_target", None) if module else None
        relations = _relations()
    except Exception:  # noqa: BLE001 - an unreadable pass completes nothing
        return 0
    if complete is None:
        return 0
    filled, seen = 0, set()
    for relation in relations:
        if not isinstance(relation, dict) or relation.get("released") is True:
            continue
        holder = relation.get("holder") or {}
        if (str(holder.get("harness") or "").lower(), holder.get("sid")) != \
                (str(harness).lower(), session_id):
            continue
        origin = relation.get("origin") or {}
        o_harness = str(origin.get("harness") or holder.get("harness") or "").lower()
        o_sid = origin.get("sid") or holder.get("sid")
        if not o_harness or not o_sid:
            continue
        for target in relation.get("targets") or ():
            if not isinstance(target, dict):
                continue
            sid = _started_anchor_sid(target, rows)
            if not sid:
                continue
            anchor = target.get("start_process") or ()
            key = (o_harness, o_sid, str(target.get("harness") or "").lower(),
                   anchor[0], str(anchor[1]), sid)
            if key in seen:
                continue
            seen.add(key)
            try:
                if complete(o_harness, o_sid, target_harness=target.get("harness"),
                            anchor=[anchor[0], str(anchor[1])], target_session_id=sid):
                    filled += 1
            except Exception:  # noqa: BLE001 - one entry never stops the pass
                pass
    return filled


def _role_flagged(harness: str, session_id: str) -> bool:
    """The Fleet steward flag (`role_flag`): explicit self role or a shown target (same
    repository, or a launched/watched exact session in a folder with no repository).
    Other evidence is communication."""
    collector = _collector()
    function = getattr(collector, "role_flag", None)
    if function is None:
        return True  # no collector: keep the existing check rather than go silent
    try:
        # Native registry rows, as in `_observe_role`: the flag never asks Herdr.
        rows = _role_rows(collector)
        targets = collector.role_targets(harness, session_id, sessions=rows, include_native=True)
        return bool(function(harness, session_id, sessions=rows, _targets=targets))
    except Exception:  # noqa: BLE001
        return True


def _role_flag_cause(harness: str, session_id: str) -> str:
    """Why an unflagged role is unflagged, for the duty's observation: the runner could not
    read the native records, the role has no targets, or only foreign-repository evidence."""
    collector = _collector()
    try:
        rows = _role_rows(collector)
        targets = collector.role_targets(harness, session_id, sessions=rows, include_native=True)
    except Exception:  # noqa: BLE001
        return "native-records-unreadable"
    return "foreign-repository-only" if targets else "no-targets"


def _agents():
    """The shared steward pass intentionally has no Herdr inventory input."""
    return ()


def _end_observation():
    """One pass's shared process observation from the collector, or None."""
    function = getattr(_collector(), "end_observation", None)
    try:
        return function() if function is not None else None
    except Exception:  # noqa: BLE001
        return None


def _session_liveness(harness: str, session_id: str, agents=None, observation=None) -> str:
    """``live|ended|unknown``; unknown when the collector lacks the proof."""
    collector = _collector()
    function = getattr(collector, "session_liveness", None)
    if function is None or not session_id:
        return "unknown"
    # No Herdr inventory: a missing ``agents`` means none, never a Herdr agent list.
    options = {"agents": () if agents is None else agents}
    if observation is not None:
        options["observation"] = observation
    try:
        result = function(harness, session_id, **options)
    except Exception:  # noqa: BLE001
        return "unknown"
    return result if result in {"live", "ended", "unknown"} else "unknown"


def _window_closed(harness: str, session_id: str, observation=None) -> bool:
    """Release a holder only on positive native proof of exact session end.

    ``observation`` is the runner pass's one shared reading of the live session holders;
    without it the call takes its own."""
    if observation is None:
        observation = _end_observation()
    return _session_liveness(harness, session_id, (), observation) == "ended"


_ACTIVITY_EVENTS = frozenset({"start", "prompt", "real-prompt", "summary"})


def _row_ts(row) -> float:
    try:
        return float(row.get("ts") or 0)
    except (TypeError, ValueError):
        return 0.0


def _evidence_ts(relation: dict) -> float:
    """Latest role-evidence time of a relation (``YYYY-mm-ddTHH:MM:SSZ``), 0 if none."""
    latest = 0.0
    for target in relation.get("targets") or ():
        try:
            value = datetime.strptime(str(target.get("ts")), "%Y-%m-%dT%H:%M:%SZ")
        except (TypeError, ValueError):
            continue
        latest = max(latest, value.replace(tzinfo=timezone.utc).timestamp())
    return latest


def _seat_cleared(harness: str, session_id: str, observation=None) -> bool:
    """True only when every seat this holder's role sits in recorded the holder's own
    confirmed same-harness ``/clear``, nothing shows the holder after that clear, and the
    session is not ``live``.

    This is the confirmed same-seat ``/clear`` the session-tidy start hook releases on,
    read again by a later pass from the same shared lineage: the seat's own ledger holds
    the edge out of this session and the lineage resolves the session to a different
    chain end. Without this pass a clear that the hook missed (one taken before that
    release existed, or while the lineage was momentarily unresolved) keeps the
    predecessor's role, duty and watches for good, because the successor keeps the pane
    occupied.

    A clear edge is history, not proof that the session stayed gone, and a resume makes
    no edge. So the pass concludes nothing when, after the last clear edge by row time
    (never ledger order, which compaction regroups), the session has a ``start``,
    ``prompt``, ``real-prompt`` or ``summary`` row in any of its ledgers or newer role
    evidence; nor while this seat's tidy snapshot from the holder still waits for its
    successor's first prompt (the hook's handover can still carry the role). An
    ambiguous lineage, a clear on another seat or a live session is left as it is."""
    try:
        held = [relation for relation in _relations()
                if relation.get("released") is not True
                and ((relation.get("holder") or {}).get("harness"),
                     (relation.get("holder") or {}).get("sid")) == (harness, session_id)]
    except Exception:  # noqa: BLE001
        return False
    if not held or not all(relation.get("seat_key") for relation in held):
        return False
    keys = {str(relation["seat_key"]) for relation in held}
    vertex = (harness, session_id)
    try:
        import dispatch_seat_handover as handover
        import session_tidy as tidy
        graph = handover.lineage_graph()
        end, state = handover._chain_end(graph, harness, session_id)
        if state != "successor" or end == session_id:
            return False
        edges = [(key, row) for key, rows in graph.ledger_rows.items() for row in rows
                 if (tidy.tidy_lineage_edge(row) or ())[:2] == vertex]
        if not keys <= {key for key, _row in edges}:
            return False
        cleared_at = max(_row_ts(row) for _key, row in edges)

        def active_after(who, events):
            return any((row.get("harness"), row.get("sid")) == who
                       and row.get("event") in events and _row_ts(row) > cleared_at
                       for key in graph.ledger_keys.get(who, ())
                       for row in graph.ledger_rows.get(key, ()))

        if active_after(vertex, _ACTIVITY_EVENTS):
            return False
        if any(_evidence_ts(relation) > cleared_at for relation in held):
            return False
        successors = {tidy.tidy_lineage_edge(row)[2] for _key, row in edges}
        for key in keys:
            origin = (handover.read_snapshot(key) or {}).get("from") or {}
            if ((key in graph.unread_seats or (origin.get("harness"), origin.get("sid")) == vertex)
                    and not any(active_after((harness, successor), {"prompt", "real-prompt"})
                                for successor in successors)):
                return False
    except Exception:  # noqa: BLE001 - unreadable lineage concludes nothing
        return False
    if observation is None:
        observation = _end_observation()
    return _session_liveness(harness, session_id, _agents(), observation) != "live"


def _release_reason(harness: str, session_id: str, observation):
    """``session-ended``, ``cleared`` or None from one reading of the session holders."""
    if _window_closed(harness, session_id, observation):
        return "session-ended"
    if _seat_cleared(harness, session_id, observation):
        return "cleared"
    return None


def _release_if_window_closed(duty, store, harness: str, session_id: str, now: float,
                              observation=None) -> bool:
    """Release a role only on exact native end or confirmed clear evidence.

    The release itself is the one ``release_closed_session``; if role resolution is
    uncertain, keep the duty for the next pass. The round's shared ``observation`` can
    predate a resume of this same session, so a release it points to is decided again
    on a fresh reading, as the message cancel re-checks lifetime before it acts.
    """
    try:
        reason = _release_reason(harness, session_id, observation)
        if reason is not None and observation is not None:
            reason = _release_reason(harness, session_id, _end_observation())
        if reason is None:
            return False
        module = getattr(_collector(), "_peer_message_module", None)
        peer_message = module() if module else None
        if peer_message is None:
            return False
        summary = peer_message.release_closed_session(harness, session_id, reason=reason)
        if isinstance(summary, dict) and summary.get("roles") == "unresolved":
            return False
        latest = store.get(duty["id"])
        if _active(latest):
            _retire(latest, store, reason, now=now)
        return True
    except Exception:  # noqa: BLE001 - the next pass decides again
        return False


def _holder_cwd(harness: str, session_id: str):
    """The holder's own single cwd from the collector's session rows, or None."""
    collector = _collector()
    # Native registry rows: the holder's cwd never needs a Herdr agent list.
    rows_of = getattr(collector, "_registry_sessions", None)
    keys_of = getattr(collector, "_session_keys", None)
    if rows_of is None or keys_of is None:
        return None
    try:
        cwds = {row.cwd for row in rows_of() or ()
                if getattr(row, "cwd", None) and (harness, session_id) in keys_of(row)}
    except Exception:  # noqa: BLE001
        return None
    return cwds.pop() if len(cwds) == 1 else None


def _is_open_work(memory, row: dict) -> bool:
    """The shared repo-page classification (``memory.open_stage``); until it ships, only the
    collector's own open types count, so finished, pointer and feedback records never do."""
    open_stage = getattr(memory, "open_stage", None)
    if callable(open_stage):
        return open_stage(row) is not None
    return str(row.get("type") or "").casefold() in getattr(memory, "_OPEN_TYPES", ())


def _tagged_user_decision(row: dict) -> bool:
    return bool({str(tag).strip("[]\"' ").casefold() for tag in row.get("tags") or ()} & _USER_DECISION_TAGS)


def _is_user_decision(row: dict, headline: str) -> bool:
    text = headline.casefold()
    return _tagged_user_decision(row) or any(word in text for word in _USER_DECISION_WORDS)


def _rests(headline: str) -> bool:
    """A record that opens with a goal document's rest line (``상태: 쉼 <day>까지 — …``) is nothing to do
    through that day."""
    import goal_line
    state, day = goal_line._status(headline) or ("", "")
    return state == "resting" and day >= datetime.fromtimestamp(_now()).date().isoformat()


def _asked_on_panel(harness: str, session_id: str) -> int:
    """How many questions this holder registered for the user are open on the panel now."""
    try:
        import human_wait_state
        return sum(holder == (harness, session_id) and signal.get("mode") == "message" and not signal.get("stale")
                   for signal, holder in human_wait_state.signals_with_holders())
    except Exception:  # noqa: BLE001 - an unread question is raised again rather than forgotten
        return 0


def _to_raise(observation: dict) -> list:
    """The user decisions still listed as something to do. A record its writer tagged as waiting for the
    user leaves the list once as many questions stand on the panel; with fewer, which one was asked is
    not known. One known by its words alone stays: part of it may wait for nobody."""
    decisions, tagged = observation.get("user_decisions") or (), observation.get("tagged") or ()
    asked = len(tagged) <= int(observation.get("asked") or 0)
    return [headline for headline in decisions if not (asked and headline in tagged)]


def _repo_key(cwd):
    """The existing repository identity of a cwd (its git common dir), or None."""
    try:
        key_of = getattr(_collector(), "_repository_key", None)
        if callable(key_of):
            return key_of(cwd) or None
        tools = _UTILITIES.parent / "tools"
        if str(tools) not in sys.path:
            sys.path.insert(0, str(tools))
        from fleet.collectors.steward import _repository_key
        return _repository_key(cwd) or None
    except Exception:  # noqa: BLE001 - an unknown repository never hides work
        return None


def _holder_label(cwd):
    try:
        tools = _UTILITIES.parent / "tools"
        if str(tools) not in sys.path:
            sys.path.insert(0, str(tools))
        from fleet.model import project_of
        return project_of(cwd)
    except Exception:  # noqa: BLE001
        return None


def _holder_git_origin(cwd, holder_key):
    """The holder repository's normalized ``git:<host/org/repo>`` origin, or None.

    The remote URL comes from the holder common dir's config; normalization
    reuses ``mem_base._norm_remote``, the same rule that stamps stored
    ``git:`` origins. No remote, unreadable config, or an unimportable
    normalizer reads as unknown (None) — never as another repository."""
    try:
        if not holder_key:
            return None
        url = None
        section = False
        for raw in (Path(holder_key) / "config").read_text(
                encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if line.startswith("["):
                section = line.rstrip("]").strip().casefold() == '[remote "origin"'
                continue
            if section:
                matched = re.match(r"url\s*=\s*(.+)$", line, re.I)
                if matched:
                    url = matched.group(1).strip().strip('"')
                    break
        if not url:
            return None
        tools_memory = _UTILITIES.parent / "tools" / "memory"
        if str(tools_memory) not in sys.path:
            sys.path.insert(0, str(tools_memory))
        from mem_base import _norm_remote
        normalized = _norm_remote(url)
        return f"git:{normalized}" if normalized else None
    except Exception:  # noqa: BLE001 - an unknown remote never hides work
        return None


def _same_repository(value, holder_key, holder_label, memory, holder_git=None):
    """Whether ``value`` (a cwd, path origin, ``git:`` origin or repository key) is
    positively the holder's repository (True), positively another one (False), or
    cannot be told (None). Reuses the collector's git-common-dir identity and the
    memory collector's origin label; unknown never excludes."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    if value.startswith("git:"):
        # Compare the whole normalized remote, never the basename alone:
        # candidates arrive pre-filtered by basename, so a basename compare
        # is always True and same-name/other-remote records would pass.
        if not holder_git:
            return None
        return value == holder_git
    if value.startswith(("id:", "root:", "-")):
        return None
    key = _repo_key(value)
    if key and holder_key:
        return key == holder_key
    # A missing key on either side is unknown, not a name mismatch: only a
    # positively different git-common-dir identity excludes (fail-open).
    return None


def _foreign_named_session(row: dict, holder_key, holder_label, memory, holder_git=None) -> bool:
    """Whether the record names (in its entities) a known session of another
    repository: a tidy record written from this repository about a foreign
    session's promise is that session's repository's work, not this steward's
    (12-11: another project's unresolved record paired with a hearting
    steward's idle target). Unknown or ambiguous names never exclude."""
    collector = _collector()
    rows_of = getattr(collector, "_registry_sessions", None)
    keys_of = getattr(collector, "_session_keys", None)
    if rows_of is None or keys_of is None:
        return False
    entities = [text.strip() for text in row.get("entities") or ()
                if isinstance(text, str) and len(text.strip()) >= 6]
    if not entities:
        return False
    try:
        sessions = rows_of() or ()
    except Exception:  # noqa: BLE001
        return False
    for entity in entities:
        cwds = set()
        for session_row in sessions:
            try:
                keys = keys_of(session_row) or ()
            except Exception:  # noqa: BLE001
                continue
            for key in keys:
                sid = str(key[1] or "") if isinstance(key, (tuple, list)) and len(key) > 1 else ""
                if sid and (sid == entity or sid.startswith(entity)):
                    if getattr(session_row, "cwd", None):
                        cwds.add(session_row.cwd)
                    break
        if len(cwds) == 1 and _same_repository(cwds.pop(), holder_key, holder_label, memory, holder_git) is False:
            return True
    return False


def _known_sessions() -> set:
    """``{(harness, session_id)}`` a record's entity can name: the registry rows and the parties
    of the peer requests (an ended session leaves the registry but stays in its requests)."""
    collector = _collector()
    rows_of = getattr(collector, "_registry_sessions", None)
    keys_of = getattr(collector, "_session_keys", None)
    if rows_of is None or keys_of is None:
        return set()
    known = set()
    with contextlib.suppress(Exception):
        for session_row in rows_of() or ():
            for key in keys_of(session_row) or ():
                if isinstance(key, (tuple, list)) and len(key) > 1:
                    known.add((str(key[0] or ""), str(key[1] or "")))
    with contextlib.suppress(Exception):
        import peer_request
        for parties in peer_request._index_load().values():
            for key in parties:
                harness, _, sid = key.partition(":")
                known.add((harness, sid))
    return known


def _obligation_maker(row: dict):
    """``(harness, session_id)`` the obligation record names in its entities, or None.

    Older records carry only a session id a writer typed among the entities (the 12-08
    records name e.g. `e675a253`). An entity matching no known session, or several,
    names nobody reliably."""
    entities = [text.strip() for text in row.get("entities") or ()
                if isinstance(text, str) and len(text.strip()) >= 6]
    if not entities:
        return None
    makers = {(harness, sid) for harness, sid in _known_sessions()
              if sid and any(sid == entity or sid.startswith(entity) for entity in entities)}
    return makers.pop() if len(makers) == 1 else None


def _others_obligation(row: dict, harness: str, session_id: str, observation=None) -> bool:
    """Whether this obligation record is another session's to carry out.

    The writer is followed to its confirmed successor, so a promise made before this
    session's own /clear or handover stays its own. The memory write names the writer
    (``session_identity.MAKER_PREFIX``): that record is another's while its writer (or
    successor) lives, or is a window this machine knows and cannot prove ended; once it
    is proven ended with no successor, nobody owns the record and it is offered. A
    record carrying only a typed id is another's whether that session runs or ended. A
    record naming no writer is never filtered here."""
    import session_identity
    written = session_identity.maker_of(row.get("entities"))
    maker = written or _obligation_maker(row)
    if maker is None or maker[1] == session_id:
        return False
    import peer_request
    current = peer_request.follow({"harness": maker[0], "session_id": maker[1]})
    current = (current["harness"], current["session_id"])
    if current == (harness, session_id):
        return False
    if written is None:
        return True
    liveness = _session_liveness(*current, observation=observation)
    if liveness != "unknown":
        return liveness == "live"
    return current in _known_sessions()


def _requests_answered(row: dict) -> bool:
    """Whether the obligation record's work is over: it names peer requests, every one has its
    final answer, and it names no route (whose result may still be unreceived)."""
    try:
        import peer_request
        from fleet.session_work import request_ids, route_ids
        named = request_ids(row)
        return bool(named) and not route_ids(row) and all(
            (peer_request.load(request_id) or {}).get("state") == "final" for request_id in named)
    except Exception:  # noqa: BLE001 - an unread request keeps the record open
        return False


def _open_work(harness: str, session_id: str, observation=None,
               launchers=(), tagged=None, resting=None) -> tuple[list[str], list[str]]:
    """``(open work, awaiting the user)`` headlines for the holder's repository from the
    existing Fleet work source (``fleet.session_work.observe``); ([], []) when unknown.
    The list ``tagged`` also takes those of the second that their writer tagged so, and ``resting``
    those in neither: nothing is to be done about them before their day (``_rests``).
    ``observation`` is the pass's shared liveness reading, reused for request recipients.
    ``launchers`` are the holder's own targets: a route one of them launched is the
    holder's hand-off too (steward → target → route)."""
    cwd = _holder_cwd(harness, session_id)
    if not cwd:
        return [], []
    try:
        tools = _UTILITIES.parent / "tools"
        if str(tools) not in sys.path:
            sys.path.insert(0, str(tools))
        from fleet.collectors import memory
        from fleet.session_work import observe
        rows, _watched = observe(cwd)
    except Exception:  # noqa: BLE001 - backlog is optional evidence
        return [], []
    # Only this repository's records are this steward's to assign: the work
    # source groups by project name, so a record whose origin/repository (or
    # the session it names) positively belongs to another repository is not
    # offered here (12-11). An origin that cannot be told never hides work.
    holder_key, holder_label = _repo_key(cwd), _holder_label(cwd)
    holder_git = _holder_git_origin(cwd, holder_key)
    open_rows = []
    for row in rows or ():
        row = row if isinstance(row, dict) else {}
        headline = " ".join(str(row.get("headline") or "").split())
        if not headline:
            continue
        try:
            if not _is_open_work(memory, row):
                continue
        except Exception:  # noqa: BLE001
            continue
        origin = row.get("cwd_origin") or row.get("repository") or ""
        if _same_repository(origin, holder_key, holder_label, memory, holder_git) is False:
            continue
        if _foreign_named_session(row, holder_key, holder_label, memory, holder_git):
            continue
        # Another session's promise is not this check's to assign.
        if str(row.get("type") or "").casefold() in _OBLIGATION_TYPES \
                and _others_obligation(row, harness, session_id, observation):
            continue
        if _rests(headline):
            if resting is not None:
                resting.append(headline)
            continue
        open_rows.append((row, headline))
    # Work handed to a route whose worker runs now is the route's, not this session's to do:
    # it comes back as the route's own completion. A finished route's unreceived result and
    # a record with no running route, or one that also names a finished route or a route
    # neither this session nor one of its targets holds, stay open work. Work named by a
    # peer request this session sent and still open is the recipient's until its final
    # report, unless that recipient has ended. An obligation record whose named requests all
    # have their final answer is finished.
    parents = {session_id, *launchers} - {None, ""}
    try:
        from fleet.session_work import delegated
        handed = {id(row) for row in delegated(
            [row for row, _ in open_rows], lambda ids: _running_routes(ids, parents),
            lambda ids: _sent_open_requests(ids, harness, session_id, observation))}
    except Exception:  # noqa: BLE001
        handed = set()
    work, decisions = [], []
    for row, headline in open_rows:
        if _is_user_decision(row, headline):
            decisions.append(headline)
            if tagged is not None and _tagged_user_decision(row):
                tagged.append(headline)
        elif id(row) not in handed and not (
                str(row.get("type") or "").casefold() in _OBLIGATION_TYPES and _requests_answered(row)):
            work.append(headline)
    return work, decisions


def _sent_open_requests(request_ids, harness, session_id, observation=None) -> set:
    """Which of these peer request ids this session sent (or its confirmed predecessor) and
    are still open to a recipient that has not ended, from the request records and the
    existing liveness reading; an unreadable record is not one, an unknown recipient is."""
    import peer_request
    me = {"harness": harness, "session_id": session_id}
    sent = set()
    for request_id in request_ids:
        record = peer_request.load(request_id)
        if (record is not None and record["state"] in peer_request._OPEN_STATES
                and peer_request._same(peer_request.current_requester(record), me)):
            recipient = peer_request.current_recipient(record)
            if recipient.get("server") or _session_liveness(recipient["harness"], recipient["session_id"],
                                 observation=observation) != "ended":
                sent.add(request_id)
    return sent


def _running_routes(route_ids, session_ids) -> set:
    """Which of these route ids one of ``session_ids`` holds now and still have a live worker,
    from the existing dispatch observer."""
    import dispatch_supervision
    import session_notice
    return dispatch_supervision.running_route_ids(
        session_notice._registry(None), route_ids, set(session_ids))


def _is_sender_delay_notice(row: dict) -> bool:
    """Whether ``row`` is the automatic sender delay notice for an overdue message.

    That notice is prepared for the overdue message's sender with the recipient
    recorded as its ``from``, so the runtime filter alone misses it: it is the
    ``delay-notice:<ref>`` ref (and ``sender-delay-notice`` receipt) of a row whose
    body says the sender's own message is still pending delivery. The ref survives
    a delivery attempt that rewrites the receipt, so it decides first."""
    if any(isinstance(ref, str) and ref.startswith("delay-notice:")
           for ref in row.get("refs") or ()):
        return True
    if row.get("receipt") == "sender-delay-notice":
        return True
    text = row.get("text") or row.get("body") or ""
    return isinstance(text, str) and bool(_SENDER_DELAY_NOTICE_RE.search(text))


def _pending_count(module, harness: str, session_id) -> int:
    """Peer requests another session sent to ``session_id`` that it has not received yet.

    A runtime notice (``from.harness == "runtime"``: route completions, experiment
    finals and this check's own notice) is not a peer request: its non-delivery is the
    duty's own ``undelivered_notices``, and counting it would let the check's notice
    become the next check's work. A sender delay notice is not one either: it tells
    this session that a message it sent is still awaiting delivery, so counting it
    would nag the holder about its own undelivered notices forever."""
    if module is None or not session_id:
        return 0
    from peer_request import codex_queue_hold, withdrawn
    try:
        rows = module.pending_messages({"harness": harness, "session_id": session_id})
    except Exception:  # noqa: BLE001
        return 0

    def _withdrawn(row):
        # A superseded revision row of a request that later went final (or was
        # cancelled) is already judged unsendable by `peer_request.withdrawn`;
        # counting it would nag forever over a request that is over.
        try:
            return withdrawn(row)
        except Exception:  # noqa: BLE001 -- an unreadable request record never hides a live request
            return False

    return len([row for row in rows or ()
                if (row.get("state") == "pending" or codex_queue_hold(row))
                and (row.get("from") or {}).get("harness") != "runtime"
                and not _is_sender_delay_notice(row)
                and not _withdrawn(row)])


def _observe_lab(cwds) -> dict:
    """One shared board read per target artifact root; optional, read-only evidence."""
    if not cwds:
        return {}
    try:
        from fleet.collectors.project_status import artifact_root
        roots = {root for cwd in sorted(cwds) if (root := artifact_root(cwd))}
        if not roots:
            return {}
        import experiment_board
        import experiment_catalog
    except Exception:  # noqa: BLE001 - LAB must not disable the existing check
        return {}
    lab = {}
    for root in sorted(roots):
        try:
            if not experiment_catalog.catalog_path(Path(root)).is_file():
                continue
            board, _ = experiment_board.read(Path(root))
            if board["catalog"]["status"] != "ok":
                continue
            groups = []
            for group in board["groups"]:
                headline = group["headline"]
                groups.append({"name": group["name"],
                               **{key: group["counts"][key] for key in ("failed", "stagnant", "unknown")},
                               "headline_name": headline["name"],
                               "rows": [{key: row[key] for key in
                                         ("condition_id", "run_id", "started_at", "unknown_flag")}
                                        for row in group["rows"]]})
            lab[root] = {**{key: board["totals"][key] for key in ("failed", "stagnant", "unknown")},
                         "unlinked": board["unlinked"]["count"],
                         "unlinked_run_ids": board["unlinked"]["run_ids"], "groups": groups}
        except Exception:  # noqa: BLE001 - missing/broken optional evidence changes no duty behavior
            continue
    return lab


def _lab_text():
    def load():
        path = _UTILITIES.parent / "tools" / "i18n" / "ui_text.py"
        spec = importlib.util.spec_from_file_location("_steward_ui_text", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    return _module("ui_text", load).translator()


def _lab_id(root: str, *identity) -> str:
    # Fixed-size nameplates keep 1024 entries within the duty store's 128 KiB limit.
    return hashlib.sha256(json.dumps([root, *identity]).encode()).hexdigest()


def _lab_run_ids(root: str, group: dict) -> list[str]:
    ids = []
    for row in group.get("rows", []):
        if row["unknown_flag"]:
            identity = ("condition", row["condition_id"], row.get("run_id"))
            ids.append(_lab_id(root, *identity))
            if row.get("started_at") is not None:
                ids.append(_lab_id(root, *identity, row["started_at"]))
    return ids


def _lab_summary(observation: dict, notified) -> tuple[str, str, dict]:
    """Counts always fit first; one optional name pair never controls memory or wake."""
    labs = observation.get("lab") or {}
    if not labs:
        return "", "", {}
    t = _lab_text()
    groups = [(root, group) for root, lab in labs.items() for group in lab["groups"]]
    ids = [rid for root, group in groups for rid in _lab_run_ids(root, group)]
    ids += [_lab_id(root, "unlinked", rid)
            for root, lab in labs.items() for rid in lab.get("unlinked_run_ids", [])]
    # Only the id-less tail needs a count watermark; named runs use identities.
    overflow = {_lab_id(root, "unlinked-overflow"): lab["unlinked"] for root, lab in labs.items()
                if lab["unlinked"] > len(lab.get("unlinked_run_ids", []))}
    if len(ids) > _MAX_LAB_MEMORY:
        # More nameplates are visible than the memory holds: remember their number, so the
        # count is announced once and then stays quiet until it grows.
        ids, overflow = [], {**overflow, _lab_id("visible-overflow"): len(ids)}
    # The head, the Fleet line and this line name a run without a catalog name with one word.
    line = "LAB: " + "·".join(
        t("fleet.lab.n_" + word, n=sum(lab[key] for lab in labs.values()))
        for key, word in (("unknown", "unknown"), ("unlinked", "unnamed"),
                          ("failed", "failed"), ("stagnant", "stagnant")))
    if len(groups) > 1:
        line += " (" + t("fleet.lab.n_groups", n=len(groups)) + ")"
    selected = next((group for root, group in groups
                     if set(_lab_run_ids(root, group)) - set(notified)),
                    groups[0][1] if groups else None)
    names = (", " + t("fleet.lab.look_now", name=
             f"{selected['name']} — {selected['headline_name']}")
             if selected and selected["name"] and selected["headline_name"] else "")
    return line, names, {**dict.fromkeys(ids, 1), **overflow}


def _preboot_unfinished(session_id):
    """``(interrupted, unknown)`` among this session's own open attempts.

    Only attempts registered under this session count: another steward's interrupted work is not offered
    here, and its mere presence must not keep every check awake. Interrupted
    means the retained governor identity proves a previous kernel boot
    (`previous_boot_evidence`, the same proof quiescence settles on). An open
    attempt with no retained identity counts as unknown — its boot is never
    invented. Reads the cached registry generation (`_registry_view`), never a
    fresh whole-registry parse; an unreadable view reads as ([], 0)."""
    try:
        view = _registry_view()
        if view is None or view.completeness_reason or not view.record_count:
            return [], 0
        from resource_run_registry import previous_boot_evidence, recorded_governor_identity
    except Exception:  # noqa: BLE001 - an unknown registry invents no bundle
        return [], 0
    interrupted, unknown, seen = [], 0, set()
    for record in view.completion_parent_records(session_id):
        meta = record.completion_metadata()
        aid = meta.get("attempt_id")
        if not aid or aid in seen:
            continue
        seen.add(aid)
        last = view.handover_attempt(aid)
        if last and last[0] == "done":
            continue
        try:
            identity = recorded_governor_identity(meta)
            proven = previous_boot_evidence(identity) if identity else None
        except Exception:  # noqa: BLE001 - unreadable evidence counts as unknown, not interrupted
            identity, proven = None, None
        if identity is None:
            unknown += 1
        elif proven:
            interrupted.append({"attempt_id": aid,
                                "route_id": meta.get("owner_route_id") or meta.get("route_id") or "",
                                "route_file": meta.get("owner_route_file") or meta.get("route_file") or ""})
    interrupted.sort(key=lambda item: item["attempt_id"])
    return interrupted, unknown


def _mark_route_waits(view, targets: list) -> None:
    """Set ``route_running`` on a waiting target whose own launched route has a live worker:
    it waits on that route and is not free to take work. An unreadable observer marks nothing."""
    if view is None:
        return
    try:
        launched = {}
        for target in targets:
            sid = target.get("session_id")
            if not sid or not _waiting(target):
                continue
            routes = set()
            for record in view.completion_parent_records(sid):
                if record.status in {"open", "running"}:
                    meta = record.completion_metadata()
                    routes.add(meta.get("owner_route_id") or meta.get("route_id") or "")
            if routes - {""}:
                launched[sid] = routes - {""}
        if not launched:
            return
        running = _running_routes(set().union(*launched.values()), set(launched))
    except Exception:  # noqa: BLE001 - optional evidence, as for handed-off work
        return
    for target in targets:
        if launched.get(target.get("session_id"), set()) & running:
            target["route_running"] = True


def _observe_role(harness: str, session_id: str) -> dict:
    """``{"targets": [{name, harness, session_id, state, liveness, owed, route_running}],
    "pending_messages": n, "open_work": [headline, ...], "user_decisions": [headline, ...],
    "lab": {root: counts_and_group_names}}``
    for this holder's own winner targets only; ``owed`` and ``pending_messages`` count peer
    requests queued but not yet delivered to that target or to the holder."""
    collector = _collector()
    try:
        module = collector._peer_message_module() if collector is not None else None
    except Exception:  # noqa: BLE001
        module = None
    targets = []
    cwds = set()
    agents = ()
    censuses = {}
    flagged = False
    observation = _end_observation()
    if collector is not None:
        # Native registry rows only (as `_holder_cwd` and `grant_steward`): no Herdr agent list. An entry a person's
        # /clear left on the target's old ID is that target's row, its state read by the ID it has now (12-09).
        rows = _role_rows(collector)
        _complete_started_targets(harness, session_id, rows)
        resolved = collector.role_targets(harness, session_id, sessions=rows, include_native=True) or []
        unresolved_reader = getattr(collector, "unresolved_role_targets", None)
        unresolved = unresolved_reader(harness, session_id, sessions=rows) if callable(unresolved_reader) else []
        for target in [*resolved, *unresolved]:
            t_harness = str(target.get("harness") or "").lower()
            t_sid = target.get("session_id")
            try:
                from peer_steward_native import native_agent
                payload = native_agent(t_harness, t_sid)
                agent = (payload or {}).get("result", {}).get("agent")
            except Exception:
                agent = None
            if target.get("unresolved"):
                agent = None
            if not target.get("unresolved"):
                directories = {row.cwd for row in rows if getattr(row, "cwd", None)
                               and getattr(row, "harness", None) == t_harness
                               and t_sid in (getattr(row, "session_id", None),
                                             *(getattr(row, "session_aliases", None) or ()))}
                if not directories and (agent or {}).get("cwd"):
                    directories.add(agent["cwd"])
                cwds.update(directories)
            state = (agent or {}).get("agent_status") or "unknown"
            liveness = (_session_liveness(t_harness, t_sid, agents, observation)
                        if t_sid else "unknown")
            if liveness != "live" and _window_closed_target(target, censuses):
                continue  # its own window closed and it lives nowhere else: it ended there
            targets.append({
                "name": str(target.get("name") or (t_sid or "-")[:8]),
                "harness": t_harness or "-", "session_id": t_sid,
                "state": state,
                "turn_mark": (agent or {}).get("turn_mark"),
                "liveness": liveness,
                **({"unresolved": True} if target.get("unresolved") else {}),
                "owed": _pending_count(module, t_harness, t_sid)})
        try:  # `_role_flagged` from what is already read; no targets, no flag question
            flagged = bool(resolved) and bool(collector.role_flag(
                harness, session_id, sessions=rows, _targets=resolved, observation=observation))
        except Exception:  # noqa: BLE001 - an unknown flag adds nothing
            flagged = False
    _lengthen_shared_prefixes(targets)
    view = _registry_view()
    _mark_route_waits(view, targets)
    # Route counts are for a flagged steward only, all from one registry generation.
    counted = view if flagged else None
    from dispatch_supervision import open_route_count as count
    for target in targets:  # a waiting target may be waiting on routes it launched itself
        if counted is not None and _waiting(target) and target.get("session_id"):
            target["open_routes"] = count(counted, target["session_id"])
    pending = _pending_count(module, harness, session_id)
    tagged: list[str] = []
    resting: list[str] = []
    work, decisions = _open_work(harness, session_id, observation, [
        t["session_id"] for t in targets if t.get("session_id") and not t.get("unresolved")], tagged, resting)
    lab = _observe_lab(cwds)
    interrupted, unknown = _preboot_unfinished(session_id)
    bundle = {"attempts": interrupted, "unknown": unknown} if interrupted else None
    return {"targets": targets, "pending_messages": pending,
            "open_work": work, "user_decisions": decisions, "lab": lab,
            "tagged": tagged, "asked": _asked_on_panel(harness, session_id), "resting": resting,
            "flagged": flagged, "parented_routes": count(counted, session_id),
            "preboot_unfinished": bundle}


def _registry_view():
    """The dispatch registry's current generation, or None when it cannot be read. The read
    takes no file lock, so it never waits on a writer."""
    try:
        import session_notice
        from dispatch_registry_cache import registry_view
        return registry_view(session_notice._registry(None))
    except Exception:  # noqa: BLE001 - a count is a hint; the check goes on without it
        return None


def _window_closed_target(target: dict, censuses: dict) -> bool:
    """Whether the target's own Herdr window is gone in a complete census of its server.

    `start`, `watch` and `wait` record the pane they saw and that pane's server (Herdr
    pane ids repeat across servers), and the census reads that server alone. An entry
    with no recorded server, a tmux pane, an unanswered or incomplete census, or a pane
    still listed keeps the target. One census per server per check."""
    pane, server = target.get("pane"), target.get("server")
    if (not isinstance(pane, str) or not pane or pane.startswith("%")
            or not isinstance(server, str) or not server):
        return False
    if server.startswith("tmux:"):
        return False
    try:
        import herdr_observation
        if server not in censuses:
            censuses[server] = herdr_observation.pane_census(session=server)
        return herdr_observation.confirms_absence(censuses[server], pane, endpoint=server)
    except Exception:  # noqa: BLE001 - an unreadable census keeps the target listed
        return False


def _lengthen_shared_prefixes(targets: list) -> None:
    """Two targets named only by the first 8 characters of different session ids keep
    them apart: each such name is lengthened to the shortest prefix that differs."""
    nameless = [t for t in targets if t.get("session_id") and t["name"] == t["session_id"][:8]]
    for target in nameless:
        others = [o["session_id"] for o in nameless
                  if o is not target and o["session_id"] != target["session_id"]
                  and o["session_id"][:8] == target["session_id"][:8]]
        if not others:
            continue
        sid, length = target["session_id"], 8
        while length < len(sid) and any(other[:length] == sid[:length] for other in others):
            length += 1
        target["name"] = sid[:length]


def _queued_for(target: dict) -> int:
    """Peer requests still queued for a target that can receive them; an ended session's
    undeliverable rows are not remaining work."""
    return 0 if target.get("liveness") == "ended" else int(target.get("owed") or 0)


def _remaining(observation: dict) -> bool:
    """Whether open work (at rest or not), a user decision or a request for this role remains.

    A peer request queued for a target is the runtime's delivery, not a next action
    the steward can take; it no longer keeps the check awake."""
    return bool(observation.get("open_work")) or bool(observation.get("user_decisions")) \
        or bool(observation.get("resting")) \
        or bool(observation.get("preboot_unfinished")) \
        or observation.get("pending_messages", 0) > 0


def _waiting(target: dict) -> bool:
    return target.get("liveness") != "ended" and target.get("state") in _WAITING_STATES


def _turn_binding(mark) -> str | None:
    """A short binding for one target's last-turn mark, never the mark itself."""
    if mark is None:
        return None
    return hashlib.sha256(str(mark).encode()).hexdigest()[:12]


def _track_waiting(previous, targets: list[dict], now: float, previous_marks=None):
    """``({session_id: first-seen-waiting ts}, {session_id: turn binding})`` for targets
    waiting now, from this duty's own earlier observations; a target that resumed work
    drops out. A target whose last turn changed between observations worked in between,
    so its wait counts from this observation; a missing or unchanged mark keeps the
    earlier start (older observations recorded no mark at all)."""
    previous = previous if isinstance(previous, dict) else {}
    previous_marks = previous_marks if isinstance(previous_marks, dict) else {}
    result, marks = {}, {}
    for target in targets:
        sid = str(target.get("session_id") or "")
        if sid and _waiting(target):
            mark = _turn_binding(target.get("turn_mark"))
            if mark is not None:
                marks[sid] = mark
            try:
                first = float(previous.get(sid, now))
            except (TypeError, ValueError):
                first = now
            before = previous_marks.get(sid)
            if mark is not None and before is not None and mark != before:
                first = now
            result[sid] = min(first, now)
    return result, marks


def _label(name: str) -> str:
    name = str(name or "-")
    return name if name.startswith("[") else f"[{name}]"


def waiting_targets(observation: dict, waiting_since=None, now: float | None = None,
                    *, style="check") -> list[str]:
    """Live targets waiting for their next step with no request queued (``_waiting``), longest
    first, with the open routes each parents itself (``open_routes``; left out when unread):
    ``check`` ``[b2] 182 min (3 open routes)``, ``notice`` ``[b2] 3 h · 3 routes``. One seen
    waiting just now has no time."""
    now = _now() if now is None else now
    rows = []
    for t in observation.get("targets") or ():
        if not _waiting(t) or _queued_for(t):
            continue
        routes = t.get("open_routes")
        minutes = int(max(0.0, now - float((waiting_since or {}).get(str(t.get("session_id")), now))) // 60)
        span = f" {minutes // 60} h" if style == "notice" and minutes >= 120 else f" {minutes} min" if minutes else ""
        if isinstance(routes, int):
            span += (f" ({routes} open route{'' if routes == 1 else 's'})" if style == "check"
                     else f" · {routes} route{'' if routes == 1 else 's'}" if routes else " · none")
        rows.append((-minutes, _label(t["name"]) + span))
    return [text for _key, text in sorted(rows, key=lambda row: row[0])]


def _streams_tails(seen: dict, waiting_since, now) -> list[str]:
    """The notice's closing piece, fullest first: routes held and idle targets with theirs."""
    count = seen.get("parented_routes")
    held = (f"You parent {count} open route{'' if count == 1 else 's'}"
            if isinstance(count, int) and count > 0 else "")
    waiting = waiting_targets(seen, waiting_since, now, style="notice")
    tails = []
    for shown in range(len(waiting), -1, -1):
        names = ", ".join(waiting[:shown]) + (f", +{len(waiting) - shown} more" if shown < len(waiting) else "")
        part = ("idle: " if held else "Idle: ") + names if shown else ""
        text = "; ".join(item for item in (held, part) if item)
        if text:
            tails.append(" | " + text + ".")
    return tails


def next_actions(observation: dict, waiting_since=None, now: float | None = None) -> list[str]:
    """Open work with conditional options, then decisions awaiting the user.

    Each eligible waiting target is offered at most once; queued requests and reboot
    interruptions retain their existing priority. A decision already asked on the panel
    (``_to_raise``) is nothing to do before the answer. Empty when nothing remains to do.
    """
    now = _now() if now is None else now
    waiting_since = waiting_since or {}
    targets = observation["targets"]
    work = [h if len(h) <= _MAX_HEADLINE else h[:_MAX_HEADLINE - 1] + "…"
            for h in observation.get("open_work") or ()]
    waiting = sorted((t for t in targets
                      if _waiting(t) and not _queued_for(t) and not t.get("route_running")),
                     key=lambda t: waiting_since.get(str(t.get("session_id")), now))
    actions = []
    for index, headline in enumerate(work):
        line = f"open: {headline} → one-off: start a route"
        if index < len(waiting):
            target = waiting[index]
            minutes = int(max(0.0, now - float(waiting_since.get(str(target.get("session_id")), now))) // 60)
            since = f" {minutes} min" if minutes else ""
            line += f" · ongoing duty: give it to a waiting window ({_label(target['name'])}{since})"
        actions.append(line)
    unless = " unless it is on the panel" if observation.get("asked") else ""
    for headline in _to_raise(observation):
        short = headline if len(headline) <= _MAX_HEADLINE else headline[:_MAX_HEADLINE - 1] + "…"
        actions.append(f"awaiting user decision: {short} → raise it to the user{unless}")
    pending = int(observation.get("pending_messages") or 0)
    if pending:
        actions.insert(0, f"{pending} peer request(s) queued for you → handle them as they arrive")
    bundle = observation.get("preboot_unfinished") or {}
    attempts = bundle.get("attempts") or ()
    if attempts:
        shown = ", ".join(f"{a.get('route_id') or '-'} {a.get('attempt_id')}" for a in attempts[:3])
        more = f" +{len(attempts) - 3} more" if len(attempts) > 3 else ""
        unknown = int(bundle.get("unknown") or 0)
        extra = f" · unknown boot {unknown}" if unknown else ""
        route_file = next((a.get("route_file") for a in attempts if a.get("route_file")), "")
        resume = (f" → resume: capability-route.py start --route {route_file}"
                  f" · close instead: capability-route.py close --route {route_file}"
                  if route_file else " → resume or close from its route")
        actions.insert(0, f"interrupted by reboot ({len(attempts)}): {shown}{more}{extra}{resume}")
    return actions


def _signature(action: str, observation: dict) -> str:
    rows = sorted((t["name"], t["harness"], str(t["session_id"]), t["state"], t["liveness"],
                   int(t.get("owed") or 0))
                  for t in observation["targets"])
    bundle = observation.get("preboot_unfinished") or {}
    raw = repr((action, rows, observation["pending_messages"],
                tuple(observation.get("open_work") or ()),
                tuple(observation.get("user_decisions") or ()),
                tuple(a.get("attempt_id") for a in bundle.get("attempts") or ()),
                int(bundle.get("unknown") or 0)))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _none_live(observation: dict) -> bool:
    """Every target has ended (or never proved live): nobody is left to watch or assign to."""
    return not any(t["liveness"] != "ended" for t in observation["targets"]
                   if not t.get("unresolved") or t["liveness"] == "live")


def _quiet_signature(observation: dict) -> str:
    """What a role with no live target is quiet about: its targets alone.

    The holder's own open records, decisions and queued requests reach it on their own
    (its memory, its prompts, the courier); with nobody left to watch or to take work
    they open no turn. A live idle target keeps the full signature: new work is for it."""
    rows = sorted((t["name"], t["harness"], str(t["session_id"]), t["state"], t["liveness"])
                  for t in observation["targets"])
    return hashlib.sha256(repr(("quiet", rows)).encode("utf-8")).hexdigest()[:16]


def _quiet(observation: dict) -> bool:
    """No live unfinished target: an unchanged state sends no further model turn. Open
    records alone do not repeat; a live unfinished target is checked every interval.
    Unresolved targets remain visible, but only repeat when positively live. Only an
    idle target whose outstanding row is a queued peer request is the runtime's
    delivery; a working target with one is still checked every interval. While all that
    remains waits for an answer asked on the panel or for its day, idle targets with no route
    running have nothing to be given."""
    waits = bool(observation.get("user_decisions") or observation.get("resting")) and not next_actions(observation)
    return not any(t["state"] != "done" and t["liveness"] != "ended"
                   and not (_queued_for(t) and t["state"] == "idle")
                   and not (waits and _waiting(t) and not t.get("route_running"))
                   for t in observation["targets"]
                   if not t.get("unresolved") or t["liveness"] == "live")


def _classify(observation: dict) -> str:
    """Release or tidy advice only when nothing remains; remaining work names next steps."""
    targets = observation["targets"]
    if _remaining(observation):
        return "assign-next" if next_actions(observation) else "run-steward-check"
    if not targets:
        return "release-if-idle"
    if all(t["state"] == "done" or t["liveness"] == "ended" for t in targets):
        return "tidy-and-release"
    return "run-steward-check"


def _asked_tail(observation: dict) -> str:
    return TEXT_ASKED.format(count=observation["asked"]) if observation.get("asked") else ""


def _actions_text(actions: list[str], limit: int | None = None, *, max_actions=_MAX_ACTIONS, tail="") -> str:
    """The assign-next notice within the carrier's text limit."""
    import session_notice
    limit = session_notice.MAX_TEXT if limit is None else limit
    shown = list(actions[:max_actions])
    while True:
        more = len(actions) - len(shown)
        joined = "; ".join([*shown, *([f"+{more} more"] if more else [])])
        text = TEXT_ASSIGN_NEXT.format(actions=joined) + tail
        if len(text) <= limit or not shown:
            return text
        shown.pop()


def _notice_text(base: str, seen: dict, action: str, key: str, waiting_since, now,
                 line="", names="") -> str:
    """Reserve all LAB counts, then fit whole actions/targets and one whole name pair."""
    import session_notice
    actions = next_actions(seen, waiting_since, now) if action == "assign-next" else None
    maximum = min(len(actions), _MAX_ACTIONS) if actions is not None else _MAX_NAMES

    def fits(text):
        try:
            session_notice.validate({"schema_version": 1, "kind": "notice",
                "subject": "steward-check", "text": text, "required_action": action, "key": key})
            return True
        except ValueError:
            return False

    for count in range(maximum, -1, -1):
        advice = base
        if actions is not None:
            advice = _actions_text(actions, max_actions=count, tail=_asked_tail(seen))
        elif action == "tidy-and-release":
            advice = TEXT_TIDY_AND_RELEASE.format(count=len(seen["targets"]),
                                                 names=_names(seen["targets"], count))
        text = " ".join((advice + (" | " + line if line else "")).split())
        if fits(text):
            text = text + names if names and fits(text + names) else text
            tails = (_streams_tails(seen, waiting_since, now) if seen.get("flagged")
                     and action in ("assign-next", "run-steward-check") else ())
            return next((text + tail for tail in tails if fits(text + tail)), text)
    return base


# ---------------------------------------------------------------- notices

def _notice_key(harness: str, session_id: str, epoch: str, cycle: int) -> str:
    return f"{NOTICE_KEY_PREFIX}{harness}:{session_id}:{epoch}:{cycle}"


def _delivery_id(key: str) -> str:
    return "delivery-" + hashlib.sha256(f"notice\0{key}".encode()).hexdigest()


def _notice_root() -> Path:
    import session_notice
    return session_notice._registry(None).resolve().parent


def _notice_record(session_id: str, delivery_id: str):
    import dispatch_pending_delivery as pending
    try:
        return pending.read(_notice_root(), session_id, delivery_id)
    except Exception:  # noqa: BLE001
        return None


def _retire_notice(session_id: str, delivery_id: str, owner: str, deadline=None) -> bool:
    """Close an undelivered notice (True when it did; one claimed past ``deadline`` goes as it would have);
    a claimed one is closed by the carrier through ``session_notice.notice_is_current``."""
    import dispatch_pending_delivery as pending
    try:
        root, claimant = _notice_root(), "steward-check-retire:" + owner
        record = pending.read(root, session_id, delivery_id)
        if record is None or record.get("state") != "pending":
            return False
        pending.claim(root, session_id, delivery_id, claim_owner=claimant, lease_seconds=30,
                      require_generation_proof=False)
        if deadline is not None and time.monotonic() > deadline:
            pending.release_claim(root, session_id, delivery_id, claim_owner=claimant)
            return False
        pending.reject_claimed(root, session_id, delivery_id, claim_owner=claimant,
                               reason="notice-obligation-resolved")
        return True
    except Exception:  # noqa: BLE001 - the carrier-side currency check covers the rest
        return False


def _parse_key(key: str):
    if not key.startswith(NOTICE_KEY_PREFIX):
        return None
    harness, _, rest = key[len(NOTICE_KEY_PREFIX):].partition(":")
    parts = rest.rsplit(":", 2)
    if not harness or len(parts) != 3 or not parts[0]:
        return None
    return harness, parts[0], parts[1], parts[2]


def notice_is_current(record: dict) -> bool:
    """True only while the duty still vouches for this exact notice."""
    try:
        parsed = _parse_key(str((record.get("receipt") or {}).get("key") or ""))
        if parsed is None:
            return True
        harness, session_id, epoch, _cycle = parsed
        duty = _store().get(duty_id(harness, session_id))
        if not _active(duty):
            return False
        observation = duty.get("observation") or {}
        if (observation.get("epoch") != epoch
                or observation.get("notice_delivery_id") != record.get("delivery_id")):
            return False
        return bool(_role_held(harness, session_id)["held"])
    except Exception:  # noqa: BLE001 - unknown evidence stays recoverable
        return True


def _unsent(observation: dict) -> dict:
    """An undelivered notice takes back its quiet mark and the LAB runs it alone announced (its tail)."""
    quiet, count = observation.get("unsent") or (observation.get("quiet_signature"), 0)
    lab = observation.get("lab_notified") or []
    return {**observation, "quiet_signature": quiet, "lab_notified": lab[:max(0, len(lab) - count)]}


def chose_again(harness: str, session_id: str, *, target=None, target_cwd=None, repository=None):
    """The steward took a new target or let one go. Under that choice's locks this decides what to take back: the
    notice waiting now, unless the target's cwd (else session row) is in another repository (communication). The
    returned thread rejects it if still pending (the runner unsends it), joined after the locks for a second."""
    duty = duty_id(harness, session_id)
    waiting = ((_store().get(duty) or {}).get("observation") or {}).get("notice_delivery_id")
    if waiting and repository:
        collector = _collector()
        there = (collector._repository_key(target_cwd) if target_cwd else target and collector.repository_for_session(
            *target, sessions=collector._registry_sessions()))
        waiting = waiting if there in (None, repository) else None
    if waiting:
        worker = threading.Thread(target=_retire_notice, args=(session_id, waiting, duty, time.monotonic() + 1.0), daemon=True)
        worker.start()
        return worker


# ---------------------------------------------------------------- duty lifecycle

def _new_observation(now: float, *, anchor=None, last_checked=None, reason="registered") -> dict:
    return {"phase": "scheduled", "epoch": os.urandom(8).hex(), "cycle": 0,
            "anchor": float(now if anchor is None else anchor), "notified_at": None,
            "notice_delivery_id": None, "last_checked": last_checked, "skipped": 0,
            "reason": reason, "quiet_signature": None, "check_signature": None}


def _ensure_runner(store) -> None:
    try:
        import peer_obligations
        if not peer_obligations.ensure_normal_runner(store.state_root):
            peer_obligations.request_dispatch_reconciliation(store.state_root)
    except Exception:  # noqa: BLE001 - the next lifecycle bridge retries
        pass


def duty_intent(harness: str):
    """The check record's intent (`register`, `_check_on`); None: the harness has no carrier, no check."""
    from harness_capabilities import parent_completion
    carrier = parent_completion(harness).get("carrier")
    return {"carrier": carrier, "schema": 1} if carrier else None


def _take_over_record(st, duty: str, identity: dict, intent: dict) -> dict:
    """This holder's record with another intent (a renamed carrier) is rewritten in place under the duty
    lock, schedule kept; one this code cannot read gives way (broken, oversized, another schema); I/O fails."""
    immutable = {"kind": DUTY_KIND, "identity": identity, **intent}
    fd = st._lock(duty)
    try:
        path = st._record_path(duty)
        try:
            current = st.get(duty)
        except ValueError:  # ObligationError
            path.read_bytes()  # an I/O error raises here
            path.unlink(missing_ok=True)
            current = None
        if current is not None and current.get("intent") != immutable:
            st._write_record(path, {**current, "intent": immutable,
                                    "revision": int(current.get("revision") or 0) + 1})
    finally:
        os.close(fd)
    return st.create(duty, DUTY_KIND, identity, intent)


def register(harness: str, session_id: str, *, now: float | None = None,
             anchor: float | None = None, store=None, ensure_runner: bool = True):
    """Idempotent: a pending duty is untouched; a complete one is reactivated."""
    if not harness or not session_id:
        return None
    try:
        import peer_obligations
        intent = duty_intent(harness)
        if intent is None:
            return None
        st = _store(store)
        now = _now() if now is None else now
        duty, identity = duty_id(harness, session_id), {"harness": harness, "session_id": session_id}
        try:
            record = st.create(duty, DUTY_KIND, identity, intent)
        except peer_obligations.ObligationError:
            record = _take_over_record(st, duty, identity, intent)
        changed = False
        if record.get("state") in _TERMINAL:
            prior = record.get("observation") or {}
            record = st.update(
                record["id"], state="pending", cleanup="pending",
                observation=_new_observation(now, anchor=anchor,
                                             last_checked=prior.get("last_checked"),
                                             reason="reactivated"))
            changed = True
        elif not isinstance(record.get("observation"), dict):
            record = st.update(record["id"], state="pending",
                               observation=_new_observation(now, anchor=anchor))
            changed = True
        if changed and ensure_runner:
            _ensure_runner(st)
        return record
    except Exception:  # noqa: BLE001 - schedule upkeep never fails a grant or release
        return None


def _retire(duty: dict, store, reason: str, *, successor=None, now: float | None = None) -> None:
    harness, session_id = _identity_of(duty)
    observation = dict(duty.get("observation") or {})
    delivery_id = observation.get("notice_delivery_id")
    if successor:
        register(successor[0], successor[1], now=now, anchor=observation.get("anchor"),
                 store=store, ensure_runner=False)
    store.update(duty["id"], state="complete", cleanup="complete",
                 observation={**observation, "phase": "retired", "reason": reason})
    _THROTTLE.pop((duty["id"], "notified"), None)
    if delivery_id:
        _retire_notice(session_id, delivery_id, duty["id"])


def settle_session(harness: str, session_id: str, *, reason: str, store=None):
    """Retire this holder's duty (role released, holder changed, session ended)."""
    try:
        st = _store(store)
        duty = st.get(duty_id(harness, session_id))
        if not _active(duty):
            return None
        _retire(duty, st, reason)
        return st.get(duty["id"])
    except Exception:  # noqa: BLE001
        return None


def _retire_for_role(duty: dict, store, role: dict, now=None) -> None:
    _retire(duty, store, role.get("reason") or "role-released",
            successor=role.get("successor"), now=now)


def _names(targets: list[dict], limit=_MAX_NAMES) -> str:
    names = [t["name"] for t in targets]
    shown = ", ".join(names[:limit])
    return shown + (f" +{len(names) - limit} more" if len(names) > limit else "")


def _throttled(duty_id_: str, kind: str, now: float) -> bool:
    last = _THROTTLE.get((duty_id_, kind))
    if last is not None and 0 <= now - last < NOTIFIED_RECHECK_SECONDS:
        return True
    _THROTTLE[(duty_id_, kind)] = now
    return False


def advance(duty: dict, store, *, now: float | None = None, end_observation=None) -> None:
    """One runner pass for one duty. Before the due time this is a memory comparison.

    ``end_observation`` is the runner pass's shared ``end_observation()``: every duty of
    one pass asks the same live-session question of one process-table reading."""
    if not _active(duty):
        return
    now = _now() if now is None else now
    harness, session_id = _identity_of(duty)
    observation = duty.get("observation")
    if not isinstance(observation, dict) or not observation.get("phase"):
        store.update(duty["id"], state="pending", observation=_new_observation(now))
        return
    phase = observation["phase"]
    if phase == "retired":
        store.update(duty["id"], state="complete", cleanup="complete")
        return
    if not _throttled(duty["id"], "window", now):
        # A cadence for the native window-closed read, not a time condition on the verdict.
        if _release_if_window_closed(duty, store, harness, session_id, now, end_observation):
            return
    if phase == "notified":
        _advance_notified(duty, store, observation, harness, session_id, now)
        return
    if now < float(observation.get("anchor") or 0) + interval_seconds():
        return
    _due(duty, store, observation, harness, session_id, now)


def _advance_notified(duty, store, observation, harness, session_id, now) -> None:
    if _throttled(duty["id"], "notified", now):
        return
    delivery_id = observation.get("notice_delivery_id")
    record = _notice_record(session_id, delivery_id) if delivery_id else None
    state = (record or {}).get("state")
    if state == "acked":
        anchor = max(float(observation.get("anchor") or 0), now,
                     float(observation.get("last_checked") or 0))
        store.update(duty["id"], observation={**observation, "phase": "scheduled",
                                              "anchor": anchor, "reason": "notice-acked"})
    elif state in _OPEN_NOTICE_STATES:
        role = _role_held(harness, session_id)
        if not role["held"]:
            _retire_for_role(duty, store, role, now)
        elif _session_liveness(harness, session_id) == "ended":
            _retire(duty, store, "session-ended", now=now)
    else:  # rejected, expired or gone: schedule from now
        if state == "rejected" and record.get("expiry_reason") == "notice-obligation-resolved":
            observation = _unsent(observation)  # taken back (`chose_again`) or turned down: never received
        store.update(duty["id"], observation={**observation, "phase": "scheduled",
                                              "anchor": now, "reason": f"notice-{state or 'missing'}"})


def _due(duty, store, observation, harness, session_id, now) -> None:
    token = _ROLE_ROWS.set({})  # the flag, its cause and the check read one set of rows
    try:
        _due_pass(duty, store, observation, harness, session_id, now)
    finally:
        _ROLE_ROWS.reset(token)


def _due_pass(duty, store, observation, harness, session_id, now) -> None:
    role = _role_held(harness, session_id)
    if not role["held"]:
        _retire_for_role(duty, store, role, now)
        return
    if _session_liveness(harness, session_id) == "ended":
        _retire(duty, store, "session-ended", now=now)
        return
    # Complete anchored `start` entries before the flag question: an id-less
    # entry alone would otherwise read as no-targets and skip this pass.
    collector = _collector()
    if collector is not None:
        with contextlib.suppress(Exception):  # an unreadable pass fills nothing
            _complete_started_targets(harness, session_id, _role_rows(collector))
    if not _role_flagged(harness, session_id):
        # Evidence without the steward flag (no target Fleet shows):
        # no notice and no model turn; the duty waits for a role or a release.
        store.update(duty["id"], observation={
            **observation, "anchor": now, "skipped": int(observation.get("skipped") or 0) + 1,
            "reason": "no-steward-flag", "cause": _role_flag_cause(harness, session_id)})
        return
    seen = _observe_role(harness, session_id)
    waiting_since, waiting_turns = _track_waiting(
        observation.get("waiting_since"), seen["targets"], now, observation.get("waiting_turns"))
    observation = {**observation, "waiting_since": waiting_since, "waiting_turns": waiting_turns}
    action = _classify(seen)
    retained = dict(observation.get("lab_notified") or [])
    line, names, current = _lab_summary(seen, retained)
    raised = {rid for rid, count in current.items() if count > retained.get(rid, 0)}
    quiet = _quiet(seen)
    signature = _quiet_signature(seen) if quiet and _none_live(seen) else _signature(action, seen)
    if action == "release-if-idle":
        text = TEXT_RELEASE_IF_IDLE
    elif action == "tidy-and-release":
        text = TEXT_TIDY_AND_RELEASE.format(count=len(seen["targets"]), names=_names(seen["targets"]))
    elif action == "assign-next":
        text = _actions_text(next_actions(seen, waiting_since, now), tail=_asked_tail(seen))
    else:
        text = TEXT_RUN_CHECK + _asked_tail(seen)
    cycle = int(observation.get("cycle") or 0)
    key = _notice_key(harness, session_id, observation["epoch"], cycle)
    text = _notice_text(text, seen, action, key, waiting_since, now, line, names)
    if quiet and signature == observation.get("quiet_signature") and not raised:
        store.update(duty["id"], observation={
            **observation, "anchor": now, "skipped": int(observation.get("skipped") or 0) + 1,
            "reason": "quiet-no-change"})
        return
    # List order survives the store's sorted JSON keys. Evict the oldest announcements first.
    # The nameplates seen now go last (the cut never drops a visible one), this notice's new ones last.
    retained.update({rid: max(count, retained.pop(rid, 0)) for rid, count in sorted(current.items(), key=lambda i: i[0] in raised)})
    lab_notified = list(retained.items())[-_MAX_LAB_MEMORY:]
    delivery_id = _delivery_id(key)
    # Record the intent first so a carrier claiming right away already finds the
    # duty vouching for this exact notice.
    sent = {**observation, "phase": "notified", "cycle": cycle + 1, "notified_at": now,
            "notice_delivery_id": delivery_id, "reason": action,
            "quiet_signature": signature if quiet else None, "lab_notified": lab_notified,
            "unsent": [observation.get("quiet_signature"), len(raised)]}
    store.update(duty["id"], observation=sent)
    _THROTTLE[(duty["id"], "notified")] = now
    try:
        import session_notice
        record = session_notice.notify(harness, session_id, key=key, subject="steward-check",
                                       text=text, required_action=action)
    except Exception:  # noqa: BLE001
        record = None
    if record is None:
        store.update(duty["id"], observation={**observation, "anchor": now,
                                              "reason": "notice-unavailable"})


# ---------------------------------------------------------------- reconcile

def _marker_exists(store, harness: str, session_id: str) -> bool:
    safe = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in str(session_id or ""))
    path = Path(store.state_root) / "peer-steward" / str(harness or "unknown") / f"{safe or 'unknown'}.json"
    return path.exists()


def reconcile_self(store=None, *, identity=None) -> None:
    """Register (or retire) the calling session's duty from its own role state."""
    try:
        if identity is None:
            import session_identity
            identity = session_identity.identity()
        harness, session_id = getattr(identity, "harness", ""), getattr(identity, "session_id", "")
        if not harness or not session_id:
            return
        module = getattr(_collector(), "_peer_message_module", None)
        peer_message = module() if module else None
        resume = getattr(peer_message, "observe_steward_resume", None)
        st = _store(store)
        duty = st.get(duty_id(harness, session_id))
        marker = _marker_exists(st, harness, session_id)
        if not marker and not _active(duty):
            return
        if marker and _active(duty):
            if resume:
                resume(harness, session_id)
            return  # consistent; the runner re-verifies at each due time
        role = _role_held(harness, session_id)
        if role["held"]:
            if resume:
                resume(harness, session_id)
            register(harness, session_id, store=st, ensure_runner=False)
        elif _active(duty):
            _retire_for_role(duty, st, role)
    except Exception:  # noqa: BLE001
        return


def reconcile_all(store) -> None:
    """Once per runner start: register every held, not-ended holder.

    It reads only the role relations and one record per holder, never a store
    listing, so the runner's cold pass keeps its I/O shape; a duty whose holder
    lost the role retires at its own next due point (`_due`). One reading of the
    session holders serves every holder; each ended one is read again before release."""
    try:
        relations = _relations()
    except Exception:  # noqa: BLE001
        return
    holders = {}
    for relation in relations:
        holder = relation.get("holder") or {}
        if relation.get("released") is not True and holder.get("harness") and holder.get("sid"):
            holders[(holder["harness"], holder["sid"])] = relation
    if not holders:
        return
    agents = _agents()
    observation = _end_observation()
    for (harness, session_id) in holders:
        try:
            # The shared reading only nominates an ended holder; the release acts on a
            # fresh reading, as in ``_release_if_window_closed``.
            if (_session_liveness(harness, session_id, agents, observation) != "ended"
                    or _session_liveness(harness, session_id, agents,
                                         _end_observation()) != "ended"):
                register(harness, session_id, store=store, ensure_runner=False)
            else:
                module = getattr(_collector(), "_peer_message_module", None)
                peer_message = module() if module else None
                if peer_message:
                    peer_message.release_closed_session(harness, session_id, reason="session-ended")
        except Exception:  # noqa: BLE001
            continue


# ---------------------------------------------------------------- steward check command

def _check_digest(seen: dict) -> str:
    parts = [f"{t['name']}@{t['harness']}={hashlib.sha256(repr((t['state'], t['liveness']) + ((int(t['owed']),) if t.get('owed') else ())).encode()).hexdigest()[:8]}"
             for t in seen["targets"]]
    parts.append("pending=" + str(seen["pending_messages"]))
    if seen.get("open_work"):
        parts.append("open=" + hashlib.sha256(repr(tuple(seen["open_work"])).encode()).hexdigest()[:8])
    if seen.get("user_decisions"):
        parts.append("user=" + hashlib.sha256(repr(tuple(seen["user_decisions"])).encode()).hexdigest()[:8])
    return "|".join(sorted(parts))


def _changes(previous, current: str):
    before = dict(item.rsplit("=", 1) for item in (previous or "pending=0").split("|") if "=" in item)
    after = dict(item.rsplit("=", 1) for item in current.split("|") if "=" in item)
    count = sum(1 for key in set(before) | set(after) if before.get(key) != after.get(key))
    return "none" if count == 0 else count


def goal_lines(session_ids) -> list[str]:
    """At most two open goal documents the steward's recent launches pointed at, one line each."""
    try:
        import goal_line
        import work_intent
        goals = goal_line.recent_goals(session_ids)
        if not goals:
            return []
        t = work_intent.ui_translator()
        return [goal_line.line(goal, root, t) for goal, root in goals]
    except Exception:  # noqa: BLE001 - the check is the same without them
        return []


def open_goal_lines(harness: str, session_ids, now: float) -> list[str]:
    """Every goal of the steward that has not ended, one line each: the ones being worked on (the latest two its launches pointed at
    first), the ones at rest, then the ones that stand still, nobody's among them, and what to do about those."""
    try:
        import goal_line
        import work_intent
        cwd = _holder_cwd(harness, session_ids[0])
        from fleet.collectors.project_status import artifact_root
        root = artifact_root(cwd) if cwd else None
        found = goal_line.open_goals(session_ids, root, now=now) if root else []
        t = work_intent.ui_translator()
        resting, stalled = ([goal_line.still_line(goal, stands, nobody, root, t) for goal, stands, _own, nobody in reversed(found)
                             if stands["state"] == state] for state in ("resting", "stalled"))
        own, going = {os.path.realpath(goal["path"]) for goal, *_ in found}, {}
        doing = [(goal, root) for goal, stands, *_ in found if stands["state"] == "doing"]
        recent = goal_line.recent_goals(session_ids)
        for goal, base in [*(row for row in recent if os.path.realpath(row[0]["path"]) not in own), *doing]:
            going[os.path.realpath(goal["path"])] = goal_line.line(goal, base, t)
        latest = [going.pop(path) for path in (os.path.realpath(goal["path"]) for goal, _base in recent) if path in going]
        return [*latest, *going.values(), *resting, *stalled, *([t("goal.stalled_next")] if stalled else [])]
    except Exception:  # noqa: BLE001 - the check is the same without the project's folder
        return goal_lines(session_ids)


def cmd_check(harness: str, session_id: str, *, now: float | None = None, out=None) -> int:
    out = sys.stdout if out is None else out
    now = _now() if now is None else now
    role = _role_held(harness, session_id)
    if not role["held"]:
        print("steward-check role=no", file=out)
        return 0
    st = _store()
    duty = st.get(duty_id(harness, session_id))
    if not _active(duty):
        duty = register(harness, session_id, now=now, store=st)
    seen = _observe_role(harness, session_id)
    digest = _check_digest(seen)
    observation = dict((duty or {}).get("observation") or {})
    waiting_since, waiting_turns = _track_waiting(
        observation.get("waiting_since"), seen["targets"], now, observation.get("waiting_turns"))
    changes = _changes(observation.get("check_signature"), digest)
    undelivered = 0
    delivery_id = observation.get("notice_delivery_id")
    if observation.get("phase") == "notified" and delivery_id:
        record = _notice_record(session_id, delivery_id)
        undelivered = 1 if (record or {}).get("state") in _OPEN_NOTICE_STATES else 0
    interval = interval_seconds()
    if _active(duty):
        st.update(duty["id"], observation={
            **(observation or _new_observation(now)), "phase": "scheduled", "last_checked": now,
            "anchor": now, "check_signature": digest, "notice_delivery_id": None,
            "waiting_since": waiting_since, "waiting_turns": waiting_turns, "reason": "checked"})
        if delivery_id:
            _retire_notice(session_id, delivery_id, duty["id"])
        _THROTTLE.pop((duty["id"], "notified"), None)
    stamp = datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    targets = seen["targets"]
    count = len(targets) or "none"
    print(f"steward-check role=yes harness={harness} session_id={session_id} "
          f"targets={count} changes={changes} checked_at={stamp}", file=out)
    for warning in policy_warnings():
        print(f"warning={warning}", file=out)
    try:  # the same LAB line the periodic notice carries; a lab read that breaks hides only this line
        line, names, _ = _lab_summary(seen, dict(observation.get("lab_notified") or []))
    except Exception:  # noqa: BLE001
        line = names = ""
    if line:
        print(line + names, file=out)
    actions = next_actions(seen, waiting_since, now)
    goals = open_goal_lines(harness, [session_id, *role.get("origins", ())], now)
    listed = _to_raise(seen)
    asked = [headline for headline in seen.get("user_decisions") or () if headline not in listed]
    resting = seen.get("resting") or ()
    if not targets and not actions and not asked and not resting:
        for text in goals:
            print(text, file=out)
        print("hint=nothing to supervise; tidy finished sessions and release with "
              "peer-steward steward off", file=out)
        return 0
    for target in targets:
        owed = int(target.get("owed") or 0)
        print(f"target name={target['name']} harness={target['harness']} "
              f"state={target['state']} liveness={target['liveness']}"
              + (f" owed={owed}" if owed else ""), file=out)
    flagged, routes = seen.get("flagged"), seen.get("parented_routes")  # steward-flag lines only
    print(f"pending_messages={seen['pending_messages']} undelivered_notices={undelivered}"
          f" open_work={len(seen.get('open_work') or ())}"
          + (f" user_decisions={len(seen['user_decisions'])}" if seen.get("user_decisions") else "")
          + (f" asked_on_panel={seen['asked']}" if seen.get("asked") else "")
          + (f" parented_routes={routes}" if flagged and isinstance(routes, int) else ""),
          file=out)
    waiting = waiting_targets(seen, waiting_since, now) if flagged else []
    if waiting:
        print("waiting=" + ",".join(waiting), file=out)
    for text in goals:                                    # right above what to do next
        print(text, file=out)
    for headline in asked:
        print(f"awaiting_user={headline} (asked on the panel; start it only after the answer)", file=out)
    for headline in resting:
        print(f"resting={headline}", file=out)
    for action in actions:
        print(f"next={action}", file=out)
    if actions:
        print("hint=do the next actions now; release only when none remain"
              + ("; start nothing that waits for the user's answer" if seen.get("asked") else "")
              + ("; work that only waits for a day is left alone until then once its record opens with "
                 "`Status: resting until YYYY-MM-DD — `" if seen.get("open_work") else ""), file=out)
    print(f"next_due_in_minutes={-(-interval // 60)}", file=out)
    return 0
