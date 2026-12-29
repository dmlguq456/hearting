#!/usr/bin/env python3
"""A temporary member of a discussion (12-22): one that answers in this round and is gone after it.

The person: "토론을 위한 기능으로 토론을 위한 임시 상대를 백그라운드로 여는 기능이 있으면 좋긴하겠다." A round of a topic (``hearting run discuss
round``) may name ``temporary[:<harness>[:<model|top>]]`` where it names a session. The member is a read-only unit route
(:data:`UNIT`, ``capability-route.py compose --start --unit``; its second answer ``correct --route``, ``core/OPERATIONS.md`` §5.10c), and
its side of the discussion is an ordinary request record, so the turns, the synthesis and the document are the ones a session's are:

- its first turn's end is its partial answer, the turn the opener's follow-up starts its final one (:func:`settle`, called where the
  record is settled anyway). Nobody copies an answer: it is the route's own report, sealed into the record once;
- its record stands as soon as its worker runs, whoever hosts that worker (:func:`_begin`);
- automatic selection uses another model than the opener and every other member (:func:`seat`);
- a turn that ends without an answer (a failure, a usage limit) takes it out of the round, with why; who is left goes on;
- its record says ``guest`` (harness, model, route, turns). It is no session: nothing is delivered to a window, and its answer reaches the
  opener by the route's own completion notice (:func:`notice`);
- nothing of it outlives the round: the launch carries the deadline to the watcher each worker has (``--run-until``), a cancel closes the
  route (:func:`finish`), and between its turns no process waits.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
for _path in (str(HERE), str(HERE.parent / "tools")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import peer_request as pr  # noqa: E402
from fleet.config import ui_text as t  # noqa: E402

UNIT = "general/explore"
PROFILES = ("deep", "balanced-deep", "balanced", "light")     # the first whose model nobody in the discussion runs
SLUG = "discussion-guest"
SID = "temporary-"                                            # its record's session id: this and the route's, no session's
UNTIL = "AGENT_DISPATCH_RUN_UNTIL"
_WORDS = ("temporary", "임시")


class Refused(ValueError):
    """No temporary member can be had; the message says why, in the person's words."""


def asked(target):
    """None for a session address, otherwise a temporary member's (harness, model selector)."""
    word, _, address = str(target or "").strip().partition(":")
    if word.casefold() not in _WORDS:
        return None
    harness, separator, model = address.partition(":")
    return harness.strip().casefold(), model.strip() if separator else None


def is_guest(endpoint):
    return isinstance(endpoint, dict) and str(endpoint.get("session_id") or "").startswith(SID)


# -- who it is ----------------------------------------------------------------------------------------------------

def model_key(name):
    """One name for a model whichever way it is written: its id, its provider's, or the name a screen shows with its context window."""
    from fleet.render_cells import _clean_model, _dispatch_display_model
    name = re.sub(r"\[[^\]]*\]\Z", "", str(name or "").strip()).rsplit("/", 1)[-1]
    return (_clean_model(_dispatch_display_model(name)) or "").casefold()


def session_model(harness, sid):
    """The model a live session runs now, as the panel reads it; "" when it cannot be told."""
    try:
        import peer_address
        from fleet.collectors.procscan import read_proc_start
        from fleet.session_view import observe
        for row in peer_address.native_sessions():
            if (row["harness"], row["sid"]) == (harness, sid):
                return observe(harness, row["pid"], read_proc_start(row["pid"]), sid)[0].get("model") or ""
    except Exception:  # noqa: BLE001 - an unread model is an unknown one
        pass
    return ""


def _harnesses():
    """The harnesses that may start a worker here, the one with the most usage left first."""
    from capability_route_base import DEFAULTS
    enabled = list(DEFAULTS.current_enabled_harnesses())
    try:
        from dispatch_replacement import _capacity_reader
        capacity = _capacity_reader()
        scores = capacity.capacity_report()["scores"]
        left = {harness: capacity.raw_headroom(scores, harness) for harness in enabled}
    except Exception:  # noqa: BLE001 - an unread gauge ranks nothing; a limit is asked for below
        left = {}
    return sorted(enabled, key=lambda harness: -(left.get(harness) if left.get(harness) is not None else 50))


def _models(harness):
    """``[(profile, model)]`` a worker of ``harness`` can run, the strongest first."""
    import model_config
    from model_profile import resolve_profile_values
    config, found = model_config.resolve_config(harness, source_root=HERE.parent)[0], []
    for profile in PROFILES:
        with contextlib.suppress(ValueError):
            model = resolve_profile_values(harness, config, profile)["model"]
            if model not in model_config.main_session_only_models(config):
                found.append((profile, model))
    return found


def _limit(harness, profile, model):
    """What keeps ``model`` from being started now: ``limit`` (usage), ``unusable`` (its provider does not have it, or that cannot be told;
    ``profile`` None, a harness the person named: not asked, as a pinned start does not), "" for nothing."""
    from dispatch_capacity_evidence import usage_jobs, usage_states
    state = str(usage_states(usage_jobs(), profile=profile, models={harness: model}).get(harness, ""))
    return "" if not state.startswith("limited") else "unusable" if re.search(r"provider-model-|profile-not-set", state) else "limit"


def seat(harness, members, *, model=None):
    """Choose the named model, or a model that none of the other members runs."""
    enabled = _harnesses()
    if model is not None:
        return _named_seat(harness, model, enabled)
    running = {model_key(model): name for name, _harness, model in members if model}
    unknown = {where: name for name, where, model in members if not model}
    here = {where for _name, where, _model in members}
    why = []
    for one in [harness] if harness else sorted(enabled, key=lambda item: item in here):
        if one not in enabled:
            why.append(t("discuss.guest.why.off", harness=one))
            continue
        if one in unknown:
            why.append(t("discuss.guest.why.unknown", harness=one, name=unknown[one]))
            continue
        same, limit = "", ""
        for profile, model in _models(one):
            if model_key(model) in running:
                same = same or running[model_key(model)]
            elif held := _limit(one, None if harness else profile, model):
                limit = limit or held
            else:
                return {"harness": one, "profile": profile, "model": model}
        why.append(t("discuss.guest.why." + limit, harness=one) if limit
                   else t("discuss.guest.why.same", harness=one, name=same) if same else t("discuss.guest.why.off", harness=one))
    raise Refused(" · ".join(why))


def _named_seat(harness, selector, enabled):
    from capability_route_base import SELECTION_PIN_MODEL
    from model_config import ModelConfigError, resolve_config
    from model_profile import ModelProfileError, resolve_declared_top

    if not harness or not SELECTION_PIN_MODEL.fullmatch(selector):
        raise Refused(t("discuss.guest.why.model_address"))
    if harness not in enabled:
        raise Refused(t("discuss.guest.why.off", harness=harness))
    model, effort = selector, None
    if model == "top":
        try:
            top = resolve_declared_top(harness, resolve_config(harness, source_root=HERE.parent)[0])
        except (ModelConfigError, ModelProfileError) as exc:
            why = getattr(exc, "reason", "dispatch-model-policy-unavailable")
            raise Refused(t("discuss.guest.why.start", harness=harness, why=why)) from exc
        model, effort = top["model"], top["budget"]
    if held := _limit(harness, None, model):
        raise Refused(t("discuss.guest.why." + held, harness=harness))
    return {"harness": harness, "profile": "balanced", "model": model, "effort": effort, "model_selector": selector}


# -- its route ----------------------------------------------------------------------------------------------------

_HOSTED = []         # the starting commands of this process that still run (see `_begin`)


def _route(*argv):
    return [sys.executable, str(HERE / "capability-route.py"), *argv]


def _said(out, err, code):
    """A command's result as printed, with ``why`` where it printed none."""
    found = None
    for line in out.splitlines():
        with contextlib.suppress(ValueError):
            value = json.loads(line) if line.startswith("{") else None
            found = value if isinstance(value, dict) and value.get("state") else found
    last = next((line.strip() for line in reversed(err.splitlines()) if line.strip()), "")
    return found or {"why": pr.clean(last or "exit %d" % code, 160)}


def _begin(*argv, text, until, jobs, slug="", attempt=""):
    """The command that starts one turn, and what became of it as soon as its worker runs: ``{"route_id", "unit_attempt_id", "model"}``,
    else its result. Where the launcher hosts the worker itself (a sandboxed session's) the command ends only with the answer, so its end is
    waited for by :func:`hosted` alone, once the opener's own command has done and said everything else."""
    with tempfile.TemporaryFile("w+", encoding="utf-8") as out, tempfile.TemporaryFile("w+", encoding="utf-8") as err:
        run = subprocess.Popen(_route(*argv), stdin=subprocess.PIPE, stdout=out, stderr=err, text=True,
                               env={**os.environ, UNTIL: "%.0f" % until})
        with contextlib.suppress(BrokenPipeError), run.stdin as given:
            given.write(text)
        while run.poll() is None:
            if row := _running_row(jobs, slug, attempt):
                _HOSTED.append(run)
                return {"state": "running", "route_id": row["route_id"], "unit_attempt_id": row["attempt_id"], "model": row.get("model")}
            time.sleep(0.3)
        out.seek(0), err.seek(0)
        return _said(out.read(), err.read(), run.returncode)


def _running_row(jobs, slug, attempt):
    """The newest rows' one of this turn once its worker was started, by its route's own slug or its attempt."""
    from dispatch_contract import parse_registry_metadata
    with contextlib.suppress(OSError), open(jobs, "rb") as rows:
        rows.seek(max(0, rows.seek(0, os.SEEK_END) - 512 * 1024))
        for line in reversed(rows.read().decode("utf-8", "replace").splitlines()):
            fields = line.split("\t")
            if len(fields) == 6 and fields[1] in ("open", "running") and (slug and fields[4].startswith(slug + "-") or attempt and attempt in fields[5]):
                meta = parse_registry_metadata(fields[5])
                if meta.get("launch_started") == "1" and (not attempt or meta.get("attempt_id") == attempt):
                    return meta
    return None


def hosted():
    """The workers this command hosts, waited for (nothing where the launcher detached them, as it does outside a sandbox)."""
    sys.stdout.flush()
    while _HOSTED:
        _HOSTED.pop().wait()


def _rows(guest):
    import work_start
    return work_start._rows(Path(guest["jobs"]))


def _started(receipt):
    return receipt.get("state") in ("running", "completed") and bool(receipt.get("unit_attempt_id")) and not receipt.get("retained")


def _why(receipt):
    return next((str(receipt[key]) for key in ("launch_reason", "reason", "refusal", "why", "state") if receipt.get(key) not in (None, "", "-")), "-")


def start(place, title, body, members, until):
    """The member's first turn, begun: its ``guest`` for the record. :class:`Refused` where it did not start (nothing is left of it)."""
    import route_parent_close
    slug, jobs = "%s-%s" % (SLUG, secrets.token_hex(4)), str(route_parent_close.jobs_path())
    pin = "worker=" + place["harness"]
    if place.get("model_selector"):
        pin += ":" + place["model"]
        if place.get("effort"):
            pin += "@" + place["effort"]
    receipt = _begin("compose", "--start", "--unit", UNIT, "--profile", place["profile"], "--pin", pin,
                     "--slug", slug, "--prompt-file", "-", text="%s\n\n%s\n" % (t("discuss.guest.brief", title=title), body), until=until,
                     jobs=jobs, slug=slug)
    guest = {"harness": place["harness"], "model": place["model"], "route": receipt.get("route_id") or "", "jobs": jobs,
             "turns": [receipt.get("unit_attempt_id") or ""]}
    if not _started(receipt):
        close(guest)
        raise Refused(t("discuss.guest.why.start", harness=place["harness"], why=_why(receipt)))
    # A fallback can move an automatic seat onto another model.
    guest["model"] = receipt.get("model") or _rows(guest).get(guest["turns"][0], ("", {}))[1].get("model") or guest["model"]
    if place.get("model_selector"):
        expected = place["model"]
        actual = guest["model"]
        if actual == expected or (place["harness"] == "opencode" and "/" not in expected
                                  and actual.partition("/")[2] == expected):
            return {**guest, "model_selector": place["model_selector"]}
        close(guest)
        raise Refused(t("discuss.guest.why.model_changed", harness=place["harness"], expected=expected, actual=actual))
    same = next((name for name, _harness, model in members if model and model_key(model) == model_key(guest["model"])), None)
    if same:
        close(guest)
        raise Refused(t("discuss.guest.why.same", harness=place["harness"], name=same))
    return guest


def endpoint(guest):
    return {"harness": guest["harness"], "session_id": SID + guest["route"], "name": t("discuss.guest", harness=guest["harness"])}


def close(guest):
    """Its route closed, with whatever of it still ran."""
    if guest.get("route"):
        _close(guest["route"])


def _close(route):
    subprocess.run(_route("close", "--route", route, "--summary", "The discussion this member was opened for is over."),
                   stdin=subprocess.DEVNULL, capture_output=True)


def finish(record):
    """The round is over for this record: nothing of its temporary member runs on (the opener's own commands call it)."""
    guest = (record or {}).get("guest")
    if not guest or guest.get("over"):
        return record
    if _rows(guest).get(guest["turns"][-1], ("", {}))[0] in ("open", "running"):
        close(guest)
    return pr.mark_topic(record["id"], field="guest", over=time.time())


# -- its messages: sealed as any other of the discussion, handed over by the route and never by a carrier ---------

def seal(record, entry, body, sender, recipient, line):
    """The reserved message sealed under its number (once, however often this is run)."""
    if pr._sealed(record["id"], entry) is True:
        return
    role = "said" if entry["what"] == "said" else entry["role"]
    pr._peer_message_module()._prepare_peer_message(
        body, sender, recipient, refs=[pr.ref_for(record["id"], entry["revision"], role), "peer-request-seq:%d" % entry["n"]],
        request={"seal": pr.request_seal(record["id"], entry["revision"], entry["role"]), "line": line, "ref": entry["ref"]})


def handed(ref):
    """The receipt of a message the route carried: its other side has it (it stands in the turn's text, or in the finished report)."""
    pm = pr._peer_message_module()
    with pm.pending_lock(ref):
        if pm._read_pending(ref) is None:
            transfer, now = pm._read_transfer_record(ref), time.time()
            pm._save_pending({"schema_version": 1, "ref": ref, **{key: transfer[key] for key in ("from", "to", "body_sha256", "request")},
                              **({"body_ref": transfer["body_ref"]} if transfer.get("body_ref") is not None else {}),
                              "refs": transfer.get("refs") or [], "source_sha256": hashlib.sha256(
                                  pm.read_peer_payload(ref)["body"].rstrip("\n").encode("utf-8")).hexdigest(),
                              "created": now, "received_at": now, "state": "received", "receipt": "unit-route", "text": "",
                              "no_trailer": False})


def open_side(me, record, entry, body, line):
    """Its record's opening: the text its route was started with."""
    seal(record, entry, body, me, record["recipient"], line)
    pr.confirm(record["id"], entry["ref"], entry["ref"])
    handed(entry["ref"])


def waiting_words(record):
    """The person's words put into this record that no turn of the member has carried yet."""
    pm = pr._peer_message_module()
    return [word for word in record.get("said") or () if pm._read_pending(word["transfer_ref"]) is None]


def follow_up(record, ref):
    """The opener's one follow-up, already sealed as ``ref``, starts the member's last turn, with the words said meanwhile:
    ``(the record, "" or why it could not)``. A member that cannot be woken is out of the round."""
    guest, pm = record["guest"], pr._peer_message_module()
    if len(guest["turns"]) > 1:
        return record, ""
    said = waiting_words(record)
    body = lambda one: pm.read_peer_payload(one)["body"]  # noqa: E731
    text = "\n\n".join([t("discuss.guest.again"), body(ref),
                        *('%s\n"%s"' % (t("discuss.opening.said", time=time.strftime("%Y-%m-%d %H:%M", time.localtime(word["at"]))),
                                         body(word["transfer_ref"])) for word in said)])
    import unit_continue
    receipt = _begin("correct", "--route", guest["route"], "--message-file", "/dev/stdin", "--request-id", ref, text=text,
                     until=record["discussion_deadline"], jobs=guest["jobs"], attempt=unit_continue.attempt_id_for(guest["route"], "unit", ref))
    if not _started(receipt):
        return _out(record, t("discuss.guest.out.start", why=_why(receipt))), _why(receipt)
    record = pr.mark_topic(record["id"], field="guest", turns=[*guest["turns"], receipt["unit_attempt_id"]])
    for one in [ref, *(word["transfer_ref"] for word in said)]:
        handed(one)
    return record, ""


# -- its answers --------------------------------------------------------------------------------------------------

def _ended(guest):
    """How its last turn ended: None while it runs, ``(its report's text, when)``, or ``(None, when, why)`` without an answer.

    A worker's row says it succeeded some tens of seconds before its route has ended and its report can be named: it still runs then."""
    import unit_ephemeral
    import work_start
    from dispatch_attempt_policy import committed_outcome
    attempt = guest["turns"][-1]
    status, meta = _rows(guest).get(attempt, ("", {}))
    if status in ("", "open", "running"):
        return None
    outcome = work_start._outcome(Path(guest["jobs"]), attempt)
    named = outcome["classification"] == "success" and outcome.get("handoff")
    if outcome["classification"] == "pending" or not named and committed_outcome(status, meta) == "succeeded":
        return None
    if named:
        path = next((line.partition(":")[2].strip() for line in str(outcome.get("handoff") or "").splitlines()
                     if line.startswith("artifact:")), "")
        text = unit_ephemeral.answer_text(path)
        if text:
            return text, os.stat(path).st_mtime
    why = "limit" if "capacity" in work_start._unit_stop(meta, "capacity" in str(meta.get("note"))) else "failed"
    return None, time.time(), t("discuss.guest.out." + why)


def _answer(record, kind, *, result, remaining="", evidence="", text="", at=None):
    """One answer of the member, reserved, sealed and applied as a session's ``report`` is; its record after it."""
    import peer_request_cmd
    who, to = record["recipient"], pr.current_requester(record)
    record, entry = pr.reserve_report(record["id"], kind=kind, revision=1, result=result, remaining=remaining, artifact=evidence,
                                      reporter=who, received=lambda _ref: True, at=at,
                                      digest=hashlib.sha256(("%s:%s" % (record["guest"]["turns"][-1], kind)).encode()).hexdigest())
    if entry.get("transfer_ref"):
        return record
    body = text if kind == "partial" else peer_request_cmd._discussion_answer(record, kind, result, remaining, evidence, text)
    seal(record, entry, body, who, to, pr.render_line(record, entry["role"], report={**entry, "elapsed": 0}))
    record, _applied = pr.confirm(record["id"], entry["ref"], entry["ref"])
    handed(entry["ref"])
    return record


def _out(record, why):
    """The member could not answer: it says so in its place, and its route is closed so that nothing of it starts later."""
    record = _answer(record, "reject", result=why)
    close(record["guest"])
    return pr.mark_topic(record["id"], field="guest", over=time.time())


def settle(record):
    """``record``, once what its member's ended turn said is in it (``peer_request.settle``; asked as often as anybody looks)."""
    guest = record["guest"]
    if record["state"] == "preparing":
        return record                    # (its opening is not sealed yet: what it said is taken in once the record stands)
    said = [report for report in record["reports"] if report["revision"] == 1]
    if record["state"] not in pr._OPEN_STATES:
        running = _rows(guest).get(guest["turns"][-1], ("", {}))[0] in ("open", "running")
        return record if running else pr.mark_topic(record["id"], field="guest", over=time.time())
    if len(said) >= len(guest["turns"]):
        return record
    ended = _ended(guest)
    if ended is None:
        return record
    if ended[0] is None:
        return _out(record, ended[2])
    from fleet.session_panel import _summary_parts
    text, at = ended
    parts = {key: value for key, value in _summary_parts(text).items() if value != "-"}
    first = next((line.strip("#*- ") for line in text.splitlines() if re.search(r"\w", line)), "")
    return _answer(record, "partial" if len(guest["turns"]) == 1 else "final", result=parts.get("result") or parts.get("synthesis") or first,
                   remaining=parts.get("remaining", ""), evidence=parts.get("evidence", ""), text=text,
                   at=max(record["created"], min(at, time.time())))      # (one that answered before its record stood answers after its opening)


def of_route(route_id):
    """The request record a temporary member's route answers in, or None."""
    for request_id in pr._record_ids():
        record = pr.load(request_id)
        if record and (record.get("guest") or {}).get("route") == route_id:
            return record
    return None


def notice(meta):
    """What the end notice of a unit leg adds when the leg is a temporary member of a discussion: where its answer is and what is next
    ("" for any other). Its answer is in the record by then, or, where it answered before its record stood, at the opener's next look."""
    try:
        route = json.loads(Path(meta["route_file"]).read_text(encoding="utf-8"))
        if not str(route.get("slug") or "").startswith(SLUG + "-"):
            return ""
        record = of_route(route["route_id"])
        if record is None:
            return t("discuss.guest.notice_early")
        pr.load_settled(record["id"])
        return t("discuss.guest.notice", request=record["id"])
    except (OSError, ValueError, KeyError, TypeError):
        return ""
