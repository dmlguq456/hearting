#!/usr/bin/env python3
"""Best-effort storage and post-tool observation of actual start results."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import time
import uuid

from dispatch_contract import resolve_agent_home, resolve_dispatch_state_root
from session_identity import identity


def runtime_commands(agent_home):
    """Reuse the known launcher/root; paths are guidance, never capability checks."""
    from parent_next_directive import command_home, entrypoint

    result = {"agent_home": command_home(agent_home),
              "run_command": shlex.join(["sh", entrypoint(agent_home, "tools/install/harness.sh"), "run"])}
    who = identity()
    if who.known and who.harness in {"claude", "codex", "opencode"}:
        relative = f"adapters/{who.harness}/bin/preflight.sh"
        if (Path(agent_home) / relative).is_file():
            result["preflight_command"] = shlex.join(["sh", entrypoint(agent_home, relative)])
    return result


def _directory(jobs=None):
    if jobs is not None:
        return Path(jobs).resolve().parent / "start-receipts"
    return resolve_dispatch_state_root(resolve_agent_home(), environ=os.environ) / "start-receipts"


def _key(harness, sid):
    return hashlib.sha256(f"{harness}\0{sid}".encode()).hexdigest()


def _write(path, value):
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
            name = file.name
            os.chmod(name, 0o600)
            json.dump(value, file, ensure_ascii=False)
        os.replace(name, path)
        name = None
    finally:
        if name is not None:
            os.unlink(name)


def save(result, jobs):
    """Keep the result byte values; storage failure never changes its directive."""
    try:
        who = identity()
        folder = _directory(jobs)
        folder.mkdir(parents=True, exist_ok=True)
        key = _key(who.harness, who.session_id) if who.known and who.session_id else _key("route", result["route_id"])
        path = folder / (key + ".json")
        receipt = {**result, "receipt_file": str(path)}
        record = {"schema": "start_receipt_v1", "id": uuid.uuid4().hex, "saved_at": time.time(),
                  "harness": who.harness if who.known else "", "session_id": who.session_id if who.known else "",
                  "receipt": receipt}
        with (folder / (key + ".lock")).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _write(path, record)
        return receipt
    except (OSError, ValueError, TypeError, KeyError):
        return result


def stdout_result(result):
    """The start result as printed on stdout: launches without their receipt text.

    Each launch's wrapper receipt is several KB and is already stored verbatim
    in the receipt file (and jobs.log). Nobody parses it back out of stdout:
    consumers read the top-level directive fields (state, parent_next,
    resume_command, correction_command, receipt_file, ...) and stop there.
    In-process callers keep the full result; only this printed copy is slimmed,
    so the session transcript does not carry the receipt twice. The receipt's
    two slowest-call lines stay, as small same-named fields, so a slow start's
    cause remains visible on screen."""
    if not isinstance(result, dict):
        return result
    launches = result.get("launches")
    if not isinstance(launches, list):
        return result
    slim = dict(result)
    launches_out = []
    for launch in launches:
        if not isinstance(launch, dict):
            launches_out.append(launch)
            continue
        slim_launch = {key: value for key, value in launch.items() if key != "receipt"}
        # The two slowest-call lines are the receipt's diagnostic payload
        # supervisors actually read on screen; keep just those values.
        receipt_text = launch.get("receipt")
        if isinstance(receipt_text, str):
            for line in receipt_text.splitlines():
                for key in ("wrapper_start_slowest", "owner_start_slowest"):
                    if line.startswith(key + "="):
                        raw = line[len(key) + 1:].strip()
                        try:
                            slim_launch[key] = json.loads(raw)
                        except ValueError:
                            slim_launch[key] = raw
        launches_out.append(slim_launch)
    slim["launches"] = launches_out
    return slim


_FINAL_ACTIONS = {"advance-completed", "inspect-done-failure"}


def acknowledge_read(receipt, jobs):
    """Ack the completions whose results this just printed `start` receipt gave its parent session.

    A receipt carries a result as the attempt's own final outcome (`result`, `frame_results`) or as
    the proven closure of a finished route. An outcome whose settlement is still open is not one yet:
    its completion may follow the receipt at once, and that is still news to the parent."""
    from dispatch_completion_join import acknowledge_parent_read
    outcomes = [receipt.get("result"), *(receipt.get("frame_results") or [])]
    attempts = {row.get("attempt_id") for row in outcomes if isinstance(row, dict)
                and row.get("required_action") in _FINAL_ACTIONS}
    closed = receipt.get("outcome")
    if receipt.get("state") == "completed" and isinstance(closed, dict):
        attempts.add(closed.get("terminal_owner_attempt_id"))
    return acknowledge_parent_read(jobs, attempts)


_ANSWER_ACTIONS = {"answer-blocked-owner", "answer-failed-owner"}
_QUESTION_ACTIONS = {"ask-registered-question", "wait-for-user-answer"}
_STEP_COMMANDS = ("recovery_command", "correction_command", "resume_command", "parent_next_command", "close_command")


def _finish_command(receipt):
    from parent_next_directive import entrypoint, route_reference
    import shlex
    route = receipt.get("route_file") or receipt.get("route_id") or "<route>"
    entry = entrypoint(Path(__file__).resolve().parents[1], "utilities/capability-route.py")
    return (shlex.join([sys.executable, entry, "finish", "--route", route_reference(route)])
            + " --evidence <FILE|URL> --summary-file <FILE>")


def next_line(receipt, parented=None):
    """One plain line naming what the caller does next, or "" for no receipt.

    A command prints it after its JSON so neither a person nor an agent has to parse
    the JSON to act. It restates the receipt's own directive (`parent_next`,
    `required_action`, `next_step` and the commands they name) and never adds one.
    ``parented`` (open routes this session parents, `print_next_line`) only adds that count.
    """
    if not isinstance(receipt, dict) or not receipt:
        return ""
    if receipt.get("continues_route_id"):
        rest = next_line({key: value for key, value in receipt.items() if key != "continues_route_id"}, parented)
        return f"{rest} · the correction runs as new route {receipt.get('route_id')}" if rest else ""
    state = receipt.get("state")
    action = receipt.get("required_action")
    command = receipt.get("parent_next_command")
    if receipt.get("parent_next") == "bounded-wait" and command and command != "-":
        return f"next: run this bounded wait, then read its result: {command}"
    if receipt.get("parent_next") == "end-turn":
        resume_at = (receipt.get("auto_resume") or {}).get("resume_at")
        if resume_at:
            if receipt.get("reason") == "replacement-launch-not-started":
                # A refused frame/unit replacement is only rechecked; the recheck does not
                # start it again (its receipt's own next_step says so).
                return (f"next: end this turn; nothing to run - the runtime rechecks this route at "
                        f"{resume_at} and leaves one notice; the refused replacement does not start "
                        f"again by itself - read that notice, then inspect the result or compose again")
            alive = receipt.get("live_pids")  # a kept answer waits for the owner's process to end
            return (f"next: end this turn; nothing to run - the runtime starts this route again at "
                    f"{resume_at} and leaves one notice"
                    + (f" (the owner's {receipt.get('live_kind') or 'process'} {', '.join(alive)} is still alive)"
                       if alive else " (the answer is kept; the owner's exit cleanup is still being confirmed)"
                       if receipt.get("reason") == "replacement-process-unverifiable" else ""))
        held = (f" · this session now parents {parented} open route{'' if parented == 1 else 's'}"
                if isinstance(parented, int) and parented > 0 else "")
        if action in _QUESTION_ACTIONS:
            # The turn ends here too, but not before the question reached the person.
            unless = "" if action == "ask-registered-question" else " unless they have already seen it"
            return (f"next: first show the person the registered question (human_wait.question_block) in your "
                    f"reply{unless}, then end this turn; the runtime brings the answer back to this session") + held
        return "next: end this turn; the runtime brings the result back to this session" + held
    if state == "inline" or action == "execute-inline":
        if receipt.get("cwd"):
            return (f"next: work in {shlex.quote(str(receipt['cwd']))} in this session, then run: "
                    f"{_finish_command(receipt)}")
        return f"next: do the work in this session, then run: {_finish_command(receipt)}"
    if action in _ANSWER_ACTIONS and receipt.get("correction_command"):
        correct = f"{receipt['correction_command']} --message-file <answer file>"
        close = receipt.get("close_command")
        if not close or close == "-":
            return f"next: answer or unblock owner_report (ask the person only what they must decide), then run: {correct}"
        # The receipt's next_step in one line, in its order: keep fixing in this same work first.
        if action == "answer-failed-owner":
            # Where the result is, as the receipt itself says it (its owner_report, else its owner log).
            where = (" (owner_report says what it needs)" if receipt.get("owner_report") else
                     f" (its result is in owner_log_file {receipt['owner_log_file']})"
                     if receipt.get("owner_log_file") else "")
            cumulative = ""
            turns = receipt.get("work_turns")
            if isinstance(turns, int) and not isinstance(turns, bool) and turns > 1:
                tokens = receipt.get("work_tokens")
                if isinstance(tokens, int) and not isinstance(tokens, bool):
                    word = "at least" if receipt.get("work_tokens_at_least") else "about"
                    cumulative = f" (turn {turns} of this work, {word} {tokens:,} tokens so far)"
                else:
                    cumulative = f" (turn {turns} of this work)"
            return (f"next: the owner ended FAIL; the person decides{where}{cumulative}: to keep fixing in this "
                    f"same work, put the fix in a file and run: {correct} — the next review then only checks "
                    f"the open findings. To accept the result as it is or stop the work, run: {close}")
        return ("next: answer or unblock owner_report (ask the person only what they must decide), then run: "
                f"{correct}; to stop the work instead, run: {close}")
    if state == "completed" and action in {None, "advance-completed"}:
        return "next: the route is complete; report its result"
    step = " ".join(str(receipt.get("next_step") or "").split())
    if step:
        named = [f"{name}={receipt[name]}" for name in _STEP_COMMANDS
                 if receipt.get(name) and receipt[name] != "-" and name in step]
        head = action or (state if state not in {None, "needs-attention"} else None)
        reason = receipt.get("reason")
        if reason:
            head = f"{head} ({reason})" if head else reason
        return "next: " + (f"{head}: " if head else "") + step + "".join(f" {item}" for item in named)
    if receipt.get("resume_command"):
        return f"next: state {state or 'unknown'}; to continue, run: {receipt['resume_command']}"
    return f"next: state {state}" if state else ""


def _parented(receipt, jobs):
    """Open routes the launching session holds, or None.

    Counted only from the registry generation this launch already read while it is still
    current, with the parent its own row names: the registry is not read again and no identity
    is looked up for it, so anything else leaves the line as it was."""
    if (jobs is None or not isinstance(receipt, dict) or receipt.get("parent_next") != "end-turn"
            or (receipt.get("auto_resume") or {}).get("resume_at")):
        return None
    try:
        from dispatch_registry_cache import held_registry_view
        from dispatch_supervision import open_route_count
        attempt = next((launch.get("attempt_id") for launch in receipt.get("launches") or ()
                        if isinstance(launch, dict) and launch.get("attempt_id")), None)
        view = held_registry_view(jobs) if attempt else None
        own = view.handover_attempt(attempt) if view is not None else None
        return open_route_count(view, own[1].get("parent_sid")) if own else None
    except Exception:  # noqa: BLE001 - the count is a hint, the receipt is the result
        return None


def print_next_line(receipt, stream=None, jobs=None):
    """Write `next_line` last on stderr: stdout keeps exactly the JSON its readers parse.

    The JSON is flushed first, whatever the optional count does."""
    sys.stdout.flush()
    line = next_line(receipt, _parented(receipt, jobs))
    if line:
        print(line, file=stream or sys.stderr, flush=True)


def _route_closed(receipt):
    """True only when the receipt's own route is read as closed; unreadable means not closed.

    Reads the route file and its `.outcome.json` beside it through the notice state's
    `closed_outcome`, the same closure read the dispatch notices use: two small files,
    no registry. A closure whose inline finish is still pending does not count.
    """
    try:
        path = Path(str(receipt.get("route_file") or ""))
        if not path.is_absolute():
            return False
        route = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(route, dict) or route.get("route_id") != receipt.get("route_id"):
            return False
        from dispatch_notice_state import closed_outcome
        outcome = closed_outcome(path, route)
        return bool(outcome) and not outcome.get("finish_pending")
    except Exception:
        return False


def context(harness, sid, jobs=None):
    """Observe once; a receipt is a hint, never completion or launch authority."""
    if harness not in {"claude", "codex", "opencode"} or not sid:
        return ""
    try:
        folder = _directory(jobs)
        key = _key(harness, sid)
        path = folder / (key + ".json")
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 4_000_000:
            return ""
        with (folder / (key + ".lock")).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            row = json.loads(path.read_text())
            if row.get("schema") != "start_receipt_v1" or (row.get("harness"), row.get("session_id")) != (harness, sid):
                return ""
            if not 0 <= time.time() - row["saved_at"] <= 3600:
                return ""
            receipt = row["receipt"]
            if not isinstance(receipt, dict) or not receipt.get("parent_next"):
                return ""
            if _route_closed(receipt):
                return ""  # a finished route is no longer running; a compaction must not say it is
            text = "[start-receipt] " + " ".join(f"{k}={receipt[k]}" for k in ("route_id", "state") if k in receipt)
            text += f"\nreceipt_file={path}"
            for name in ("parent_next", "parent_next_reason", "parent_next_command", "required_action", "resume_command"):
                if name in receipt:
                    text += f"\n{name}={receipt[name] or '-'}"
            line = next_line(receipt)
            if line:
                text += "\n" + line
            if len(text.encode()) > 8000:
                text = f"[start-receipt] parent_next={receipt['parent_next']}\nRead the full receipt: {path}"
            # The same text twice in a row adds nothing the session has not read; the first
            # turn after a compaction or clear delivers it once more (context_repeat.reset).
            import context_repeat
            return context_repeat.fresh_once(harness, sid, "start-receipt", text)
    except (OSError, ValueError, TypeError, KeyError):
        return ""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--harness", required=True, choices=("claude", "codex", "opencode"))
    parser.add_argument("--session-id", required=True)
    args = parser.parse_args()
    text = context(args.harness, args.session_id)
    if text:
        print(text)


if __name__ == "__main__":
    main()
