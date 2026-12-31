#!/usr/bin/env python3
"""The launch phases of `main()` that the three adapter dispatch wrappers share.

`adapters/<harness>/bin/dispatch-headless.py` each ran the same governor
claim and the same claimed-attempt launch: fence, spawn, governor transfer,
watchers, foreground wait and settlement, early-death watch. Those steps now
live here once. A wrapper keeps only what its harness does differently and
passes it in a `LaunchSpec`.

Every wrapper-level name these phases call is looked up through the calling
wrapper's own module globals (`AdapterNamespace`) at call time, so a wrapper
can still supply its own variant of a helper and tests that patch a name on a
wrapper module keep reaching the code they patch.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import signal
import subprocess
import sys
import threading
from contextlib import ExitStack
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Callable, Mapping

import dispatch_parent_completion as parent_completion
import dispatch_registry_cache
from dispatch_contract_base import line_may_hold, parse_registry_metadata, row_has_attempt
from dispatch_contract_launch import _launch_serialization_lock
from dispatch_lifecycle import timeout_by_end
from launch_receipt import timed_start_call
# The inheritance rule lives in its own small module so the summary owner and the
# capacity probe apply it without loading this one; re-exported for the wrappers.
from environment_inheritance import NOT_INHERITED_PREFIXES, inherited_environment  # noqa: F401


class AdapterNamespace:
    """Read a wrapper module's globals at call time."""

    __slots__ = ("_globals",)

    def __init__(self, module_globals: Mapping[str, Any]):
        self._globals = module_globals

    def __getattr__(self, name: str) -> Any:
        try:
            return self._globals[name]
        except KeyError:
            raise AttributeError(name) from None


def base_parser(description: str | None) -> argparse.ArgumentParser:
    """The parser every wrapper starts from: action, worktree, dispatch identity and route."""
    p = argparse.ArgumentParser(description=description)
    action = p.add_mutually_exclusive_group()
    action.add_argument("--dry-run", action="store_true", help="print the command without writing jobs.log")
    action.add_argument("--register", action="store_true", help="append an open job without launching")
    action.add_argument("--start", action="store_true", help="append an open job and launch in background")
    p.add_argument("--worktree", required=True)
    p.add_argument("--slug", required=True)
    p.add_argument("--capability", required=True)
    p.add_argument("--capability-mode", help="entry capability mode (for example dev)")
    p.add_argument("--worker-mode", help="non-owner unit/persona compatibility path")
    p.add_argument("--mode", help="legacy compatibility input; scalar=capability, slash=worker")
    p.add_argument("--qa", default=None)  # optional/derived from --intensity (CONVENTIONS §1.1)
    p.add_argument("--intensity", default="standard")
    p.add_argument("--dispatch-depth", dest="dispatch_depth", type=int, default=1)
    p.add_argument(
        "--parent", dest="parent_slug",
        help="logical parent slug (never an attempt id)",
    )
    p.add_argument(
        "--parent-attempt-id",
        default=os.environ.get("AGENT_DISPATCH_ATTEMPT_ID") or None,
        help="exact parent attempt id (never a slug)",
    )
    p.add_argument(
        "--parent-session-id",
        default=parent_completion.default_parent_session_id(),
    )
    p.add_argument(
        "--parent-cwd",
        default=os.environ.get("AGENT_DISPATCH_PARENT_CWD") or None,
    )
    p.add_argument("--worker-role", help="legacy compatibility metadata; not bootstrap identity")
    p.add_argument("--worker-type", choices=("owner", "stage", "review", "support", "frame"))
    p.add_argument("--review-output", help="exact durable report path for a route-free review worker")
    from review_input import add_arguments as review_input_arguments
    review_input_arguments(p)
    p.add_argument("--unit", default="", help="catalog unit ref for the assigned route node (roles/units/<unit>.md)")
    p.add_argument("--assigned-contract")
    p.add_argument("--owner", dest="capability_owner")
    p.add_argument("--route-file")
    p.add_argument("--route-id")
    p.add_argument("--route-hash")
    p.add_argument("--route-node")
    p.add_argument("--registry-digest")
    p.add_argument("--write-scope")
    p.add_argument("--completion-gate")
    p.add_argument("--harness-affinity")
    p.add_argument("--explicit-adapter")  # the request a sealed worker/owner pin replaced; recorded only
    return p


def add_launch_arguments(p: argparse.ArgumentParser) -> None:
    """Prompt, registry, attempt, fallback and capacity-retry inputs."""
    p.add_argument("--prompt-file")
    p.add_argument("--prompt-text")
    p.add_argument("--execution-access-file")
    p.add_argument("--jobs")
    p.add_argument("--attempt-id")
    p.add_argument("--broker-request-id")
    p.add_argument("--fallback-ordinal", type=int, default=0)
    p.add_argument("--fallback-hop")
    p.add_argument("--execution-surface", default="registered-headless")
    p.add_argument("--registered-worker", type=int, choices=(0, 1), default=1)
    p.add_argument("--capacity-retry", type=int, choices=(0, 1), default=0)
    p.add_argument("--prior-attempt-id")
    p.add_argument("--automatic-retry-of", help="Exact failed predecessor; revalidated atomically at claim")
    # A unit route's next turn (`correct --route`): the previous turn's attempt, this turn's number and text.
    p.add_argument("--continues-attempt-id", help=argparse.SUPPRESS)
    p.add_argument("--turn", type=int, default=0, help=argparse.SUPPRESS)
    p.add_argument("--continuation-text", default="", help=argparse.SUPPRESS)
    p.add_argument("--cooled-model")
    p.add_argument("--selection-source")
    p.add_argument("--launch-authority", choices=("conductor", "ancestor-broker"), default="conductor")


def add_parent_runtime_arguments(p: argparse.ArgumentParser) -> None:
    """The parent runtime tuple, nested eligibility evidence and the log directory."""
    p.add_argument("--parent-transport", default=os.environ.get("AGENT_DISPATCH_CURRENT_TRANSPORT") or "unknown")
    p.add_argument("--parent-sandbox", default=os.environ.get("AGENT_DISPATCH_CURRENT_SANDBOX") or "unknown")
    # default None (not "unknown"): an explicitly supplied `--nested-eligibility
    # unknown` must stay distinguishable from an absent flag — explicit evidence,
    # even unknown, is never overwritten by the internal probe.
    p.add_argument("--nested-eligibility", choices=("supported", "unsupported", "unknown"), default=None)
    p.add_argument("--eligibility-source", default="")
    p.add_argument("--eligibility-failure-class", default="")
    p.add_argument("--log-dir")


def bind_worker_contract(h, args, *, profile_type) -> str:
    """Resolve the worker type and assigned contract; return the typed bootstrap."""
    args.worker_type = h.resolve_worker_type(
        explicit=args.worker_type,
        dispatch_depth=args.dispatch_depth,
        worker_role=args.worker_role,
        route_node=args.route_node,
        profile_type=profile_type,
    )
    import worker_bootstrap as wb
    bootstrap = h.render_worker_bootstrap(h.ROOT, args.worker_type, unit=(args.unit or None),
                                          field=wb.unit_route_field(args))
    args.assigned_contract = h.assigned_contract(
        capability=args.capability,
        worker_type=args.worker_type,
        route_node=args.route_node,
        completion_gate=args.completion_gate,
        explicit=args.assigned_contract,
        unit=args.unit,
        root=h.ROOT,
    )
    return bootstrap


def dispatch_metadata_prompt(h, args, *, guard_session_id: bool = True) -> str:
    """The prompt's `Dispatch metadata` block, through the artifact context."""
    guard = f"- guard_session_id: {args.attempt_id}\n" if guard_session_id else ""
    # 11-20: a unit route has no intensity (one unit does one job, nothing checks it), so its worker is
    # told neither a `qa:` nor an `intensity:` value. The row and the environment keep the recorded `quick`.
    qa, intensity = ("-", "-") if getattr(args, "capability", None) == "unit" else (args.qa, args.intensity)
    artifact_env = {
        **os.environ,
        "AGENT_ARTIFACT_ROOT": args.artifact_root,
        "AGENT_RUNTIME_DIR": getattr(args, "runtime_dir", ""),
        "AGENT_RAW_DATA_DIR": getattr(args, "raw_data_dir", ""),
        "AGENT_RAW_DATA_SOURCE": getattr(args, "raw_data_source", ""),
    }
    return (
        "Dispatch metadata:\n"
        f"- capability: {args.capability}\n"
        f"- capability_mode: {args.capability_mode}\n"
        f"- worker_mode: {args.worker_mode or '-'}\n"
        f"- qa: {qa}\n"
        f"- intensity: {intensity}\n"
        f"- dispatch_depth: {args.dispatch_depth}\n"
        f"- worker_type: {args.worker_type}\n"
        f"{guard}"
        f"- assigned_contract: {args.assigned_contract}\n"
        f"- route_node: {args.route_node or '-'}\n"
        # quick carries it as an argument, standard+ as the env binding;
        # the owner needs the path either way.
        f"- route_file: {getattr(args, 'route_file', None) or getattr(getattr(args, 'owner_route_binding', None), 'route_file', None) or '-'}\n"
        f"{h.diff_attribution_prompt(args)}"
        f"- model_role: {getattr(args, 'resolved_model_settings', {}).get('role') or args.model_role or '-'}\n"
        f"- model_profile: {getattr(args, 'resolved_model_settings', {}).get('profile') or getattr(args, 'model_profile', None) or '-'}\n"
        f"- parent: {args.parent_slug or '-'}\n"
        f"- parent_session_id: {args.parent_session_id or '-'}\n"
        f"- owner: {args.capability_owner or '-'}\n"
        f"- owner_harness: {args.owner_harness or '-'}\n"
        f"- worktree: {args.worktree}\n"
        f"- artifact_root: {args.artifact_root}\n"
        f"{h.artifact_context_prompt(artifact_env)}"
    )


def owner_continuation_prompt(h, args, prompt: str, recovery: str) -> str:
    """The owner prompt and its recovery context (`dispatch_replacement.recovery_instructions`). An owner that
    takes over from an earlier owner of its route is told `unit_continue.owner_turn_prompt` instead: a woken
    session gets only this attempt's facts and what is new."""
    import unit_continue
    from worker_bootstrap import deck_prompt
    plan, told = getattr(args, "session_plan", None), prompt + recovery
    if unit_continue.owner_predecessor(args) and plan is not None:
        facts = dispatch_metadata_prompt(h, args) + (launch_policy_prompt(args) if plan.kind == "resumed" else "")
        told = unit_continue.owner_turn_prompt(args, plan, facts, prompt, recovery, args.jobs_path)
    decks = deck_prompt(args, recovery, already=told)        # a woken session, or a deck only the recovery names
    return told + (decks and "\n" + decks)


def launch_policy_prompt(args) -> str:
    """Give a woken owner this launch's policies even if its session holds older instructions."""
    import commit_policy
    import worker_bootstrap as wb
    commit = commit_policy.prompt_clause(args) or "This launch's commit policy: commit as the owner contract says.\n"
    policy = commit + wb.declared_scope_prompt(args, os.environ)
    if getattr(args, "assigned_contract", None) == "autopilot-code":
        policy += "\n" + wb.owner_runtime_commands_prompt(args.assigned_contract) + "\n"
    return policy


def owner_session_arguments(args) -> list:
    """The supervisor flag that wakes the earlier owner's session (Claude and OpenCode supervisors)."""
    import unit_continue
    plan = getattr(args, "session_plan", None)
    if unit_continue.owner_predecessor(args) and plan is not None and plan.kind == "resumed":
        return ["--resume-session", plan.session_id]
    return []


def carry_session(h, args, home, *, jobs: Path, prompt_path: Path, fresh_prompt: Callable[[], str]) -> None:
    """Carry the earlier session's file into this launch's worker home (`unit_continue.transplant`).

    The session was found before the claim. When it can no longer be carried (its home was removed since), this
    launch starts fresh instead of failing: the plan becomes `fresh:session-missing`, the row says so, and the
    prompt file holds what a fresh session is told (`fresh_prompt`, read after the plan changed)."""
    import unit_continue
    try:
        unit_continue.transplant(getattr(args, "session_plan", None), home)
        return
    except (OSError, unit_continue.ContinueError):
        pass
    args.session_plan = unit_continue.SessionPlan("fresh", "session-missing", "", "")
    h.annotate_attempt_row(jobs, args.attempt_id, {"session": args.session_plan.row_value})
    text = fresh_prompt()
    Path(h.frame_repository.execution_path(prompt_path)).write_text(text, encoding="utf-8")
    record_input_digest(h, args, jobs, text)


def record_input_digest(h, args, jobs: Path, text: str) -> None:
    """Record the digest of the input just written, which later proves a kept copy is that input.

    A new row is registered with its digest (`append_job`), so only a row that says something else
    is written again. A digest that cannot be recorded costs only that proof, never the launch."""
    digest = input_digest(text)
    try:
        if _recorded_input_digest(jobs, args.attempt_id) != digest:
            h.annotate_attempt_row(jobs, args.attempt_id, {"input_sha256": digest})
    except (h.DispatchContractError, OSError):
        pass


def input_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _recorded_input_digest(jobs: Path, attempt_id: str) -> str | None:
    """The input digest the registry's row of this attempt holds; None too when it cannot be read."""
    try:
        lines = dispatch_registry_cache.registry_file_lines(jobs)
    except OSError:
        return None
    for line in lines:
        if line_may_hold(line, attempt_id):
            fields = line.split("\t")
            if len(fields) == 6 and row_has_attempt(fields[5], attempt_id):
                return parse_registry_metadata(fields[5]).get("input_sha256")
    return None


def assignment_prompt_tail(h, args, task: str, *, heartbeat: str, commit_clause: str) -> str:
    """Progress, commit policy, sub-session, released intent, unit and assignment sections."""
    return (
        f"{heartbeat}"
        f"{commit_clause}"
        f"{h.stage_session_prompt(args)}"
        f"{h.released_task_prompt(args)}"
        f"{h.unit_bootstrap_prompt(args, task, os.environ)}"
        f"{h.assignment_prompt(args, task, os.environ)}"
    )


def unit_leg_ending(h, worker_type) -> str:
    """How a unit route's worker ends: the kernel's closing contract, without the paragraph that only a
    supervised owner reads, how a review opens its report, and the one ending rule. The terminal reader
    takes only that three-line end, so every turn of the leg is told it."""
    import worker_bootstrap as wb
    contract = "\n\n".join(paragraph for paragraph in wb.worker_terminal_contract(h.ROOT).split("\n\n")
                            if "supervised owner" not in paragraph)
    return f"{contract}\n\n{wb.unit_verdict_prompt(worker_type)}{wb.worker_ending_prompt()}"


def unit_leg_prompt(h, args, task: str, *, commit_clause: str = "") -> str | None:
    """The whole first instruction of a unit route's worker, or None when this launch is not one.

    The unit's text (its stance and body), the dispatch facts, a few of the kernel's safety lines, the brief,
    the node's declared scope and how to end: nothing the owner reads. A unit route has no owner above its
    worker and no stage after it, so the kernel's owner and stage rules, the capability contract and the
    route steps stay out."""
    if (getattr(args, "capability", None) != "unit" or int(getattr(args, "dispatch_depth", 0)) != 1
            or not getattr(args, "route_file", None)):
        return None
    import json
    import worker_bootstrap as wb
    route = json.loads(Path(args.route_file).read_text(encoding="utf-8"))
    from dispatch_contract_rows import caller_attempt_receipt
    caller = caller_attempt_receipt(args).removeprefix(",caller_attempt_id=")
    corrections = wb.owner_correction_prompt(args, caller=caller) if caller else ""
    scope = wb.resolve_node_scope(route, args.route_node, wb._child_scope_environment(args, route, os.environ),
                                  parent_attempt_id=getattr(args, "parent_attempt_id", None),
                                  route_file=args.route_file)
    if getattr(args, "continues_attempt_id", None):
        import unit_continue
        plan = unit_continue.plan_for_args(args, args.jobs_path, Path(h.__file__).resolve().parents[1].name)
        if unit_continue.is_review_reply(route, args) or unit_continue.frame_reply_origin(args, route):
            task = unit_continue.review_reply_prompt(plan, task)
        elif plan is not None and plan.kind == "resumed":
            # The woken session holds the brief and the kernel's rules already: only this turn's facts and text,
            # and how to end, which a long or compacted session no longer reliably holds (11-21: a closure check
            # told only "End as before" wrote its report and ended on `artifact:` and `verdict: PASS` without
            # `blocker:`, so its success read as a malformed handoff and came as an attention notice).
            return (unit_continue.turn_prompt(args, plan, dispatch_metadata_prompt(h, args), task, args.jobs_path)
                    + "\n" + corrections + unit_leg_ending(h, args.worker_type))
        else:
            task = unit_continue.turn_prompt(args, plan, "", task, args.jobs_path)
    persona = wb.unit_persona_body(h.ROOT, args.unit, wb.unit_route_field(args)) or ""
    stance = wb.unit_stance_text(h.ROOT, args.unit)
    unit_text = "\n\n".join(part for part in (stance if stance and stance not in persona else "", persona) if part)
    # A support leg (a lookup) starts no other worker, as `roles/worker-types/support.md` says: it is not told how.
    call = "" if args.worker_type == "support" else f"{wb.unit_call_prompt(h.ROOT)}\n"
    return (f"{unit_text}\n\n"
            f"{dispatch_metadata_prompt(h, args)}\n"
            f"{commit_clause}"
            f"{wb.unit_safety_prompt(args.worker_type)}"
            f"{call}"
            f"{corrections}"
            f"{wb.unit_bootstrap_prompt(args, task, os.environ)}"
            f"Assignment:\n{task.rstrip()}\n\n"
            f"{wb.worker_decisions_prompt(args, task + corrections)}"
            f"{wb.node_scope_prompt(scope, route, args.route_file)}\n"
            f"{wb.unit_output_folder_prompt(h.ROOT, args.unit, scope)}"
            f"{unit_leg_ending(h, args.worker_type)}")


def registry_gates(h, args, action: str, *, agent_home: Path, jobs: Path) -> int | None:
    """Prepare the review output request, bind the stage session, check the completion gate and
    give the named attempt its own temp folder; a preview of that attempt shows the same one."""
    try:
        h.prepare_review_output_request(args)
    except h.ProducerError as exc:
        return h.fail(
            exc.code, 65, detail=exc.detail, registry_mutation="0",
            child_spawned="0",
        )
    try:
        h.bind_stage_session(args, artifact_root=args.artifact_root, action=action)
    except h.DispatchContractError as e:
        return h.fail(e.reason, 65, detail=e.detail, child_spawned="0")
    refusal = h.route_authority.completion_gate(
        args, action, agent_home, jobs, gate=h.completion_marker_gate,
        before=(lambda: h.owner_frame_launch_gate(args.owner_route_binding, action, agent_home, jobs),))
    if refusal:
        reason, code, fields = refusal
        return h.fail(reason, code, **fields)
    args.worker_temp_dir = h.WRAPPER_COMMON.prepare_worker_temp_dir(
        args.command_attempt_id, source_root=args.worktree, artifact_root=args.artifact_root)
    return None


def bind_live_parent(h, args, action: str, *, jobs: Path,
                     parent_not_found_reason: str | None = None) -> int | None:
    """Bind a depth-2 launch to its exact live parent attempt (SD-48~50).

    OpenCode names a missing parent `live-parent-not-found`
    (`parent_not_found_reason`); the other wrappers keep the contract reason.
    """
    args.parent_binding = None
    if args.dispatch_depth == 2 and action in ("register", "start"):
        try:
            repo = args.repository_identity
            args.parent_binding = h.resolve_live_parent_attempt(
                jobs,
                parent_slug=args.parent_slug or "",
                repo=repo,
                worktree=(
                    h.parent_lookup_worktree(
                        args.worktree, args.route_file, subsession=True,
                        parent_attempt_id=args.parent_attempt_id,
                    )
                    if getattr(args, "subsession_id", None) else args.worktree
                ),
                expected_attempt_id=args.parent_attempt_id,
                expected_harness=args.parent_harness,
                expected_transport=args.parent_transport,
                expected_sandbox=args.parent_sandbox,
            )
            args.parent_attempt_id = args.parent_binding.attempt_id
        except (h.DispatchContractError, subprocess.SubprocessError) as e:
            contract = isinstance(e, h.DispatchContractError)
            if parent_not_found_reason and contract and e.reason == "parent-attempt-not-found":
                reason = parent_not_found_reason
            else:
                reason = e.reason if contract else "parent-repo-unreadable"
            detail = e.detail if contract else str(e)
            return h.fail(reason, 73, detail=detail, child_spawned="0")
    return None


def bind_entry(h, args, argv: list[str]) -> int | None:
    """Reconcile the launch lifecycle and validate the retry evidence and worktree path."""
    # A launch asks the registry many times; it keeps the generation it read.
    dispatch_registry_cache.hold_registry()
    args.replacement_input_argv = h.frame_repository.durable_argv(argv[1:])
    # parent_sandbox is used here only to tighten the override gate, never to
    # loosen it, so consuming it before the tuple-validity check is safe even
    # though it has not yet been validated.
    args.launch_lifecycle_resolution = h.reconcile_launch_lifecycle(
        args.launch_lifecycle, dict(os.environ), parent_sandbox=args.parent_sandbox
    )
    args.launch_lifecycle_requested = args.launch_lifecycle_resolution.requested
    args.launch_lifecycle = args.launch_lifecycle_resolution.effective
    args.nested_eligibility_explicit = args.nested_eligibility is not None
    if args.nested_eligibility is None:
        args.nested_eligibility = "unknown"
    if args.capacity_retry and not all(
        (args.prior_attempt_id, args.cooled_model, args.selection_source)
    ):
        return h.fail("capacity-retry-evidence-missing", 64, child_spawned="0")
    if not Path(args.worktree).is_absolute():
        return h.fail("worktree-must-be-absolute", 64, worktree=args.worktree)
    args.worktree = h.frame_repository.canonical_worktree(args.worktree)
    return None


def bind_action(args) -> str:
    """Name the launch action; a preview never carries an attempt identity."""
    action = "start" if args.start else "register" if args.register else "dry-run"
    args.action = action
    args.command_attempt_id = args.attempt_id
    if action == "dry-run":
        # Preview output must never mint or echo an identity that resembles a
        # registered attempt receipt.
        args.attempt_id = None
    return action


def bind_repository(h, args) -> int | None:
    """Require the worktree directory and bind its repository identity."""
    worktree = Path(args.worktree)
    if not worktree.is_dir():
        return h.fail("worktree-not-found", 66, worktree=args.worktree)
    try:
        from dispatch_contract import launch_repository_identity
        args.repository_identity, args.repository_kind = launch_repository_identity(
            h.frame_repository.execution_path(args.worktree), args.route_file or os.environ.get("AGENT_OWNER_ROUTE_FILE"))
    except h.DispatchContractError as exc:
        return h.fail(exc.reason, 65, detail=exc.detail, worktree=args.worktree, child_spawned="0")
    return None


def validate_dispatch_shape(h, args, *, qa_fields: Mapping[str, str]) -> int:
    """Resolve QA from intensity and validate the intensity and dispatch depth."""
    try:
        args.qa = h.resolve_qa(args.intensity, args.qa)
    except h.DispatchModeContractError as exc:
        return h.fail(exc.reason, 64, **exc.fields, **qa_fields)
    if args.intensity not in h.INTENSITY_LEVELS:
        return h.fail(
            "invalid-dispatch-intensity",
            64,
            intensity=args.intensity,
            allowed_intensity="direct,quick,standard,strong,thorough,adversarial",
        )
    if args.dispatch_depth not in (1, 2):
        return h.fail("invalid-dispatch-depth", 64, dispatch_depth=str(args.dispatch_depth), allowed_dispatch_depth="1,2")
    if args.dispatch_depth == 2 and not args.parent_slug:
        return h.fail("missing-dispatch-parent", 64, dispatch_depth=str(args.dispatch_depth))
    if args.dispatch_depth == 2 and args.intensity in {"direct", "quick"}:
        return h.fail("invalid-depth-two-intensity", 64, dispatch_depth=str(args.dispatch_depth), intensity=args.intensity)
    return 0


def check_nested_eligibility(h, args, action: str, harness: str) -> int | None:
    """Bind the internal eligibility probe and refuse an ineligible nested launch."""
    args.eligibility_probe = "-"
    h.bind_internal_eligibility_probe(args)
    try:
        h.validate_nested_eligibility(
            dispatch_depth=args.dispatch_depth, action=action, parent_harness=args.parent_harness,
            parent_transport=args.parent_transport, parent_sandbox=args.parent_sandbox,
            child_harness=harness, launch_authority=args.launch_authority,
            status=args.nested_eligibility, source=args.eligibility_source,
        )
    except h.DispatchContractError as e:
        return h.fail(
            e.reason, 69, detail=e.detail,
            parent_harness=args.parent_harness or "-",
            parent_transport=args.parent_transport or "-",
            parent_sandbox=args.parent_sandbox or "-",
            child_harness=harness,
            launch_authority=args.launch_authority,
            nested_eligibility=args.nested_eligibility,
            eligibility_source=args.eligibility_source or "-",
            eligibility_failure_class=args.eligibility_failure_class or "-",
            eligibility_probe=args.eligibility_probe,
        )
    return None


def bind_owner_route(h, args, harness: str) -> int | None:
    """Bind the owner route from the environment and check its launch tuple."""
    try:
        args.owner_route_binding = h.binding_from_environment(
            dict(os.environ),
            worktree=args.worktree,
            capability=args.capability,
            capability_mode=args.capability_mode,
            intensity=args.intensity,
            harness=harness,
        )
        if args.owner_route_binding:
            failure_fields = h.owner_binding_tuple_failure_fields(
                dispatch_depth=args.dispatch_depth, worker_type=args.worker_type, route_file=args.route_file)
            if failure_fields:
                return h.fail("owner-route-binding-tuple-invalid", 65, child_spawned="0", **failure_fields)
    except h.OwnerRouteBindingError as exc:
        return h.fail(str(exc), 65, child_spawned="0")
    return None


def expect_replica_batch(h, args, action: str, harness: str) -> int | None:
    """Read the parallel-group replica expectation; a member starts only through its batch."""
    args.replica_batch_expectation = None
    if action in {"register", "start"}:
        try:
            args.replica_batch_expectation = h.replica_batch_expectation(
                args.route_file,
                args.route_node,
                action,
                attempt_id=args.attempt_id or "",
                parent_attempt_id=args.parent_attempt_id or "",
                harness=harness,
                fallback_hop=args.fallback_hop,
                fallback_ordinal=args.fallback_ordinal,
            )
        except h.DispatchContractError as exc:
            return h.fail(exc.reason, 65, detail=exc.detail, child_spawned="0")
        if (
            args.replica_batch_expectation is not None
            and not os.environ.get(h.GOVERNOR_RESERVATION_ENV)
        ):
            return h.fail(
                "parallel-group-batch-required",
                65,
                detail="parallel-group start requires dispatch-batch admission",
                child_spawned="0",
            )
    return None


def rebind_replica_batch(h, args, action: str, harness: str, **identity) -> int | None:
    """Re-read a starting replica's expectation once its attempt identity is known."""
    if action == "start" and args.replica_batch_expectation is not None:
        try:
            args.replica_batch_expectation = h.replica_batch_expectation(
                args.route_file,
                args.route_node,
                action,
                attempt_id=args.attempt_id,
                parent_attempt_id=args.parent_attempt_id or "",
                harness=harness,
                fallback_hop=args.fallback_hop,
                fallback_ordinal=args.fallback_ordinal,
                **identity,
            )
        except h.DispatchContractError as exc:
            return h.fail(exc.reason, 65, detail=exc.detail, child_spawned="0")
    return None


def apply_attempt_policy(h, args, harness: str) -> int | None:
    """Resolve the attempt's fallback hop, quick and replacement limits."""
    try:
        attempt_policy = h.headless_attempt_policy(
            route_file=args.route_file, route_node=args.route_node,
            intensity=args.intensity, harness=harness,
            dispatch_depth=args.dispatch_depth, parent_slug=args.parent_slug,
            execution_surface=args.execution_surface,
            registered_worker=bool(args.registered_worker),
            fallback_hop=args.fallback_hop,
            fallback_ordinal=args.fallback_ordinal,
            parent_harness=args.parent_harness,
            parent_transport=args.parent_transport,
            parent_sandbox=args.parent_sandbox,
            launch_authority=args.launch_authority,
        )
    except h.DispatchContractError as e:
        return h.fail(e.reason, 65, detail=e.detail, child_spawned="0")
    args.fallback_hop = str(attempt_policy["fallback_hop"])
    args.fallback_ordinal = int(attempt_policy["fallback_ordinal"])
    args.quick_attempt = bool(attempt_policy["quick"])
    args.quick_attempt_limit = attempt_policy["terminal_attempt_limit"]
    args.replacement_attempt_limit = attempt_policy["replacement_attempt_limit"]
    args.replacement_notes = attempt_policy["replacement_notes"]
    return None


def resolve_launch_models(h, args, *, model_error_fields: Mapping[str, str]) -> int | None:
    """Resolve the model settings and the profile selection receipt."""
    try:
        args.resolved_model_settings = h.resolve_model_settings(args)
        from unit_continue import frame_reply_origin
        if origin := frame_reply_origin(args):
            harness = Path(h.__file__).resolve().parents[1].name
            if (harness, args.resolved_model_settings["model"]) != (origin["harness"], origin["model"]):
                return h.fail("frame-reply-model-unavailable", 65, child_spawned="0")
        from model_profile import selection_receipt, ModelProfileError
        try:
            args.profile_selection_receipt = selection_receipt(args)
        except (ModelProfileError, OSError, ValueError) as exc:
            return h.fail(getattr(exc, "reason", "profile-selection-invalid"), 65, child_spawned="0")
    except h.ModelSelectionError as e:
        fields = {"detail": str(e), **model_error_fields}
        if args.model_role:
            fields["model_role"] = args.model_role
        return h.fail(e.reason, 64, **fields)
    return None


def select_model_settings(h, args, *, harness: str, label: str, knob: str,
                          role_settings: Callable[[Any], dict],
                          top_from_request: bool = False,
                          missing_selection_detail: str | None = None) -> dict:
    """Choose a launch's model: inherited, route-sealed profile, role or explicit.

    `knob` names the harness's model tuning argument and settings key (Claude
    `effort`, Codex `reasoning`, OpenCode `variant`); `role_settings` resolves a
    `--model-role` through the harness's role map. OpenCode reads the `top`
    exception from the requested profile (`top_from_request`) because it
    resolves `top` to another label.
    """
    tuning = getattr(args, knob)
    try:
        h.validate_registered_profile(
            args.model_profile,
            registered_worker=bool(args.registered_worker),
            dispatch_depth=args.dispatch_depth,
            worker_type=args.worker_type,
        )
    except h.ModelProfileError as exc:
        raise h.ModelSelectionError("invalid-dispatch-model-profile", str(exc)) from exc
    try:
        binding = getattr(args, "owner_route_binding", None)
        route_file = getattr(args, "route_file", None) or getattr(binding, "route_file", None)
        h.require_top_route(
            route_file,
            profile=args.model_profile or "",
            # Pass the launching node so a frame anchor leg is checked against
            # ITS OWN sealed profile, not the owner's. Without this the route
            # compiles `top` onto the anchor and this wrapper refuses it.
            node=getattr(args, "route_node", None),
            worker_type=args.worker_type,
        )
    except h.ModelProfileError as exc:
        raise h.ModelSelectionError(exc.reason, str(exc)) from exc
    if args.inherit_model_settings:
        if args.model_profile or args.model_role or args.model or tuning:
            raise h.ModelSelectionError(
                "invalid-dispatch-model-selection",
                f"--inherit-model-settings is mutually exclusive with --model-profile, --model-role, --model, and --{knob}",
            )
        # The shared rule (model_config.inheritance_refusal): refused while this
        # adapter declares a main-session-only model and off the documented surface.
        refusal = h.inheritance_refusal(h._model_policy(), label)
        if refusal:
            raise h.ModelSelectionError(*refusal)
        return {
            "source": "inherit", "role": "inherit", "profile": "unsealed",
            "tier": "inherit", "granularity": "legacy", "model": "inherit", knob: "inherit",
        }
    if args.model_profile:
        if not args.model_role and args.worker_type != "owner":
            raise h.ModelSelectionError(
                "model-profile-role-required",
                "route-bound --model-profile requires the independently sealed --model-role",
            )
        if bool(args.model) != bool(tuning):
            raise h.ModelSelectionError(
                "invalid-dispatch-model-selection",
                f"capacity override requires --model and --{knob} together",
            )
        if (args.model or tuning) and not args.capacity_retry:
            raise h.ModelSelectionError(
                "model-profile-override-forbidden",
                "a route-sealed model profile may use a concrete override only on a checked capacity retry "
                "(to choose a model, seal it at compose time: capability-route.py compose --pin <target>=<harness>:<model>[@<effort>])",
            )
        top_profile = h.TOP_PROFILE
        top_override = (
            "profile-top-override-forbidden",
            "the top exception profile admits no concrete --model override, capacity retry included",
        )
        if top_from_request and args.model_profile == top_profile and args.model:
            # No cascade in or out, on every adapter: nothing runs under the
            # `top` label but the top model itself, even where `top` collapses
            # onto another tier and the resolved label no longer says `top`.
            raise h.ModelSelectionError(*top_override)
        # A route-sealed selection pin (`compose --pin`) beats the profile's
        # own model. A checked capacity retry can replace an ordinary pin, and the receipt
        # then says `pin+capacity` with the pinned model so nothing is
        # overwritten silently.
        try:
            pin = h.route_selection_pin(route_file, worker_type=args.worker_type, adapter=harness)
        except h.ModelProfileError as exc:
            raise h.ModelSelectionError(exc.reason, str(exc)) from exc
        pin_model = pin.get("model")
        is_frame = h.route_authority.pin_target(args.worker_type) == "frame"
        try:
            resolved, _receipt = h.resolve_runtime_profile(harness, args.model_profile, source_root=h.ROOT)
        except h.ModelProfileError as exc:
            from model_profile import top_model_pin

            if (exc.reason != "profile-not-set" or not args.registered_worker or args.model_profile == top_profile
                    or is_frame or not pin_model
                    or not top_model_pin({"harness": harness, "model": pin_model}, config=h._model_policy())):
                reason = exc.reason if exc.reason == "profile-not-set" else "invalid-dispatch-model-profile"
                raise h.ModelSelectionError(reason, str(exc)) from exc
            # Off leaves this profile without a default model. The pin supplies one.
            balanced, _ = h.resolve_runtime_profile(harness, "balanced", source_root=h.ROOT)
            resolved = {**balanced, "profile": args.model_profile}
        model = args.model or resolved["model"]
        if not top_from_request and resolved["profile"] == top_profile and args.model:
            raise h.ModelSelectionError(*top_override)
        value = tuning or resolved["budget"]
        if pin["status"] == "applied":
            if args.model and not is_frame:
                from model_profile import top_model_pin

                if top_model_pin({"harness": harness, "model": pin_model}, config=h._model_policy()):
                    raise h.ModelSelectionError(top_override[0], "a capacity retry cannot replace a pinned top model")
            if not args.model:
                model, value = pin_model, pin["effort"] or resolved["budget"]
            source = "pin+capacity" if args.model else "pin"
            # route_selection_pin screens top models on copied advisory pins before this exemption.
            if not is_frame and (args.model or not args.registered_worker):
                h._require_headless_model(model, source)
        elif top_from_request:
            source = "profile+capacity" if args.model else "profile"
            if args.model_profile != top_profile:
                h._require_headless_model(model, f"profile:{args.model_profile}")
        elif resolved["profile"] == top_profile:
            # The sealed top profile covers exactly the model it resolves to.
            source = "profile-top"
        else:
            h._require_headless_model(model, f"profile:{args.model_profile}")
            source = "profile+capacity" if args.model else "profile"
        return {
            "source": source,
            "role": args.model_role or "_kernel/owner",
            "profile": resolved["profile"],
            "tier": resolved["tier"],
            "granularity": resolved["granularity"],
            "model": model,
            knob: value,
            "pin_status": pin["status"],
            **({"pin_model": pin_model} if pin["status"] == "applied" else {}),
        }
    if args.model_role and args.model:
        raise h.ModelSelectionError(
            "invalid-dispatch-model-selection",
            "--model-role is mutually exclusive with --model (tier-hopping); "
            f"situational tuning keeps the role's tier and adjusts --{knob} only",
        )
    if args.model_role:
        # 2026-07-22 사용자 원칙: 역할의 티어(모델)는 고정, 상황별 조절은 knob만.
        return role_settings(args)
    if not args.model and not tuning:
        raise h.ModelSelectionError(
            "missing-dispatch-model-selection",
            missing_selection_detail or f"main dispatch must choose --model-role or --model with --{knob}",
        )
    if not args.model or not tuning:
        raise h.ModelSelectionError(
            "invalid-dispatch-model-selection",
            f"--model and --{knob} must be provided together",
        )
    h._require_headless_model(args.model, "explicit")
    return {
        "source": "explicit", "role": "-", "profile": "unsealed",
        "tier": "explicit", "granularity": "legacy", "model": args.model, knob: tuning,
    }


def worker_environment(h, args, *, harness: str, jobs: Path, governor_root: Path,
                       reservation_token: str, permission_env: Mapping[str, str],
                       current_sandbox: str, supervised: bool,
                       extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """The child environment every wrapper gives its claimed worker.

    The inherited environment (`inherited_environment`), then the dispatch identity,
    route, artifact, governor and registry values. `permission_env` is the
    harness's runtime permission context, `extra` its own additional variables.
    """
    review = args.review_output_binding
    env = inherited_environment()
    env.update({
        "AGENT_SESSION_ROLE": "worker",
        "AGENT_DISPATCH_CHILD": "1",
        "AGENT_DISPATCH_DEPTH": str(args.dispatch_depth),
        "AGENT_DISPATCH_ATTEMPT_SCHEMA_VERSION": "2",
        "AGENT_DISPATCH_TRANSPORT": "headless",
        "AGENT_DISPATCH_EXECUTION_SURFACE": args.execution_surface,
        "AGENT_DISPATCH_REGISTERED_WORKER": str(int(bool(args.registered_worker))),
        "AGENT_DISPATCH_FALLBACK_HOP": args.fallback_hop,
        "AGENT_DISPATCH_PARENT_CWD": (
            h._effective_parent_cwd(args) if (args.parent_slug or args.parent_session_id) else ""
        ),
        "AGENT_DISPATCH_INTENSITY": args.intensity,
        "AGENT_DISPATCH_CAPABILITY_MODE": args.capability_mode,
        # This session's own slug — the conductor Stop gate / dispatch-wait
        # identify "open child rows whose parent= equals MY slug" and cannot
        # do so from AGENT_DISPATCH_PARENT_SLUG (which points at the parent).
        "AGENT_DISPATCH_SELF_SLUG": args.slug,
        "AGENT_DISPATCH_PARENT_SLUG": args.parent_slug or "",
        "AGENT_DISPATCH_ATTEMPT_ID": args.attempt_id,
        "AGENT_DISPATCH_PARENT_ATTEMPT_ID": args.parent_attempt_id or "",
        "AGENT_DISPATCH_PARENT_SESSION_ID": args.parent_session_id or "",
        "AGENT_DISPATCH_WORKER_TYPE": args.worker_type,
        **permission_env,
        "AGENT_DISPATCH_ASSIGNED_CONTRACT": args.assigned_contract,
        "AGENT_DISPATCH_OWNER": args.capability_owner or "",
        "AGENT_DISPATCH_OWNER_HARNESS": args.owner_harness or "",
        "AGENT_ARTIFACT_ROOT": args.artifact_root,
        "AGENT_DISPATCH_WORKTREE": review["worktree"] if review else args.worktree,
        "AGENT_REVIEW_OUTPUT": review["output_path"] if review else "",
        "AGENT_REVIEW_CYCLE_ID": review["cycle_id"] if review else "",
        "AGENT_REVIEW_PRODUCER_ID": review["producer_id"] if review else "",
        # W7C producer lifecycle: the owner's open cycle (issued by
        # `artifact_producer.py begin` before the first write) is passed
        # through unchanged so stage workers write into the same
        # `campaigns/<camp>/cycles/<cyc>/artifacts/` and never issue a
        # second lineage.
        **h.artifact_cycle_environment(os.environ),
        "AGENT_RUNTIME_DIR": getattr(args, "runtime_dir", ""),
        "AGENT_RAW_DATA_DIR": getattr(args, "raw_data_dir", "") or getattr(args, "runtime_dir", ""),
        "REPORT_BUNDLE_ROOT": str(args.report_bundle_root or ""),
        "AGENT_ROUTE_FILE": (
            args.route_file
            or (args.owner_route_binding.route_file if args.owner_route_binding else "")
        ),
        "AGENT_ROUTE_ID": (
            args.route_id
            or (args.owner_route_binding.route_id if args.owner_route_binding else "")
        ),
        "AGENT_ROUTE_NODE": args.route_node or "",
        "AGENT_MODEL_GOVERNOR_ROOT": str(governor_root),
        h.GOVERNOR_RESERVATION_ENV: reservation_token,
        "AGENT_HOME": str(args.agent_home),
        "AGENT_DISPATCH_JOBS": str(jobs),
        # A worker inherits AGENT_HOME at the managed release; keep its
        # bytecode out of that immutable tree (defect Q pairing).
        **h.bytecode_cache_env(),
        **h.parent_completion.worker_runtime_identity(harness),
        "AGENT_DISPATCH_CURRENT_TRANSPORT": "headless",
        "AGENT_DISPATCH_CURRENT_SANDBOX": current_sandbox,
        **h.stage_session_environment(args),
        "AGENT_DISPATCH_COMPLETION_MODE": "supervised" if supervised else "poll",
        **h.WRAPPER_COMMON.worker_temp_environment(getattr(args, "worker_temp_dir", "")),
        **(extra or {}),
    })
    return env

worker_environment = partial(timed_start_call, "worker-environment", worker_environment)


def apply_worker_fields(env: dict, args, *, worker_mode: bool = True) -> None:
    """Publish the grant file and the optional role, mode and unit; clear the absent ones."""
    if args.execution_access_grant is not None:
        env["AGENT_DISPATCH_EXECUTION_ACCESS_FILE"] = str(args.execution_access_grant.source_path)
    fields = [("AGENT_DISPATCH_WORKER_ROLE", args.worker_role)]
    if worker_mode:
        fields.append(("AGENT_DISPATCH_WORKER_MODE", args.worker_mode))
    fields.append(("AGENT_DISPATCH_UNIT", args.unit))
    for key, value in fields:
        if value:
            env[key] = value
        else:
            env.pop(key, None)


@dataclass
class GovernorClaim:
    """The model governor claim of one registered attempt.

    `rc` is set when the wrapper must return it before any launch. `launch` holds the
    attempt's launch lock from here until its worker runs or its row is closed.
    """

    rc: int | None
    governor: Path | None = None
    governor_root: Path | None = None
    reservation_token: str = ""
    launch: ExitStack = field(default_factory=ExitStack)


def begin_clean_head_read(args) -> None:
    """Read a depth-1 owner's source state beside the launch steps that follow.

    `git status` takes up to three seconds in a cold network checkout; the worker's home,
    grant and scope are prepared meanwhile, so the launch does not wait for it twice."""
    if not (args.dispatch_depth == 1 and args.worker_type == "owner" and args.registered_worker
            and args.capability.startswith("autopilot-")):
        return
    from dispatch_replacement import clean_source_head
    found: list = []
    reader = threading.Thread(
        target=lambda: found.append(clean_source_head(args.worktree, args.artifact_root)), daemon=True)
    args.clean_head_reader = (reader, found)
    reader.start()


def clean_head_read(args) -> str | None:
    """The head `begin_clean_head_read` found clean, or None when it was not read or not clean."""
    reader, found = getattr(args, "clean_head_reader", (None, []))
    if reader is not None:
        reader.join()
    return found[0] if found else None


def claim_registered_attempt(h, args, action: str, *, jobs: Path, prompt_path: Path,
                             prompt_text: str,
                             before_claim: Callable[[], int | None] | None = None) -> GovernorClaim:
    """Reserve the governor slot, register the row, write the prompt and bind the owner.

    Register before launch so harvest can always reclaim the attempt even if the
    launch itself never comes up. `before_claim` runs first for registering
    actions and may stop the launch with a return code.
    """
    governor = h.ROOT / "utilities" / "model-worker-governor.py"
    try:
        governor_root = h.resolve_model_governor_root(args.artifact_root)
    except h.DispatchContractError as exc:
        return GovernorClaim(h.fail(exc.reason, 73, detail=exc.detail, child_spawned="0"))
    claim = GovernorClaim(None, governor, governor_root, "")
    args.replica_batch_reservation = {}
    if action in ("register", "start"):
        if before_claim is not None:
            rc = before_claim()
            if rc is not None:
                claim.rc = rc
                return claim
        if action == "start":
            try:
                claim.reservation_token, args.replica_batch_reservation = h.reserve_governor_token(
                    governor,
                    governor_root,
                    "dispatch",
                    provided_token=os.environ.get(h.GOVERNOR_RESERVATION_ENV, ""),
                    expected_reservation=args.replica_batch_expectation,
                )
            except h.DispatchContractError as exc:
                claim.rc = h.fail(exc.reason, 75, detail=exc.detail, child_spawned="0",
                                  **h.governor_refusal_fields(exc))
                return claim
        reservation_token = claim.reservation_token
        args.input_sha256 = input_digest(prompt_text)
        try:
            args.attempt_claimed = h.append_job(jobs, args)
            if action == "start":
                # One caller at a time prepares and launches a registered attempt: two at once
                # build the same worker home, and the one that fails closes the row of the other.
                timed_start_call("attempt-launch-lock", claim.launch.enter_context,
                                 _launch_serialization_lock(jobs, args.attempt_id))
                args.attempt_claimed = h.attempt_launch_is_available(
                    jobs, args.attempt_id
                )
            h.parent_completion.validate_registered_delivery(args, jobs, read=h.registered_parent_delivery)
        except h.DispatchContractError as e:
            h.cancel_governor_reservation(governor, governor_root, reservation_token)
            claim.rc = h.fail(e.reason, 73, detail=e.detail, child_spawned="0")
            return claim
        except h.ManagedDispatchError as e:
            h.cancel_governor_reservation(governor, governor_root, reservation_token)
            claim.rc = h.fail(str(e), 73, child_spawned="0")
            return claim
        if args.attempt_claimed:
            h.initialize_supervised_owner_input(args, jobs)
            try:
                Path(h.frame_repository.execution_path(prompt_path)).write_text(prompt_text, encoding="utf-8")
            except OSError as exc:
                h.annotate_attempt_row(
                    jobs, args.attempt_id, {"launch_outcome": "never-launched"}
                )
                h.cancel_governor_reservation(governor, governor_root, reservation_token)
                h.close_job_row(
                    jobs, args.slug, args.worktree,
                    "prompt-materialization-failed", "", args.attempt_id,
                )
                claim.rc = h.fail(
                    "prompt-materialization-failed", 73,
                    detail=str(exc), child_spawned="0",
                )
                return claim
            record_input_digest(h, args, jobs, prompt_text)
            if action == "start":
                begin_clean_head_read(args)
                try:
                    timed_start_call("artifact-owner-binding", h.bind_owner_launch, args, jobs)
                except h.ProducerError as exc:
                    h.annotate_attempt_row(jobs, args.attempt_id, {"launch_outcome": "never-launched"})
                    h.cancel_governor_reservation(governor, governor_root, reservation_token)
                    h.close_job_row(jobs, args.slug, args.worktree, "producer-binding-failed", "", args.attempt_id)
                    claim.rc = h.fail(exc.code, 73, detail=exc.detail, child_spawned="0")
                    return claim
    else:
        args.attempt_claimed = False

    if action == "start" and not args.attempt_claimed:
        claim.launch.close()
        h.cancel_governor_reservation(governor, governor_root, claim.reservation_token)
    return claim


@dataclass
class LaunchSpec:
    """What one harness does differently while launching a claimed attempt."""

    harness: str
    runtime_sandbox: Callable[[], str]
    grant_runtime: Callable[[], str]
    grant_kwargs: Callable[[], dict]
    metadata_head: Callable[[dict], dict] | None = None
    metadata_after_scope: Callable[[dict, dict], None] | None = None
    scope_kwargs: Callable[[], dict] | None = None
    metadata_after_grant: Callable[[dict, dict], None] | None = None
    parent_exit_launch_reason: bool = True
    launch_failure_child_spawned: bool = True
    after_foreground_settle: Callable[[Any, dict, bool], None] | None = None


def launch_claimed_attempt(h, spec: LaunchSpec, args, *, claim: GovernorClaim, **launch) -> int | None:
    """Launch a claimed attempt and follow it to its lifecycle's return point.

    Returns the wrapper's exit code when the launch stops early, else None.
    """
    with claim.launch:  # a launch that stops early closes its row first, then lets the next caller look
        return _launch_claimed_attempt(h, spec, args, claim=claim, **launch)


def _launch_claimed_attempt(h, spec: LaunchSpec, args, *, jobs: Path, env: dict, command: str,
                            claim: GovernorClaim, log_path: Path, prompt_path: Path,
                            agent_home: Path, default_roots) -> int | None:
    governor, governor_root = claim.governor, claim.governor_root
    reservation_token = claim.reservation_token
    timed_start_call("completion-sidecar", h.launch_parent_completion_sidecar, args, jobs)
    if args.managed_sidecar_state == "launch-failed":
        h.annotate_attempt_row(
            jobs, args.attempt_id, {"launch_outcome": "never-launched"}
        )
        h.cancel_governor_reservation(
            governor, governor_root, reservation_token
        )
        h.close_job_row(
            jobs,
            args.slug,
            args.worktree,
            "managed-sidecar-launch-failed",
            "",
            args.attempt_id,
        )
        return h.fail(
            "managed-sidecar-launch-failed",
            75,
            detail=args.managed_sidecar_reason,
            attempt_id=args.attempt_id,
            child_spawned="0",
        )
    fence_failure_read_fd, fence_failure_write_fd = os.pipe()

    def close_fence_failure_write():
        """Close the wrapper's end once: a number closed again may by then be another file's."""
        nonlocal fence_failure_write_fd
        fd, fence_failure_write_fd = fence_failure_write_fd, -1
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    if args.launch_lifecycle == h.FOREGROUND_SCOPED:
        args.foreground_timeout = timeout_by_end(args.foreground_timeout, os.environ)
    args.watchdog_budget = h.begin_finite_watchdog(args.foreground_timeout)
    def spawn_worker(gate_fd: int) -> subprocess.Popen:
        fence_command = [
            sys.executable, str(h.ROOT / "utilities" / "launch-fence.py"),
            "--parent-pid", str(os.getpid()),
            "--gate-fd", str(gate_fd),
            "--failure-fd", str(fence_failure_write_fd),
            "--jobs", str(jobs), "--attempt-id", args.attempt_id,
        ]
        if args.route_file:
            fence_command.extend(
                [
                    "--route-file", args.route_file,
                    "--launch-phase", args.action,
                ]
            )
        fence_command.extend(
            [
                "--post-release-parent-death-signal",
                "kill" if args.launch_lifecycle == h.FOREGROUND_SCOPED else "none",
                "--",
                sys.executable, str(governor), "--root", str(governor_root),
                "run", "--class", "dispatch", "--", "sh", "-c", command,
            ]
        )
        if args.review_output and args.launch_lifecycle == h.DETACHED:
            try:
                args.review_watchdog_handle = h.launch_review_watchdog(
                    fence_command, gate_fd=gate_fd, budget=args.watchdog_budget,
                    attempt_id=args.attempt_id,
                    nonce=args.review_governed_lease_nonce,
                    failure_fd=fence_failure_write_fd, env=env,
                    lease_release_spec={
                        "root": args.artifact_root,
                        "cycle_id": args.review_output_binding["cycle_id"],
                        "attempt_id": args.attempt_id,
                    }, jobs=jobs,
                )
            finally:
                close_fence_failure_write()
            return args.review_watchdog_handle.process
        try:
            return subprocess.Popen(
                fence_command,
                env=h.frame_repository.child_environment(env),
                start_new_session=True,
                **h.frame_repository.child_process_options(pass_fds=(gate_fd, fence_failure_write_fd)),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        finally:
            close_fence_failure_write()
    launch_metadata = {
        **args.launch_lifecycle_resolution.metadata(),
        "runtime_sandbox": spec.runtime_sandbox(),
        **(spec.metadata_head(env) if spec.metadata_head else {}),
    }
    from dispatch_capacity_evidence import launch_scope
    launch_metadata.update(timed_start_call("runtime-scope", launch_scope, spec.harness, env))
    if spec.metadata_after_scope:
        spec.metadata_after_scope(launch_metadata, env)
    grant_route_id, grant_route_hash = args.route_id, args.route_hash
    if not grant_route_id and not grant_route_hash and args.owner_route_binding:
        grant_route_id = args.owner_route_binding.route_id
        grant_route_hash = args.owner_route_binding.route_hash
    if grant_route_id and grant_route_hash:
        from verification_runtime import effective_scope
        local_verification = timed_start_call("verification-scope", effective_scope, args, [*default_roots,
            *(args.execution_access_grant.writable_roots if args.execution_access_grant else ())],
            spec.harness, env, **(spec.scope_kwargs() if spec.scope_kwargs else {}))
        effective_path, effective_sha256 = timed_start_call("execution-grant", h.publish_effective_grant,
            jobs=jobs, attempt_id=args.attempt_id, route_id=grant_route_id,
            route_hash=grant_route_hash,
            runtime=spec.grant_runtime(), sandbox=spec.runtime_sandbox(),
            grant=args.execution_access_grant,
            default_writable_roots=default_roots,
            verification_scope=local_verification,
            **spec.grant_kwargs(),
        )
        launch_metadata["execution_access_effective_file"] = str(effective_path)
        launch_metadata["execution_access_effective_sha256"] = effective_sha256
    if spec.metadata_after_grant:
        spec.metadata_after_grant(launch_metadata, env)
    if args.dispatch_depth >= 2 and os.environ.get("AGENT_DISPATCH_CHILD") == "1":
        launch_metadata["pid_scope"] = "namespace-local"
    # Settled before the fenced spawn takes its locks and before this process forks the worker.
    if grant_route_id and (head := clean_head_read(args)):
        launch_metadata["launch_clean_head"] = head
    # Apply after the masked home and every nested environment merge.
    env.update(h.git_optional_locks_env())
    try:
        proc, launch_metadata = h.spawn_claimed_attempt(
            jobs,
            args.attempt_id,
            parent_binding=args.parent_binding,
            spawn=spawn_worker,
            launch_metadata=launch_metadata,
            preclaim=getattr(args, "launch_preclaim", None),
            pre_release=lambda identity: h.attach_summary_owner(
                args, log_path, prompt_path, identity
            ),
            post_claim=lambda identity: h.acquire_review_lease_after_claim(args, jobs, identity),
            launch_locked=True,
        )
        claim.launch.close()
    except h.DispatchContractError as exc:
        close_fence_failure_write()
        os.close(fence_failure_read_fd)
        if exc.reason == "attempt-launch-already-claimed":
            h.cancel_governor_reservation(
                governor, governor_root, reservation_token
            )
            print("check=ok")
            print("status=start")
            print(f"attempt_id={args.attempt_id}")
            print("duplicate_attempt=1")
            # The claimed row says nothing about whether its process still
            # runs; the shared core reads that from the process itself.
            existing_state, existing_reason = h.existing_attempt_launch_state(
                jobs, args.attempt_id
            )
            print(f"launch_state={existing_state}")
            print("registered=0")
            print("started=0")
            print("child_spawned=0")
            print(f"reason={existing_reason}")
            if existing_state in h.EXISTING_ATTEMPT_NOTES:
                print(f"note={h.EXISTING_ATTEMPT_NOTES[existing_state]}")
            return 0
        reason = (
            "parent-exited"
            if spec.parent_exit_launch_reason and exc.reason.startswith("parent-attempt-")
            else (
                "summary-owner-launch-failed"
                if exc.reason.startswith("attempt-pre-release-")
                else "launch-error"
            )
        )
        outcome = h.adapter_launch_failure_outcome(jobs, args.attempt_id, exc.reason)
        h.annotate_attempt_row(jobs, args.attempt_id, {"launch_outcome": outcome})
        h.cancel_governor_reservation(governor, governor_root, reservation_token)
        h.close_job_row(jobs, args.slug, args.worktree, reason, "", args.attempt_id)
        if not spec.launch_failure_child_spawned:
            return h.fail(exc.reason, 73, detail=exc.detail, attempt_id=args.attempt_id)
        return h.fail(
            exc.reason, 73, detail=exc.detail,
            attempt_id=args.attempt_id,
            child_spawned="1" if outcome == "post-release-failed" else "0",
        )
    except OSError as exc:
        close_fence_failure_write()
        os.close(fence_failure_read_fd)
        h.annotate_attempt_row(
            jobs, args.attempt_id, {"launch_outcome": "never-launched"}
        )
        h.cancel_governor_reservation(governor, governor_root, reservation_token)
        h.close_job_row(jobs, args.slug, args.worktree, "launch-error", "", args.attempt_id)
        return h.fail("child-launch-failed", 70, detail=str(exc), attempt_id=args.attempt_id)
    try:
        args.governor_reservation = h.wait_governor_reservation_claim(
            governor,
            governor_root,
            reservation_token,
            proc,
            expected_reservation=args.replica_batch_expectation,
            watchdog_receipt=(args.review_watchdog_handle.receipt
                              if getattr(args, "review_watchdog_handle", None) else None),
        )
    except h.DispatchContractError as exc:
        fence_failure, fence_released = h.read_launch_fence_failure(
            fence_failure_read_fd
        )
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=5.0 if getattr(args, "review_watchdog_handle", None) else 0.5)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5.0 if getattr(args, "review_watchdog_handle", None) else 0.5)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                pass
        h.cancel_governor_reservation(governor, governor_root, reservation_token)
        if fence_failure is not None:
            reason = str(fence_failure["reason"])
            # The fence knows exactly which sealed root disagreed with the
            # live one. This is a diagnostic on a path that is ALREADY
            # failing, so it can never be allowed to prevent the row from
            # closing: a raise here would leak the attempt open with a sealed
            # launch_home, which then pins its release against pruning.
            annotation = {"launch_outcome": "never-launched"}
            try:
                annotation.update(
                    h.launch_mismatch_annotation(str(fence_failure["detail"]))
                )
                h.annotate_attempt_row(jobs, args.attempt_id, annotation)
            except h.DispatchContractError:
                h.annotate_attempt_row(
                    jobs, args.attempt_id, {"launch_outcome": "never-launched"}
                )
            h.close_job_row(
                jobs, args.slug, args.worktree, reason, "", args.attempt_id,
            )
            return h.fail(
                reason, 73, detail=str(fence_failure["detail"]),
                attempt_id=args.attempt_id, registered="0", started="0",
                child_spawned="0",
            )
        post_exit = h.deterministic_post_exit_outcome(
            proc, fence_released=fence_released,
        )
        if post_exit.launch_outcome:
            h.annotate_attempt_row(
                jobs,
                args.attempt_id,
                {
                    key: value
                    for key, value in {
                        "launch_outcome": post_exit.launch_outcome,
                        "group_reap_proof": post_exit.group_reap_proof,
                        "group_reap_pgid": post_exit.group_reap_pgid,
                    }.items()
                    if value
                },
            )
        h.close_job_row(
            jobs, args.slug, args.worktree,
            "governor-reservation-transfer", "", args.attempt_id,
        )
        return h.fail(
            exc.reason, 75, detail=exc.detail,
            attempt_id=args.attempt_id, child_spawned="1",
        )
    h.read_launch_fence_failure(fence_failure_read_fd)
    # Shared-worktree aliasing (OPERATIONS §5.10 signal order ①): record
    # the child pid so liveness can use a process signal. Conductor activity
    # in the same worktree can contaminate transcript mtime.
    foreground_review_handoff = (
        getattr(args, "launch_lifecycle", h.DETACHED) == h.FOREGROUND_SCOPED
        and getattr(args, "dispatch_depth", None) == 1
        and getattr(args, "worker_type", None) == "review"
        and getattr(args, "execution_surface", None) == "registered-headless"
        and bool(getattr(args, "registered_worker", False))
        and not any(h.foreground_review_launch_identity(args).values())
    )
    start_ticks = launch_metadata.get("pid_start", "")
    if (args.dispatch_depth == 1 and args.worker_type == "owner"
            and args.launch_lifecycle == h.DETACHED):
        try:
            watcher_pid = h.launch_orphan_watch(
                jobs, agent_home, args.attempt_id, proc.pid, start_ticks or "")
        except (h.DispatchContractError, OSError) as exc:
            return h.WRAPPER_COMMON.watcher_launch_failure(
                jobs, args.attempt_id, proc, launch_metadata,
                "orphan-watch-launch-error",
                getattr(exc, "reason", "orphan-watch-launch-failed"),
                getattr(exc, "detail", str(exc)),
                materialize=h.materialize_after_terminal_close, fail=h.fail,
            )
        h.annotate_job_row(
            jobs, args.slug, args.worktree,
            f"orphan_watch=post-exit,orphan_watch_pid={watcher_pid}",
            args.attempt_id,
        )
    if args.launch_lifecycle == h.DETACHED:
        try:
            reap_watch_pid = h.launch_reap_watch(
                jobs,
                args.attempt_id,
                proc.pid,
                start_ticks or "",
                int(launch_metadata.get("pgid", "0")),
            )
        except (h.DispatchContractError, ValueError, OSError) as exc:
            return h.WRAPPER_COMMON.watcher_launch_failure(
                jobs, args.attempt_id, proc, launch_metadata,
                "reap-watch-launch-error",
                getattr(exc, "reason", "reap-watch-launch-failed" if isinstance(exc, OSError)
                        else "reap-watch-identity-invalid"),
                getattr(exc, "detail", str(exc)),
                materialize=h.materialize_after_terminal_close, fail=h.fail,
            )
        h.annotate_attempt_row(
            jobs,
            args.attempt_id,
            {"reap_watch": "post-exit", "reap_watch_pid": str(reap_watch_pid)},
        )
    args.child_pid = proc.pid
    args.child_pid_start = start_ticks
    args.launch_heartbeat = h.seed_launch_heartbeat(args, jobs, proc.pid, start_ticks)
    activity_context = None
    if args.launch_lifecycle == h.FOREGROUND_SCOPED and args.worker_type != "owner":
        try:
            from foreground_activity import build_activity_context
            activity_context = build_activity_context(
                worker_type=args.worker_type, harness=spec.harness, log_path=log_path,
                jobs=jobs, launch_metadata=launch_metadata, attempt_id=args.attempt_id,
                route_id=args.route_id, route_node=args.route_node,
                environment=env, worktree=args.worktree,
            )
        except Exception as exc:
            print(f"warning=foreground activity context unavailable: {type(exc).__name__}: {exc}", file=sys.stderr)
    if args.launch_lifecycle == h.FOREGROUND_SCOPED and foreground_review_handoff:
        binding = args.parent_binding
        try:
            outcome = h.wait_foreground(
                proc,
                args.foreground_timeout,
                watchdog_budget=args.watchdog_budget,
                activity_context=activity_context,
                parent_pid=binding.observed_pid if binding else None,
                parent_pid_start=binding.observed_pid_start if binding else None,
                parent_is_live=(
                    (lambda: h.parent_attempt_binding_is_live(jobs, binding))
                    if binding else None
                ),
            )
            foreground_seal = h.seal_foreground_result(
                jobs, args.attempt_id, proc.pid, start_ticks or "",
                int(launch_metadata.get("pgid", "0")),
                exit_code=outcome.exit_code,
                failure=outcome.failure,
                group_empty=outcome.group_empty,
            )
        except (h.DispatchContractError, ValueError) as exc:
            return h.WRAPPER_COMMON.watcher_launch_failure(
                jobs, args.attempt_id, proc, launch_metadata,
                getattr(exc, "reason", "foreground-outcome-seal-error"),
                getattr(exc, "reason", "foreground-outcome-seal-error"),
                getattr(exc, "detail", str(exc)),
                materialize=h.materialize_after_terminal_close, fail=h.fail,
            )
        try:
            reap_watch_pid = h.launch_reap_watch(
                jobs, args.attempt_id, proc.pid, start_ticks or "",
                int(launch_metadata.get("pgid", "0")),
                foreground_seal=foreground_seal,
            )
        except (h.DispatchContractError, ValueError, OSError) as exc:
            return h.WRAPPER_COMMON.watcher_launch_failure(
                jobs, args.attempt_id, proc, launch_metadata,
                "reap-watch-launch-error",
                getattr(exc, "reason", "reap-watch-launch-failed" if isinstance(exc, OSError)
                        else "foreground-outcome-seal-error"),
                getattr(exc, "detail", str(exc)),
                materialize=h.materialize_after_terminal_close, fail=h.fail,
            )
        h.annotate_attempt_row(
            jobs, args.attempt_id,
            {"reap_watch": "post-exit", "reap_watch_pid": str(reap_watch_pid)},
        )
        args.worker_exit = outcome.exit_code
        args.worker_failure = outcome.failure
    elif args.launch_lifecycle == h.FOREGROUND_SCOPED:
        binding = args.parent_binding
        outcome = h.wait_foreground(
            proc,
            args.foreground_timeout,
            parent_pid=binding.observed_pid if binding else None,
            parent_pid_start=binding.observed_pid_start if binding else None,
            parent_is_live=(
                (lambda: h.parent_attempt_binding_is_live(jobs, binding))
                if binding
                else None
            ),
            watchdog_budget=args.watchdog_budget,
            activity_context=activity_context,
        )
        h.annotate_attempt_row(
            jobs,
            args.attempt_id,
            (
                {
                    "launch_outcome": "governed-process-reaped",
                    "group_reap_proof": h.GROUP_REAP_PROOF,
                    "group_reap_pgid": str(proc.pid),
                }
                if outcome.group_empty
                else {"launch_outcome": "governed-process-reap-unverified"}
            ),
        )
        args.worker_exit = outcome.exit_code
        args.worker_failure = outcome.failure
        settled = h.settle_foreground_exit(
            jobs, args.attempt_id, log_path, outcome, worktree=args.worktree,
            artifact_root=args.artifact_root, worker_type=args.worker_type,
            legacy_close=lambda failure: h.close_job_row(
                jobs, args.slug, args.worktree, failure, "", args.attempt_id),
        )
        terminal = settled["inspection"]
        args.terminal_inspection = terminal
        args.terminal_verdict = settled["verdict"]
        args.worker_failure = settled["worker_failure"]
        terminal_closed = settled["closed"]
        if spec.after_foreground_settle:
            spec.after_foreground_settle(outcome, terminal, terminal_closed)
    else:
        # SD-15: detached launches retain the short early-death watch.
        death = h.watch_early_death(proc, log_path, args.early_exit_watch,
                                    jobs=jobs, attempt_id=args.attempt_id)
        if death:
            reason, reset = death
            h.close_job_row(jobs, args.slug, args.worktree, reason, reset, args.attempt_id)
            if reason != "capacity":
                h.write_reset_cache(agent_home, spec.harness, reason, reset, jobs)
            args.early_death = (reason, reset)
    return None
