#!/usr/bin/env python3
"""Plan, check or launch parallel slices, or the retry of one failed slice, beneath a route stage."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
from stage_session_contract import StageSessionError, load_manifest  # noqa: E402
from dispatch_contract import (  # noqa: E402
    DispatchContractError,
    GOVERNOR_RESERVATION_ENV,
    resolve_global_registry,
    resolve_model_governor_root,
)
import subdivision_batch_admission as SUBDIVISION_ADMISSION  # noqa: E402

_BATCH_SPEC = importlib.util.spec_from_file_location(
    "dispatch_batch_for_stage_session_chain", ROOT / "utilities" / "dispatch-batch.py"
)
if _BATCH_SPEC is None or _BATCH_SPEC.loader is None:
    raise ImportError("dispatch-batch.py could not be loaded")
DISPATCH_BATCH = importlib.util.module_from_spec(_BATCH_SPEC)
_BATCH_SPEC.loader.exec_module(DISPATCH_BATCH)  # type: ignore[union-attr]


def continuation_metrics(session_count: int) -> dict[str, int]:
    return {
        "baseline_runtime_joins": session_count,
        "continuation_reduction": max(0, session_count - 1),
    }


def node_for(route: dict, node_id: str) -> dict:
    found = [item for item in route.get("nodes", []) if item.get("id") == node_id]
    if len(found) != 1:
        raise StageSessionError("route-node-not-unique")
    return found[0]


LAUNCH_PHASE_BY_ACTION = {
    "check": "dry-run",
    "register": "register",
    "start": "start",
}


def _run_parallel_subdivision(
    route_record: dict, node: dict, args: argparse.Namespace, *, jobs: Path
) -> int:
    """Admit the parallel slices under their single route stage."""

    agent_home = ROOT
    artifact_root = Path(
        os.environ.get("AGENT_ARTIFACT_ROOT", str(agent_home / ".agent_reports"))
    )
    governor = ROOT / "utilities" / "model-worker-governor.py"
    governor_root = resolve_model_governor_root(artifact_root)
    try:
        # F-3 narrowed by SD-103: only a non-worktree-base slice is refused
        # here -- see `raise_if_parallel_entry_fail_closed` in
        # subdivision_batch_admission.py.
        SUBDIVISION_ADMISSION.raise_if_parallel_entry_fail_closed(args.manifest)
        admission = SUBDIVISION_ADMISSION.admit_batch(
            route=route_record, node=node, manifest_path=args.manifest,
            governor=governor, governor_root=governor_root,
            reserve=DISPATCH_BATCH.reserve_plain_slots, jobs=jobs,
        )
    except SUBDIVISION_ADMISSION.SubdivisionAdmissionError as exc:
        print(json.dumps({
            "schema_version": 1, "state": "subdivision-batch-refused",
            "chain_id": None, "reason": exc.reason, "detail": exc.detail,
            "admitted_rows": 0, "admitted_models": 0,
        }, sort_keys=True))
        return 65
    if args.action == "register":
        print(f"chain_id={admission.manifest['chain_id']}")
        print(f"registered_sessions={len(admission.sessions)}")
        return 0
    # The batch helper can only precheck before crossing into the adapter
    # subprocess; the adapter's jobs.log.lock critical section is the fence.
    results = SUBDIVISION_ADMISSION.start_admitted_batch(
        admission, parent=args.parent, jobs=jobs,
        governor_reservation_env=GOVERNOR_RESERVATION_ENV,
    )
    if any(row.get("refusal_reason") for row in results):
        # F-4: an incomplete registration is a batch refusal, not a partial
        # success with some counters at 0 -- it prints the same typed refusal
        # envelope the admission-gate failure above prints.
        print(json.dumps({
            "schema_version": 1, "state": "subdivision-batch-refused",
            "chain_id": admission.manifest["chain_id"],
            "reason": SUBDIVISION_ADMISSION.BATCH_REGISTRATION_INCOMPLETE,
            "admitted_rows": 0, "admitted_models": 0,
            "cancelled_rows": sum(int(row.get("cancelled") or 0) for row in results),
        }, sort_keys=True))
        return 65
    print(f"chain_id={admission.manifest['chain_id']}")
    print(f"chain_manifest_sha256={admission.manifest_digest}")
    print(f"registered_sessions={len(admission.sessions)}")
    print(f"registered={sum(1 for row in results if row.get('registered'))}")
    print(f"started={sum(1 for row in results if row.get('started'))}")
    print(f"child_spawned={sum(1 for row in results if row.get('started'))}")
    print("runtime_wait=registered-children")
    return 0 if all(row.get("started") for row in results) else 1



def _run_one_session_retry(manifest: dict, args: argparse.Namespace) -> int:
    """Register, seal and start the single session of a one-slice gap retry."""

    session = manifest["sessions"][0]

    def dispatch(action: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            SUBDIVISION_ADMISSION.dispatch_command(manifest, session, action, args.parent, args.jobs),
            cwd=ROOT, text=True, capture_output=True, check=False,
        )

    result = dispatch("register")
    if result.returncode:
        print(json.dumps({
            "schema_version": 1, "state": "subdivision-batch-refused",
            "chain_id": manifest["chain_id"],
            "reason": SUBDIVISION_ADMISSION.BATCH_REGISTRATION_INCOMPLETE,
            "admitted_rows": 0, "admitted_models": 0, "cancelled_rows": 0,
        }, sort_keys=True))
        print(result.stdout, end="", file=sys.stderr)
        print(result.stderr, end="", file=sys.stderr)
        return 65
    SUBDIVISION_ADMISSION.persist_chain_manifest(Path(args.jobs), manifest)
    if args.action == "register":
        print(f"chain_id={manifest['chain_id']}\nregistered_sessions=1")
        return 0
    result = dispatch("start")
    if result.returncode:
        print(result.stdout, end="")
        print(result.stderr, end="", file=sys.stderr)
        return result.returncode
    print(f"chain_id={manifest['chain_id']}\nchain_manifest_sha256={manifest['_manifest_sha256']}")
    print("registered_sessions=1\nregistered=1\nstarted=1\nstarted_subsession_index=1\nchild_spawned=1")
    print("runtime_wait=registered-children")
    return 0


# SD-103 cheap path: `plan_slices` lives in `subdivision_batch_admission` (both
# entry points share it); re-exported here for the CLI and its tests.
plan_slices = SUBDIVISION_ADMISSION.plan_slices


def single_session_next_action(route_file, node_id: str, slug: str, parent: str) -> str:
    return SUBDIVISION_ADMISSION.single_session_next_action(route_file, node_id, slug, parent)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("check", "census", "register", "start", "plan-slices"))
    p.add_argument("--manifest", help="chain manifest (check/census/register/start)")
    p.add_argument("--parent", help="owner slug (register/start); default: this session's own (AGENT_DISPATCH_SELF_SLUG)")
    p.add_argument("--jobs")
    p.add_argument("--route", help="plan-slices: compiled route file")
    p.add_argument("--node", default="execute", help="plan-slices: subdivision-permitted node id")
    p.add_argument("--worktree", help="plan-slices: the route's sealed cwd or a linked worktree of the same repository (default: the route's cwd)")
    p.add_argument("--slices", help="plan-slices: plan .md with one `slices` block, or a JSON slice list")
    p.add_argument("--output", help="plan-slices: manifest path to write (briefs are written beside it)")
    p.add_argument("--adapter", default=None, choices=("claude", "codex", "opencode"))
    args = p.parse_args()
    from dispatch_terminal_commit import require_current_cleanup
    require_current_cleanup('chain')
    if args.action == "plan-slices":
        missing = [name for name in ("route", "slices", "output") if not getattr(args, name)]
        if missing:
            p.error("plan-slices requires --" + ", --".join(missing))
        try:
            print(json.dumps(plan_slices(
                route_path=Path(args.route), node_id=args.node,
                worktree=Path(args.worktree) if args.worktree else None,
                slices_path=Path(args.slices), output_path=Path(args.output), default_adapter=args.adapter,
                jobs=Path(args.jobs) if args.jobs else None,
            ), sort_keys=True))
        except StageSessionError as exc:
            print(json.dumps({
                "planned": "refused", "reason": str(exc),
                "fallback": "single-session-required",
                "next_action": single_session_next_action(
                    args.route, args.node, args.node, args.parent or "<owner-slug>"),
            }, sort_keys=True))
            return 65
        return 0
    args.parent = args.parent or os.environ.get("AGENT_DISPATCH_SELF_SLUG")
    if not args.manifest:
        p.error(f"{args.action} requires --manifest and --parent")
    try:
        envelope = json.loads(Path(args.manifest).resolve().read_text(encoding="utf-8"))
        one_session = envelope.get("mode") == "serial" and len(envelope.get("sessions") or []) == 1
        if args.action == "census" or (envelope.get("mode") == "serial" and not one_session):
            print("check=failed\nreason=plan-declared-no-slices\nfallback=single-session-required")
            print("registered=0\nstarted=0\nchild_spawned=0")
            node_id = envelope.get("route_node") or args.node
            next_action = single_session_next_action(
                envelope.get("route_file"), node_id, node_id, args.parent or "<owner-slug>",
            )
            print(f"next_action={next_action}")
            return 65
        if not args.parent:
            p.error(f"{args.action} requires --manifest and --parent")
        route_path = Path(envelope.get("route_file", "")).resolve()
        route_record = json.loads(route_path.read_text(encoding="utf-8"))
        route_record["_route_file"] = str(route_path)
        node = node_for(route_record, envelope.get("route_node", ""))
        manifest = load_manifest(args.manifest, route=route_record, node=node)
        verify = subprocess.run(
            [sys.executable, str(ROOT / "utilities/capability-route.py"), "verify",
             "--route", manifest["route_file"], "--cwd", manifest["worktree"],
             "--launch-phase", LAUNCH_PHASE_BY_ACTION[args.action]],
            cwd=ROOT, check=False,
        )
        if verify.returncode:
            return verify.returncode
        if args.action == "check":
            session_count = len(manifest["sessions"])
            print(json.dumps({
                "check": "ok", "chain_id": manifest["chain_id"],
                "mode": manifest["mode"], "sessions": session_count,
                **continuation_metrics(session_count),
                "manifest_sha256": manifest["_manifest_sha256"],
            }, sort_keys=True))
            return 0
        args.jobs = resolve_global_registry(ROOT, args.jobs, 2, args.action).path
        if one_session:
            return _run_one_session_retry(manifest, args)
        return _run_parallel_subdivision(route_record, node, args, jobs=Path(args.jobs))
    except (OSError, ValueError, StageSessionError, DispatchContractError) as exc:
        print(f"stage-session-chain: {exc}", file=sys.stderr)
        return 65


if __name__ == "__main__":
    raise SystemExit(main())
